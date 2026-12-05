/* 文献核验弹窗（阅读页顶栏「📚 文献核验」）
   ────────────────────────────────────────────────────────────────
   后端：`POST /api/doc/{id}/refs/verify`（backend/ref_verify.py）
     · 用 Agent 的学术库检索工具链（Crossref / OpenAlex / Semantic Scholar / arXiv）
       把**整张参考文献列表**逐条查一遍，得到文献链接 + 信任程度；
     · 结果跟论文数据一样存进存储后端，刷新/换浏览器/隔天再看都还在；
     · 重复核验只补查没有结论的条目（`refresh` 可强制重查）。
   读：`GET /api/doc/{id}/refs` 里 `entries[i].verify` / `verify.counts`（只读缓存）。

   三种状态**只用图标**表示（文字只放在 title 里）：
     ✓ 核验通过（passed）  ✕ 核验不通过（failed）  ? 待核验（pending）

   用法：const ui = R2RefVerify({ docId, api, getData, onUpdated, toast });
        ui.open();
   `getData()` 返回当前 `/refs` 响应；`onUpdated(data)` 在核验后把新的 refs 数据
   交给阅读器（重新打引用标记），这样卡片不用刷新页面就能看到核验结果。
*/
window.R2RefVerify = function (deps) {
  "use strict";
  deps = deps || {};
  const docId = deps.docId || "";
  const api = deps.api;
  const getData = deps.getData || (() => null);
  const onUpdated = deps.onUpdated || (() => {});
  const toast = deps.toast || (() => {});
  const showErr = deps.showErr || (() => {});

  const STATE = {
    passed: { icon: "✓", cls: "v-ok", label: "核验通过" },
    failed: { icon: "✕", cls: "v-bad", label: "核验不通过" },
    pending: { icon: "?", cls: "v-wait", label: "待核验" },
  };

  let m = null;              // 弹窗（单例）
  let busy = false;
  let listEl = null, sumEl = null, errEl = null, runBtn = null;

  function mk(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  }

  /* ================= 构建 ================= */
  function build() {
    m = mk("div", "modal");
    m.id = "refVerifyModal";
    m.innerHTML = `
      <div class="modal-mask" data-close></div>
      <div class="modal-card rv-card">
        <div class="modal-head"><b>📚 文献核验</b>
          <button class="modal-x" data-close title="关闭">×</button></div>
        <div class="modal-body">
          <p class="hint" style="margin:0 0 10px">
            Agent 会逐条检索 Crossref / OpenAlex / Semantic Scholar / arXiv，
            给出<b>文献链接</b>与<b>信任程度</b>；结果按论文保存，下次打开直接复用。
            状态只用图标表示：
            <span class="rp-vs v-ok">✓</span> 核验通过 ·
            <span class="rp-vs v-bad">✕</span> 核验不通过 ·
            <span class="rp-vs v-wait">?</span> 待核验
          </p>
          <p class="hint" style="margin:0 0 12px">
            想提高命中率可在「📤 导出 → 🔗 学术库 Key」填自备 Key（跟账号走，不填也能用）。
          </p>
          <div class="rv-sum" id="rvSum"></div>
          <p class="rv-force" id="rvForce" hidden>
            核验不通过 / 待核验的可以隔一段时间再查，或者
            <button class="rv-force-btn" id="rvForceBtn" type="button">强制重新联网核验</button>。
          </p>
          <div class="form-err" id="rvErr" hidden></div>
          <div class="rv-list" id="rvList"></div>
        </div>
        <div class="modal-foot">
          <button class="btn" data-close type="button">关闭</button>
          <button class="btn primary" id="rvRun" type="button">开始核验</button>
        </div>
      </div>`;
    document.body.appendChild(m);
    if (typeof anchorModalTop === "function") anchorModalTop(m);
    listEl = m.querySelector("#rvList");
    sumEl = m.querySelector("#rvSum");
    errEl = m.querySelector("#rvErr");
    runBtn = m.querySelector("#rvRun");
    runBtn.title = "只核验还没有结论的条目（已通过 / 不通过的直接复用，不联网）";
    runBtn.onclick = () => run(false);
    const forceBtn = m.querySelector("#rvForceBtn");
    if (forceBtn) forceBtn.onclick = () => run(true);
    m.querySelectorAll("[data-close]").forEach(b => { b.onclick = close; });
    document.addEventListener("keydown", onKey);
  }

  function close() {
    if (busy) return;                 // 核验进行中：按钮/遮罩/× 都关不掉
    if (m) { m.remove(); m = null; listEl = sumEl = errEl = runBtn = null; }
    document.removeEventListener("keydown", onKey);
  }
  function onKey(e) { if (e.key === "Escape") close(); }

  /* ================= 渲染 ================= */
  function counts() {
    const d = getData();
    const c = (d && d.verify && d.verify.counts) || null;
    if (c) return c;
    const entries = (d && d.entries) || [];
    const out = { total: entries.length, passed: 0, failed: 0, pending: 0 };
    for (const e of entries) {
      const s = (e.verify && e.verify.status) || "pending";
      out[s] = (out[s] || 0) + 1;
    }
    return out;
  }

  function render() {
    if (!m) return;
    const d = getData();
    const entries = (d && d.entries) || [];
    const c = counts();
    sumEl.textContent = "";
    sumEl.appendChild(mk("span", "rv-cnt ok", "✓ " + (c.passed || 0)));
    sumEl.appendChild(mk("span", "rv-cnt bad", "✕ " + (c.failed || 0)));
    sumEl.appendChild(mk("span", "rv-cnt wait", "? " + (c.pending || 0)));
    sumEl.appendChild(mk("span", "rv-total", "共 " + (c.total || 0) + " 条"));
    const at = d && d.verify && d.verify.checked_at;
    if (at) sumEl.appendChild(mk("span", "rv-at", "上次核验 " + at.replace("T", " ")));
    const force = m.querySelector("#rvForce");
    if (force) force.hidden = !(c.total > 0 && at);

    listEl.textContent = "";
    if (!entries.length) {
      listEl.appendChild(mk("div", "hint", "这篇论文没有识别到参考文献。"));
      return;
    }
    for (const e of entries) {
      const v = e.verify || null;
      const st = STATE[(v && v.status) || "pending"] || STATE.pending;
      const row = mk("div", "rv-row");
      const ic = mk("span", "rp-vs " + st.cls, st.icon);
      ic.title = "文献核验：" + st.label + (v && v.message ? "（" + v.message + "）" : "");
      row.appendChild(ic);
      row.appendChild(mk("span", "rv-badge", labelOf(e)));
      const main = mk("div", "rv-main");
      main.appendChild(mk("div", "rv-text", e.text || "（空条目）"));
      const meta = [];
      if (v && typeof v.confidence === "number") {
        const name = v.status === "failed" ? "最高相似度 " : "信任度 ";
        meta.push(name + Math.round(v.confidence * 100) + "%");
      }
      if (v && v.title) meta.push((v.status === "failed" ? "最相近：" : "") + v.title);
      if (v && v.year) meta.push(String(v.year));
      if (v && v.source) meta.push(v.source);
      if (meta.length) main.appendChild(mk("div", "rv-meta", meta.join(" · ")));
      row.appendChild(main);
      if (v && v.url) {
        const a = mk("a", "rv-link", "打开 ↗");
        a.href = v.url;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.title = v.url;
        row.appendChild(a);
      }
      listEl.appendChild(row);
    }
  }

  /* 条目编号：编号制 `[n]`；作者-年份制取 `[Author, Year]` 的姓氏 + 年份 */
  function labelOf(e) {
    if (!e) return "•";
    if (e.n) return "[" + e.n + "]";
    const m2 = /^\s*\[\s*([^\[\],\n]{1,60}?)\s*,\s*((?:19|20)\d{2}[a-z]?)\s*\]/
      .exec(e.label || e.text || "");
    if (m2) return m2[1].split(/\s+/)[0] + " " + m2[2];
    return "[" + (typeof e.i === "number" ? e.i + 1 : "?") + "]";
  }

  function setErr(msg) {
    if (!errEl) return;
    errEl.textContent = msg || "";
    errEl.hidden = !msg;
  }

  /* 待核验的条数：总数 - 已通过 - 不通过（没有结论的都算）。 */
  function pendingCount() {
    const c = counts();
    return Math.max(0, (c.total || 0) - (c.passed || 0) - (c.failed || 0));
  }

  /* 主按钮文案跟着待核验数量走：0 条时就不点它了（要用「强制重新联网核验」） */
  function updateRunLabel() {
    if (!runBtn) return;
    const c = counts();
    const pending = pendingCount();
    if (!c.total) runBtn.textContent = "开始核验";
    else if (pending > 0) runBtn.textContent = "核验未核验的（" + pending + " 条）";
    else runBtn.textContent = "重新核验";
  }

  function setBusy(on) {
    busy = on;
    if (!m) return;
    runBtn.disabled = on;
    if (on) runBtn.textContent = "核验中…（可能需要几十秒）";
    else updateRunLabel();
    const forceBtn = m.querySelector("#rvForceBtn");
    if (forceBtn) forceBtn.disabled = on;
    m.classList.toggle("modal-busy", on);
  }

  /* ================= 跑核验 =================
     refresh=false（主按钮）：**只核验未核验的** —— 已通过 / 不通过的一律由后端复用，
       一条都不需要查时干脆不联网，直接提示用户用「强制重新联网核验」。
     refresh=true（强制重查）：整篇全部重查。 */
  async function run(refresh) {
    if (busy) return;
    setErr("");
    if (!refresh) {
      const pending = pendingCount();
      if (counts().total > 0 && pending <= 0) {
        toast("没有待核验的文献：已核验的结果会直接复用。要整篇重查请用「强制重新联网核验」");
        return;
      }
    }
    setBusy(true);
    const startedAt = Date.now();
    try {
      await api("/api/doc/" + docId + "/refs/verify",
                { method: "POST",
                  json: refresh ? { refresh: true } : { only_pending: true } });
      const data = await api("/api/doc/" + docId + "/refs");
      onUpdated(data);
      render();
      const c = counts();
      toast("文献核验完成：通过 " + (c.passed || 0) + " / 不通过 " + (c.failed || 0)
            + " / 待核验 " + (c.pending || 0));
    } catch (err) {
      const msg = "核验失败：" + ((err && err.message) || err);
      setErr(msg);
      showErr(msg);
    } finally {
      setBusy(false);
      if (m && runBtn) runBtn.disabled = false;
      // 核验很快（全部命中缓存）时提示一下，避免用户以为没生效
      if (Date.now() - startedAt < 800) render();
    }
  }

  function open() {
    if (!docId) return;
    if (!m) build();
    setErr("");
    render();
    if (busy) return;
    runBtn.disabled = false;
    updateRunLabel();
  }

  return { open, close, run };
};
