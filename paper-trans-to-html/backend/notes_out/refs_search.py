"""参考文献检索与核验（纯检索层，不依赖 LLM / 工具循环）。

从 `agents/skills/note_out.py` 抽出来：阅读页（`ref_verify.py`）和导出（笔记导出技能）
共用同一套检索，不再需要经过 Agent 技能模块。

检索顺序（`engine="auto"`）是**固定的**：

    OpenAlex → Crossref → arXiv → 网页搜索（Bing / Serper / Brave / Tavily）

* 前一个引擎没到「通过」阈值（`PASS_SCORE`，默认 0.68）就继续查下一个；
* 一旦某条命中 ≥ 0.68 就提前结束，避免多打外部接口；
* 全都没通过时，返回**所有引擎里置信度最高的那一条**（`best` / `best_source`）。

Agent 调用时可以通过 `engine=` 指定只查某一个引擎（`openalex` / `crossref` /
`arxiv` / `bing`），也可以传逗号分隔的自定义顺序；`auto` 用上面的默认顺序。

网页搜索（Bing 的 Web Search API 已于 2025-08 退役）**默认不需要配置**：
没填 `WEB_SEARCH_PROVIDER` 时自动用 DuckDuckGo HTML（免费、无需 Key）；
想提高命中率/稳定性时再选一个厂商：

| `WEB_SEARCH_PROVIDER` | 说明 |
| --- | --- |
| （空）/ `auto` / `ddg` | **默认**：DuckDuckGo HTML，无需 Key |
| `serper` | https://google.serper.dev/search，`X-API-KEY` |
| `brave` | https://api.search.brave.com/res/v1/web/search，`X-Subscription-Token` |
| `tavily` | https://api.tavily.com/search，body 里带 `api_key` |
| `bing` | 旧 Azure Bing Web Search（已退役，仅兼容老 Key） |
| `custom` | 自己填 `WEB_SEARCH_URL`，按 Serper 的请求/响应格式解析 |
| `none` | 明确关闭网页搜索 |
"""
from __future__ import annotations

import html as _html
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse
from xml.etree import ElementTree

import httpx

from ..agents.tools.note_out_parse import (_find_doi, _find_year,
                                           _norm_text, _title_similarity)
from ..envfile import env_value as _env_value

log = logging.getLogger(__name__)

# 学术库密钥的配置名（`.env` / 进程环境变量 / 账号设置都用这几个名字）
CFG_OPENALEX = "OPENALEX_API_KEY"
CFG_MAILTO = "SCHOLARLY_MAILTO"

# 网页搜索（Bing / Serper / Brave / Tavily 之一）
CFG_WEB_PROVIDER = "WEB_SEARCH_PROVIDER"
CFG_WEB_KEY = "WEB_SEARCH_API_KEY"
CFG_WEB_URL = "WEB_SEARCH_URL"
WEB_DEFAULT_URLS = {
    "serper": "https://google.serper.dev/search",
    "brave": "https://api.search.brave.com/res/v1/web/search",
    "tavily": "https://api.tavily.com/search",
    "bing": "https://api.bing.microsoft.com/v7.0/search",
}

#: 默认顺序（用户指定的四家）
DEFAULT_ORDER = ("openalex", "crossref", "arxiv", "web")
ALL_ENGINES = ("openalex", "crossref", "arxiv", "web")
#: 命中到这个分数就算「通过」，停止继续查后面的引擎
PASS_SCORE = 0.68
VERIFIED_SCORE = 0.86
LIKELY_SCORE = 0.68
MAX_TOOL_CANDIDATES = 4
PROBE_QUERY = "Attention is all you need"

_UA = {
    "User-Agent": "tardigrade-refs/1.0 (paper reader)",
    "Accept": "application/json",
}

# 本轮已因限流熔断的引擎（每轮开始前 reset_sources()）
_DOWN_SOURCES: set[str] = set()
# arXiv 官方建议请求间隔 ≥ 3s，这里取一个折中值（只在前面引擎没命中才用它）
_ARXIV_MIN_INTERVAL = 1.2
_ARXIV_LOCK = threading.Lock()
_ARXIV_NEXT = [0.0]
# DuckDuckGo 是 HTML 页，并发/太快容易被拦，成功率高比快更重要
_DDG_MIN_INTERVAL = 1.0
_DDG_LOCK = threading.Lock()
_DDG_NEXT = [0.0]


# =====================================================================
#  配置
# =====================================================================
def _cfg_value(name: str, cfg: dict | None = None) -> str:
    """学术库配置值：账号配置 → 环境变量 → `.env` → 空串。"""
    if cfg:
        value = str(cfg.get(name) or "").strip()
        if value:
            return value
    return _env_value(name)


def _polite_mailto(cfg: dict | None = None) -> str:
    """学术库的「polite pool」邮箱（Crossref / OpenAlex 都认，限额更宽松）。"""
    return _cfg_value(CFG_MAILTO, cfg) or "tardigrade@example.invalid"


def _web_provider(cfg: dict | None = None) -> str:
    return (_cfg_value(CFG_WEB_PROVIDER, cfg) or "").strip().lower()


def _web_base(cfg: dict | None = None) -> str:
    return (_cfg_value(CFG_WEB_URL, cfg) or "").strip()


# =====================================================================
#  HTTP（失败只返回原因，不抛异常）
# =====================================================================
def _http_call(url: str, *, method: str = "GET", params: dict | None = None,
               json_body: dict | None = None, timeout: float = 8.0,
               headers: dict | None = None, retries: int = 1,
               source: str = "") -> tuple[dict | None, str]:
    request_headers = dict(_UA)
    if headers:
        request_headers.update(headers)
    delay = 0.8
    last = ""
    for attempt in range(retries + 1):
        try:
            if method.upper() == "POST":
                resp = httpx.post(url, json=json_body, headers=request_headers,
                                  timeout=timeout, follow_redirects=True)
            else:
                resp = httpx.get(url, params=params, headers=request_headers,
                                 timeout=timeout, follow_redirects=True)
            if resp.status_code == 200:
                data = resp.json()
                return (data if isinstance(data, dict) else None), ""
            last = f"HTTP {resp.status_code}"
            if resp.status_code == 429 and source:
                _DOWN_SOURCES.add(source)      # 额度用完/被限流：本轮不再打它
            if resp.status_code != 429 and resp.status_code < 500:
                return None, last              # 4xx（除限流）重试也没用
        except Exception as exc:               # 网络 / 解析 / 超时
            last = f"{type(exc).__name__}: {exc}"[:200]
        if attempt < retries:
            time.sleep(delay)
            delay *= 2
    return None, last


def _http_json(url: str, params: dict | None = None,
               timeout: float = 8.0, *, headers: dict | None = None,
               retries: int = 1, source: str = "") -> tuple[dict | None, str]:
    return _http_call(url, params=params, timeout=timeout, headers=headers,
                      retries=retries, source=source)


def _source_ready(name: str) -> bool:
    return name not in _DOWN_SOURCES


def reset_sources() -> None:
    """每轮核验开始前清空熔断状态（上一轮的 429 不带到下一轮）。"""
    _DOWN_SOURCES.clear()


def down_sources() -> list[str]:
    return sorted(_DOWN_SOURCES)


# =====================================================================
#  各学术库的「条目 → 统一候选」
# =====================================================================
def _crossref_work(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    title = item.get("title")
    if isinstance(title, list):
        title = title[0] if title else ""
    year = ""
    issued = item.get("issued")
    if isinstance(issued, dict):
        parts = issued.get("date-parts")
        if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
            year = parts[0][0]
    authors = []
    for a in item.get("author") or []:
        if not isinstance(a, dict):
            continue
        name = " ".join(x for x in (a.get("given"), a.get("family")) if x)
        if name:
            authors.append(name)
    doi = str(item.get("DOI") or "").strip()
    return {
        "title": _norm_text(title, 500),
        "year": int(year) if str(year).isdigit() else None,
        "authors": authors[:8],
        "doi": doi,
        "url": ("https://doi.org/" + doi) if doi else _norm_text(item.get("URL"), 300),
        "venue": _norm_text((item.get("container-title") or [""])[0]
                            if isinstance(item.get("container-title"), list)
                            else item.get("container-title"), 200),
        "source": "crossref",
    }


def _openalex_work(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    authors = []
    for a in item.get("authorships") or []:
        if not isinstance(a, dict):
            continue
        name = ((a.get("author") or {}).get("display_name")
                if isinstance(a.get("author"), dict) else "")
        if name:
            authors.append(name)
    doi = _norm_text(item.get("doi"), 200).replace("https://doi.org/", "")
    year = item.get("publication_year")
    location = item.get("primary_location")
    source = location.get("source") if isinstance(location, dict) else None
    venue = source.get("display_name") if isinstance(source, dict) else ""
    return {
        "title": _norm_text(item.get("display_name") or item.get("title"), 500),
        "year": int(year) if isinstance(year, int) else None,
        "authors": authors[:8],
        "doi": doi,
        "url": _norm_text(item.get("id") or item.get("doi"), 300),
        "venue": _norm_text(venue, 200),
        "source": "openalex",
    }


def _web_work(item: dict, provider: str) -> dict | None:
    """网页搜索结果 → 统一候选（标题/链接/摘要）。"""
    if not isinstance(item, dict):
        return None
    title = _norm_text(item.get("title") or item.get("name"), 500)
    url = _norm_text(item.get("url") or item.get("link"), 300)
    snippet = _norm_text(item.get("snippet") or item.get("description")
                         or item.get("content"), 1000)
    if not title:
        return None
    blob = " ".join(x for x in (title, snippet, url) if x)
    return {
        "title": title,
        "year": _find_year(title) or _find_year(snippet),
        "authors": [],
        "doi": _find_doi(blob),
        "url": url,
        "venue": "",
        "source": provider or "web",
        "snippet": snippet,
        "web": True,
    }


# =====================================================================
#  各引擎的检索实现
# =====================================================================
def _crossref_search(query: str, rows: int = 3,
                     cfg: dict | None = None) -> tuple[list[dict], str]:
    data, err = _http_json(
        "https://api.crossref.org/works",
        {"query.bibliographic": query, "rows": rows, "mailto": _polite_mailto(cfg),
         "select": "DOI,title,author,issued,container-title,URL"}, source="crossref")
    if err:
        return [], err
    items = ((data or {}).get("message") or {}).get("items") or []
    return [x for x in (_crossref_work(i) for i in items) if x], ""


def _openalex_search(query: str, rows: int = 3,
                     cfg: dict | None = None) -> tuple[list[dict], str]:
    params = {"search": query, "per-page": rows, "mailto": _polite_mailto(cfg)}
    key = _cfg_value(CFG_OPENALEX, cfg)
    if key:                                # 没 key 时用的是全网共享的免费日额度
        params["api_key"] = key
    data, err = _http_json("https://api.openalex.org/works", params, source="openalex")
    if err:
        return [], err
    return [x for x in (_openalex_work(i) for i in (data or {}).get("results") or [])
            if x], ""


def _crossref_doi(doi: str, cfg: dict | None = None) -> tuple[dict | None, str]:
    data, err = _http_json("https://api.crossref.org/works/" + quote(doi, safe=""),
                           {"mailto": _polite_mailto(cfg)})
    if err:
        return None, err
    return _crossref_work((data or {}).get("message") or {}), ""


def _arxiv_lookup(arxiv_id: str) -> tuple[dict | None, str]:
    try:
        resp = httpx.get("https://export.arxiv.org/api/query",
                         params={"id_list": arxiv_id}, headers=_UA, timeout=8.0,
                         follow_redirects=True)
        if resp.status_code != 200:
            return None, f"HTTP {resp.status_code}"
        root = ElementTree.fromstring(resp.content)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        entry = root.find("a:entry", ns)
        if entry is None:
            return None, "没有找到该 arXiv 编号"
        title = _norm_text(entry.findtext("a:title", default="", namespaces=ns), 500)
        published = entry.findtext("a:published", default="", namespaces=ns)
        authors = [_norm_text(a.findtext("a:name", default="", namespaces=ns), 200)
                   for a in entry.findall("a:author", ns)]
        link = entry.findtext("a:id", default="", namespaces=ns)
        year = int(published[:4]) if published[:4].isdigit() else None
        return {
            "title": title, "year": year,
            "authors": [a for a in authors if a][:8],
            "doi": "", "url": _norm_text(link, 300),
            "venue": "arXiv", "source": "arxiv",
        }, ""
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"[:200]


def _arxiv_search(query: str, rows: int = 3) -> tuple[list[dict], str]:
    """arXiv **标题检索**（Atom XML）。免费、无需 key，CS / ML 覆盖极好。"""
    with _ARXIV_LOCK:
        now = time.monotonic()
        wait_for = _ARXIV_NEXT[0] - now
        _ARXIV_NEXT[0] = max(now, _ARXIV_NEXT[0]) + _ARXIV_MIN_INTERVAL
    if wait_for > 0:
        time.sleep(min(wait_for, _ARXIV_MIN_INTERVAL))
    phrase = str(query or "").replace('"', " ").replace("\n", " ").strip()[:200]
    if not phrase:
        return [], "缺少检索词"
    try:
        resp = httpx.get("https://export.arxiv.org/api/query",
                         params={"search_query": f'ti:"{phrase}"',
                                 "max_results": rows},
                         headers=_UA, timeout=12.0, follow_redirects=True)
        if resp.status_code != 200:
            if resp.status_code == 429:
                _DOWN_SOURCES.add("arxiv")
            return [], f"HTTP {resp.status_code}"
        root = ElementTree.fromstring(resp.content)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        found: list[dict] = []
        for entry in root.findall("a:entry", ns):
            title = _norm_text(entry.findtext("a:title", default="", namespaces=ns), 500)
            if not title or title.lower() == "error":
                continue
            published = entry.findtext("a:published", default="", namespaces=ns)
            authors = [_norm_text(a.findtext("a:name", default="", namespaces=ns), 200)
                       for a in entry.findall("a:author", ns)]
            found.append({
                "title": title,
                "year": int(published[:4]) if published[:4].isdigit() else None,
                "authors": [a for a in authors if a][:8],
                "doi": "",
                "url": _norm_text(entry.findtext("a:id", default="", namespaces=ns), 300),
                "venue": "arXiv", "source": "arxiv",
            })
        return found, ""
    except Exception as exc:
        return [], f"{type(exc).__name__}: {exc}"[:200]


_DDG_URLS = ("https://html.duckduckgo.com/html/",
             "https://lite.duckduckgo.com/lite/")
_DDG_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9",
}


def _strip_tags(value: str) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return _norm_text(_html.unescape(text), 500)


def _clean_ddg_url(url: str) -> str:
    """DuckDuckGo 的跳转链接 `/l/?uddg=…` → 真实地址。"""
    u = _html.unescape(str(url or "")).strip()
    if "uddg=" in u:
        got = parse_qs(urlparse(u).query).get("uddg")
        if got:
            return unquote(got[0])
    if u.startswith("//"):
        return "https:" + u
    return u


def _ddg_search(query: str, rows: int = 3) -> tuple[list[dict], str]:
    """DuckDuckGo HTML 搜索（免费、无需 Key）。失败就返回原因，绝不抛异常。"""
    phrase = _norm_text(query, 200)
    if not phrase:
        return [], "缺少检索词"
    with _DDG_LOCK:
        now = time.monotonic()
        wait_for = _DDG_NEXT[0] - now
        _DDG_NEXT[0] = max(now, _DDG_NEXT[0]) + _DDG_MIN_INTERVAL
    if wait_for > 0:
        time.sleep(min(wait_for, _DDG_MIN_INTERVAL))
    last = ""
    for url in _DDG_URLS:
        try:
            resp = httpx.get(url, params={"q": phrase}, headers=_DDG_HEADERS,
                             timeout=10.0, follow_redirects=True)
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"[:200]
            continue
        if resp.status_code != 200:
            last = f"HTTP {resp.status_code}"
            continue
        text = resp.text or ""
        titles: list[Any] = []
        for pattern in (
                r'<a[^>]*class=["\'][^"\']*(?:result__a|result-link)[^"\']*["\'][^>]*'
                r'href="([^"]+)"[^>]*>(.*?)</a>',
                r'<a[^>]*href="([^"]+)"[^>]*class=["\'][^"\']*'
                r'(?:result__a|result-link)[^"\']*["\'][^>]*>(.*?)</a>'):
            titles = list(re.finditer(pattern, text, re.S | re.I))
            if titles:
                break
        snips = [_strip_tags(x) for x in re.findall(
            r'class=["\'][^"\']*(?:result__snippet|result-snippet)[^"\']*["\'][^>]*>'
            r'(.*?)</(?:a|div|td)>', text, re.S | re.I)]
        out: list[dict] = []
        for pos, match in enumerate(titles[:max(1, int(rows))]):
            link = _clean_ddg_url(match.group(1))
            title = _strip_tags(match.group(2))
            if not title or not link:
                continue
            out.append({"title": title, "url": link,
                        "snippet": snips[pos] if pos < len(snips) else ""})
        if out:
            return [c for c in (_web_work(i, "ddg") for i in out) if c], ""
        last = "DuckDuckGo 没有返回可用结果"
    return [], last or "DuckDuckGo 不可用"


def _web_search(query: str, rows: int = 3,
                cfg: dict | None = None) -> tuple[list[dict], str]:
    """网页搜索：默认 DuckDuckGo（无需 Key），配了厂商才走厂商。

    返回的候选带 `web=True`，判「确认存在」时会额外要求链接看起来像学术页面。
    """
    provider = _web_provider(cfg)
    key = _cfg_value(CFG_WEB_KEY, cfg)
    base = _web_base(cfg)
    if provider in ("none", "off", "0", "false"):
        return [], "网页搜索已关闭（WEB_SEARCH_PROVIDER=none）"
    if not provider:
        if key and base:
            provider = "custom"
        elif key:
            provider = "serper"
        else:
            return _ddg_search(query, rows)          # 零配置默认
    if provider in ("auto", "ddg", "duckduckgo"):
        return _ddg_search(query, rows)
    url = base or WEB_DEFAULT_URLS.get(provider, "")
    if not url:
        return [], f"未知的网页搜索 provider：{provider}"
    if provider != "custom" and not key:
        return [], f"未配置 {provider} 的 API Key（WEB_SEARCH_API_KEY）"

    if provider == "brave":
        data, err = _http_json(url, {"q": query, "count": rows},
                               headers={"X-Subscription-Token": key}, source="web")
        items = (((data or {}).get("web") or {}).get("results")) or []
    elif provider == "tavily":
        data, err = _http_call(url, method="POST",
                               json_body={"api_key": key, "query": query,
                                          "max_results": rows}, source="web")
        items = (data or {}).get("results") or []
    elif provider == "bing":
        data, err = _http_json(url, {"q": query, "count": rows},
                               headers={"Ocp-Apim-Subscription-Key": key},
                               source="web")
        items = (((data or {}).get("webPages") or {}).get("value")) or []
    else:                                   # serper / custom：POST {"q": …}
        headers = {"X-API-KEY": key} if key else None
        data, err = _http_call(url, method="POST",
                               json_body={"q": query, "num": rows},
                               headers=headers, source="web")
        items = (data or {}).get("organic") or (data or {}).get("results") or []
    if err:
        return [], err
    return [x for x in (_web_work(i, provider) for i in items) if x], ""


def _run_engine(name: str, search_text: str, title_query: str,
                cfg: dict | None) -> tuple[list[dict], str]:
    """按引擎名调用检索（读模块全局，方便单测替换）。"""
    if name == "openalex":
        return _openalex_search(title_query, 3, cfg)
    if name == "crossref":
        return _crossref_search(search_text, 3, cfg)
    if name == "arxiv":
        return _arxiv_search(title_query, 3)
    if name == "web":
        return _web_search(title_query, 3, cfg)
    return [], f"未知引擎：{name}"


# =====================================================================
#  设置里的「测试连接」
# =====================================================================
def probe_scholar(cfg: dict | None = None) -> dict:
    """用一条公开论文探一下各引擎能不能用（只发一次小请求，不改持久状态）。"""
    plan = (
        ("openalex", "OpenAlex", CFG_OPENALEX,
         lambda: _openalex_search(PROBE_QUERY, 1, cfg)),
        ("crossref", "Crossref", CFG_MAILTO,
         lambda: _crossref_search(PROBE_QUERY, 1, cfg)),
        ("arxiv", "arXiv", "", lambda: _arxiv_search(PROBE_QUERY, 1)),
        ("web", "网页搜索（自动 DuckDuckGo / Bing / Serper / Brave / Tavily）",
         CFG_WEB_KEY, lambda: _web_search(PROBE_QUERY, 1, cfg)),
    )
    checks: list[dict] = []
    for name, label, key_name, fn in plan:
        _DOWN_SOURCES.discard(name)
        keyed = bool(_cfg_value(key_name, cfg)) if key_name else None
        try:
            rows, err = fn()
        except Exception as exc:
            rows, err = [], f"{type(exc).__name__}: {exc}"[:200]
        if err.startswith("HTTP 403") and keyed:
            err += "（Key 被拒绝：可能已失效或没有权限）"
        check = {
            "name": name, "label": label,
            "ok": bool(rows) and not err,
            "count": len(rows), "error": err, "keyed": keyed,
        }
        if name == "web":
            check["provider"] = _web_provider(cfg) or "ddg（自动）"
        checks.append(check)
    failed = [c["label"] for c in checks if not c["ok"]]
    message = ("✅ 学术库都可用" if not failed
               else "⚠️ 以下不可用：" + "、".join(failed))
    return {"ok": not failed, "message": message, "checks": checks}


# =====================================================================
#  匹配与结果
# =====================================================================
def _pick_best(query_title: str, candidates: list[dict], year: int | None = None
               ) -> tuple[dict | None, float]:
    best, best_score = None, 0.0
    for cand in candidates:
        score = _title_similarity(query_title, cand.get("title") or "")
        cy = cand.get("year")
        if year and isinstance(cy, int):
            if year == cy:
                score = min(1.0, score + 0.04)
            elif abs(year - cy) <= 1:
                score = min(1.0, score + 0.015)
        if score > best_score:
            best, best_score = cand, score
    return best, best_score


def _reference_result(reference_id: int, query: str, candidates: list[dict], status: str,
                      sources: list[str], errors: list[str], *,
                      best: dict | None = None, score: float = 0.0,
                      skipped: list[str] | None = None,
                      attempts: list[dict] | None = None) -> dict:
    if best is None and candidates:
        best, score = _pick_best(query, candidates)
    top: list[dict] = []
    seen: set[str] = set()
    for cand in sorted(candidates, key=lambda c: _title_similarity(
            query, c.get("title") or ""), reverse=True)[:MAX_TOOL_CANDIDATES]:
        key = (cand.get("doi") or cand.get("url") or cand.get("title") or "").lower()
        if key in seen:
            continue
        seen.add(key)
        top.append({
            "title": _norm_text(cand.get("title"), 300),
            "year": cand.get("year"),
            "authors": (cand.get("authors") or [])[:4],
            "doi": _norm_text(cand.get("doi"), 120),
            "url": _norm_text(cand.get("url"), 300),
            "venue": _norm_text(cand.get("venue"), 160),
            "source": cand.get("source") or "",
        })
    msg = {
        "verified": "已确认这条文献存在",
        "likely": "检索到高度相似的文献，但标题/年份不是完全一致",
        "not_found": "学术库里没有检索到匹配的文献",
        "unverified": "无法完成核验",
    }.get(status, "无法完成核验")
    return {
        "ok": True,
        "reference_id": reference_id,
        "status": status,
        "message": msg,
        "query": _norm_text(query, 400),
        "best": ({
            "title": _norm_text(best.get("title"), 300),
            "year": best.get("year"),
            "doi": _norm_text(best.get("doi"), 120),
            "url": _norm_text(best.get("url"), 300),
            "similarity": round(float(score), 3),
            "source": best.get("source") or "",
            "web": bool(best.get("web")),
        } if best else None),
        "best_source": (best or {}).get("source") or "",
        "candidates": top,
        "sources": sources,
        "sources_skipped": skipped or [],
        "attempts": attempts or [],
        "errors": errors[:6],
    }


# =====================================================================
#  核验主流程
# =====================================================================
def _engine_order(engine: str | None) -> list[str]:
    """`auto` = 默认顺序；单个引擎名 = 只查它；逗号分隔 = 自定义顺序。"""
    raw = str(engine or "auto").strip().lower()
    aliases = {"bing": "web", "serper": "web", "brave": "web", "tavily": "web",
               "google": "web"}
    if raw in ("", "auto", "default"):
        return list(DEFAULT_ORDER)
    names: list[str] = []
    for part in raw.replace(" ", "").split(","):
        name = aliases.get(part, part)
        if name in ALL_ENGINES and name not in names:
            names.append(name)
    return names or list(DEFAULT_ORDER)


def _scholarly_url(url: str) -> bool:
    """网页结果是不是“像学术页面”的链接（决定能不能直接判 verified）。"""
    text = str(url or "").lower()
    if not text.startswith(("http://", "https://")):
        return False
    trusted = ("doi.org/", "arxiv.org/", "pubmed.ncbi", "ncbi.nlm.nih.gov",
               "openreview.net", "aclanthology.org", "ieee.org", "acm.org",
               "springer.com", "sciencedirect.com", "nature.com", "wiley.com",
               "tandfonline.com", "pmlr.press", "jmlr.org", "neurips.cc",
               "openaccess.thecvf.com", ".edu/")
    return any(t in text for t in trusted)


def verify_reference(reference_id: int, *, title: str, authors: str,
                     year: int | None, doi: str, arxiv: str, query: str,
                     cfg: dict | None = None, engine: str = "auto") -> dict:
    """核验一条参考文献（顺序检索 + 最高置信度兜底）。

    `engine`：
      * `auto`（默认）：OpenAlex → Crossref → arXiv → 网页搜索；
      * `openalex` / `crossref` / `arxiv` / `bing`：只查指定引擎；
      * `"openalex,crossref"`：按给定顺序查。
    """
    query = _norm_text(query or title, 600)
    title_query = _norm_text(title or query, 600)
    search_text = " ".join(x for x in (title or query, authors, str(year or "")) if x)
    if not search_text.strip():
        return {"ok": False, "reference_id": reference_id,
                "status": "unverified", "message": "缺少可检索的标题/作者/年份",
                "candidates": [], "errors": []}

    order = _engine_order(engine)
    errors: list[str] = []
    sources: list[str] = []
    attempts: list[dict] = []

    # 强标识（只在 auto 时）：DOI → Crossref，arXiv 编号 → arXiv，命中就直接确认
    if str(engine or "auto").strip().lower() in ("", "auto", "default"):
        if doi:
            cand, err = _crossref_doi(doi, cfg)
            if cand and cand.get("title"):
                cand["doi"] = cand.get("doi") or doi
                cand["match"] = "doi"
                return _reference_result(reference_id, query, [cand], "verified",
                                         ["crossref:doi"], errors, best=cand, score=1.0)
            errors.append("DOI：" + (err or "没有查到"))
        if arxiv:
            cand, err = _arxiv_lookup(arxiv)
            if cand and cand.get("title"):
                cand["match"] = "arxiv"
                return _reference_result(reference_id, query, [cand], "verified",
                                         ["arxiv:id"], errors, best=cand, score=1.0)
            errors.append("arXiv：" + (err or "没有查到"))

    candidates: list[dict] = []
    best: dict | None = None
    score = 0.0
    for name in order:
        if not _source_ready(name):
            attempts.append({"engine": name, "count": 0, "score": 0.0,
                             "error": "", "skipped": True})
            continue
        fn = _run_engine
        try:
            got, err = fn(name, search_text, title_query, cfg)
        except Exception as exc:           # 单个引擎异常不影响整轮
            got, err = [], f"{type(exc).__name__}: {exc}"[:200]
        if err:
            errors.append(f"{name}：{err}")
        if got:
            sources.append(name)
            candidates.extend(got)
            cand, sc = _pick_best(title or query, got, year)
            if sc > score:
                best, score = cand, sc
        attempts.append({"engine": name, "count": len(got),
                         "score": round(score, 3), "error": err})
        if score >= PASS_SCORE:            # 已经「通过」：不再查后面的引擎
            break

    if not candidates:
        return _reference_result(reference_id, query, [], "unverified",
                                 sources, errors, attempts=attempts)

    if best is not None and best.get("web") and score >= VERIFIED_SCORE \
            and not _scholarly_url(best.get("url")):
        status = "likely"                  # 网页结果不直接判「确认存在」
    elif score >= VERIFIED_SCORE:
        status = "verified"
    elif score >= LIKELY_SCORE:
        status = "likely"
    else:
        status = "not_found"
    return _reference_result(reference_id, query, candidates, status, sources, errors,
                             best=best, score=score, attempts=attempts)


def _unverified_result(rid: int, message: str) -> dict:
    return {"ok": False, "reference_id": rid, "status": "unverified",
            "message": message, "candidates": [], "errors": []}


def _status_rank(status: Any) -> int:
    return {"unverified": 0, "not_found": 1, "likely": 2, "verified": 3}.get(
        str(status or ""), 0)


__all__ = [
    "ALL_ENGINES", "CFG_MAILTO", "CFG_OPENALEX",
    "CFG_WEB_KEY", "CFG_WEB_PROVIDER", "CFG_WEB_URL", "DEFAULT_ORDER",
    "LIKELY_SCORE", "MAX_TOOL_CANDIDATES", "PASS_SCORE", "PROBE_QUERY",
    "VERIFIED_SCORE", "WEB_DEFAULT_URLS",
    "down_sources", "probe_scholar", "reset_sources", "verify_reference",
]
