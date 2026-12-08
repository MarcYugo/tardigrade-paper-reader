"""对话 Agent 并发压测（对已启动的应用发真实 SSE 请求）。

流程：登录/注册测试账号 → 上传样例 PDF → 逐级并发发送对话请求 →
统计成功率、首字延迟（TTFB）、总耗时、回复片段数与上游 usage。

用法（在项目根目录）：

    python tools/loadtest_agent_chat.py                       # 默认 1/3/6/10 并发
    python tools/loadtest_agent_chat.py --levels 1 5 10 20
    python tools/loadtest_agent_chat.py --base http://127.0.0.1:8000 --docs 3

注意：会真实调用 `.env` 里配置的 LLM，少量 token 成本；测试结束会删掉上传的论文，
但不会删除测试账号（固定复用 `loadtest_bot`，避免刷爆账号数上限）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "samples" / "latex_sample.pdf"
USERNAME = "loadtest_bot"
PASSWORD = "loadtest-bot-2026"


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(ratio * (len(ordered) - 1)))))
    return ordered[index]


async def ensure_account(client: httpx.AsyncClient, base: str) -> None:
    resp = await client.post(f"{base}/api/auth/login",
                             json={"username": USERNAME, "password": PASSWORD})
    if resp.status_code == 200:
        print(f"已登录测试账号 {USERNAME}")
        return
    resp = await client.post(f"{base}/api/auth/register",
                             json={"username": USERNAME, "password": PASSWORD})
    if resp.status_code != 200:
        raise SystemExit(f"注册失败：{resp.status_code} {resp.text[:300]}")
    print(f"已注册测试账号 {USERNAME}")


async def upload_sample(client: httpx.AsyncClient, base: str, count: int) -> list[str]:
    data = SAMPLE.read_bytes()
    doc_ids: list[str] = []
    for i in range(count):
        started = time.perf_counter()
        resp = await client.post(
            f"{base}/api/convert",
            files={"file": ("loadtest.pdf", data, "application/pdf")},
            timeout=180)
        if resp.status_code != 200:
            raise SystemExit(f"上传失败：{resp.status_code} {resp.text[:300]}")
        meta = resp.json()
        doc_id = meta.get("id") or meta.get("doc_id")
        doc_ids.append(doc_id)
        print(f"  文档 {i + 1}/{count} 上传完成：{doc_id} "
              f"（{time.perf_counter() - started:.1f}s，{meta.get('num_pages', '?')} 页）")
    return doc_ids


async def reset_chat(client: httpx.AsyncClient, base: str, doc_id: str) -> None:
    try:
        await client.post(f"{base}/api/doc/{doc_id}/ai/chat/reset", timeout=30)
    except Exception:
        pass


async def chat_once(client: httpx.AsyncClient, base: str, doc_id: str,
                    message: str, timeout: float) -> dict:
    started = time.perf_counter()
    ttfb: float | None = None
    deltas = 0
    chars = 0
    done = False
    error = ""
    status = 0
    usage: dict = {}
    try:
        async with client.stream(
                "POST", f"{base}/api/doc/{doc_id}/ai/chat",
                json={"message": message}, timeout=timeout) as resp:
            status = resp.status_code
            if resp.status_code != 200:
                error = (await resp.aread()).decode("utf-8", "replace")[:200]
            else:
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if not payload:
                        continue
                    try:
                        event = json.loads(payload)
                    except ValueError:
                        continue
                    kind = event.get("type")
                    if kind == "delta":
                        deltas += 1
                        chars += len(event.get("text") or "")
                        if ttfb is None:
                            ttfb = time.perf_counter() - started
                    elif kind == "error":
                        error = event.get("message") or "unknown error"
                    elif kind == "done":
                        done = True
                        usage = event.get("usage") or {}
    except Exception as exc:                       # 超时 / 连接断
        error = f"{type(exc).__name__}: {exc}"
    return {
        "ok": status == 200 and done and not error,
        "status": status,
        "ttfb": ttfb if ttfb is not None else time.perf_counter() - started,
        "total": time.perf_counter() - started,
        "deltas": deltas,
        "chars": chars,
        "error": error,
        "usage": usage,
    }


async def health_latency(client: httpx.AsyncClient, base: str) -> float:
    started = time.perf_counter()
    try:
        await client.get(f"{base}/api/health", timeout=10)
    except Exception:
        return -1.0
    return time.perf_counter() - started


async def run_level(client: httpx.AsyncClient, base: str, doc_ids: list[str],
                    concurrency: int, message: str, timeout: float) -> dict:
    for doc_id in doc_ids:
        await reset_chat(client, base, doc_id)
    health_before = await health_latency(client, base)
    print(f"\n=== 并发 {concurrency} ===")
    tasks = [
        chat_once(client, base, doc_ids[i % len(doc_ids)], message, timeout)
        for i in range(concurrency)
    ]
    started = time.perf_counter()
    results = await asyncio.gather(*tasks)
    elapsed = time.perf_counter() - started
    health_after = await health_latency(client, base)

    ok = [r for r in results if r["ok"]]
    failed = [r for r in results if not r["ok"]]
    ttfb = [r["ttfb"] for r in ok]
    totals = [r["total"] for r in ok]
    tokens_in = sum(int((r["usage"] or {}).get("prompt_tokens") or 0) for r in ok)
    tokens_out = sum(int((r["usage"] or {}).get("completion_tokens") or 0) for r in ok)

    print(f"成功 {len(ok)}/{len(results)}，总耗时 {elapsed:.1f}s，"
          f"健康检查 {health_before * 1000:.0f}ms → {health_after * 1000:.0f}ms")
    if ttfb:
        print(f"首字延迟 TTFB：p50 {_percentile(ttfb, 0.5):.2f}s，"
              f"p95 {_percentile(ttfb, 0.95):.2f}s，"
              f"max {max(ttfb):.2f}s")
        print(f"单请求总耗时：p50 {_percentile(totals, 0.5):.2f}s，"
              f"p95 {_percentile(totals, 0.95):.2f}s")
        print(f"回复片段中位数 {statistics.median([r['deltas'] for r in ok]):.0f}，"
              f"平均字符 {statistics.mean([r['chars'] for r in ok]):.0f}，"
              f"tokens≈{tokens_in}/{tokens_out}")
    for item in failed[:5]:
        print(f"  失败：status={item['status']} {item['error'][:160]}")
    return {"concurrency": concurrency, "ok": len(ok), "total": len(results),
            "elapsed": elapsed, "ttfb_p50": _percentile(ttfb, 0.5),
            "ttfb_p95": _percentile(ttfb, 0.95),
            "health_before": health_before, "health_after": health_after,
            "tokens_in": tokens_in, "tokens_out": tokens_out,
            "errors": [r["error"] for r in failed][:5]}


async def cleanup(client: httpx.AsyncClient, base: str, doc_ids: list[str]) -> None:
    for doc_id in doc_ids:
        try:
            await client.delete(f"{base}/api/doc/{doc_id}", timeout=30)
        except Exception:
            pass


async def main_async(args) -> int:
    base = args.base.rstrip("/")
    if not SAMPLE.exists():
        raise SystemExit(f"缺少样例 PDF：{SAMPLE}")
    async with httpx.AsyncClient(limits=httpx.Limits(
            max_connections=max(20, max(args.levels) + 10),
            max_keepalive_connections=20), timeout=args.timeout) as client:
        try:
            await client.get(f"{base}/api/health", timeout=5)
        except Exception as exc:
            raise SystemExit(f"连不上 {base}：{exc}")
        await ensure_account(client, base)
        doc_ids = await upload_sample(client, base, args.docs)
        summary = []
        try:
            for level in args.levels:
                summary.append(await run_level(
                    client, base, doc_ids, level, args.message, args.timeout))
        finally:
            await cleanup(client, base, doc_ids)

    print("\n=== 汇总 ===")
    for row in summary:
        print(f"并发 {row['concurrency']:>2}：成功 {row['ok']}/{row['total']}，"
              f"TTFB p50 {row['ttfb_p50']:.2f}s / p95 {row['ttfb_p95']:.2f}s，"
              f"tokens {row['tokens_in']}/{row['tokens_out']}")
    return 0 if all(r["ok"] == r["total"] for r in summary) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="对话 Agent 并发压测")
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    parser.add_argument("--levels", nargs="+", type=int, default=[1, 3, 6, 10])
    parser.add_argument("--docs", type=int, default=3, help="上传几篇样例论文轮流用")
    parser.add_argument("--message", default="只回复两个字：收到")
    parser.add_argument("--timeout", type=float, default=180.0)
    return asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
