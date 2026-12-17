/* 文献核验弹窗（阅读页顶栏「📚 文献核验」）
   ────────────────────────────────────────────────────────────────
   后端：`POST /api/doc/{id}/refs/verify`（backend/notes_out/ref_verify.py）
     · 用统一的检索层（OpenAlex → Crossref → arXiv → 网页搜索 Bing/Serper/Brave/Tavily）
       把**整张参考文献列表**逐条查一遍，得到文献链接 + 信任程度；
     · 结果跟论文数据一样存进存储后端，刷新/换浏览器/隔天再看都还在；
     · 重复核验只补查没有结论的条目（`refresh` 可强制重查）。
   读：`GET /api/doc/{id}/refs` 里 `entries[i].verify` / `verify.counts`（只读缓存）。

   三种状态**只用图标**表示（文字只放在 title 里）：
     ✓ 核验通过（passed）  ✕ 核验不通过（failed）  ? 待核验（pending）

   **核验跑在后端后台线程里**（`POST /refs/verify` 立即返回，见
   `backend/notes_out/ref_verify.py: start_verify`）：所以弹窗可以随时关掉，核验不会中断；
   关掉后再打开、甚至刷新页面，只要 `GET /refs/verify/status` 还是 `running`，
   就自动接上轮询继续显示进度条。

   用法：const ui = R2RefVerify({ docId, api, getData, onUpdated, toast });
        ui.open();
   `getData()` 返回当前 `/refs` 响应；`onUpdated(data)` 在核验后把新的 refs 数据
   交给阅读器（重新打引用标记），这样卡片不用刷新页面就能看到核验结果；
   `onRunning(bool)` 可选，用来把“正在核验”反映到顶栏按钮上。
*/
window.R2RefVerify = function (deps) {
  "use strict";
  deps = deps || {};
  const docId = deps.docId || "";
  const api = deps.api;
  const getData = deps.getData || (() => null);
  const onUpdated = deps.onUpdated || (() => {});
  const onRunning = deps.onRunning || (() => {});
  const toast = deps.toast || (() => {});
  const showErr = deps.showErr || (() => {});

  const STATE = {
    passed: { icon: "✓", cls: "v-ok", label: "核验通过" },
    failed: { icon: "✕", cls: "v-bad", label: "核验不通过" },
    pending: { icon: "?", cls: "v-wait", label: "待核验" },
  };

  let m = null;              // 弹窗（单例）
  let busy = false;          // 后端是否正在核验（跟弹窗开没开**无关**）
  let stopping = false;      // 已点「停止核验」，等后端收尾（在飞的那几条请求跑完）
  let listEl = null, sumEl = null, errEl = null, runBtn = null;
  let progEl = null, progFill = null, progTxt = null;
  let runInfo = null;        // 后端最近一次的核验进度（start_verify / status 返回）
  let pollTimer = null;
  let pollStart = 0;
  let ticks = 0;
  let ticking = false;
  const POLL_MS = 1500;                 // 进度轮询间隔
  const POLL_MAX_MS = 10 * 60 * 1000;   // 轮询保险丝：后端卡死也不无限转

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
            Agent 逐条检索，给出<b>文献链接</b>与<b>信任程度</b>（按论文保存）：
            <span class="rp-vs v-ok">✓</span> 通过 ·
            <span class="rp-vs v-bad">✕</span> 不通过 ·
            <span class="rp-vs v-wait">?</span> 待核验
          </p>
          <p class="hint" style="margin:0 0 12px">
            可在「📤 导出 → 🔗 学术库 Key」填自备 Key 提高命中率（不填也能用）。
          </p>
          <p class="hint" style="margin:0 0 12px">
            已连通 LLM 时由 Agent 提取标题 / 作者 / 年份检索，否则回退机械核验。
          </p>
          <div class="rv-prog" id="rvProg" hidden>
            <div class="rv-prog-bar"><i id="rvProgFill"></i></div>
            <span class="rv-prog-txt" id="rvProgTxt"></span>
          </div>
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
    progEl = m.querySelector("#rvProg");
    progFill = m.querySelector("#rvProgFill");
    progTxt = m.querySelector("#rvProgTxt");
    runBtn.onclick = onRunClick;
    const forceBtn = m.querySelector("#rvForceBtn");
    if (forceBtn) forceBtn.onclick = () => run({ refresh: true });
    m.querySelectorAll("[data-close]").forEach(b => { b.onclick = close; });
    document.addEventListener("keydown", onKey);
  }

  /* 弹窗随时可关：核验跑在后端后台线程，关掉不影响进度（轮询也继续，
     这样关着弹窗时跑完也能自动刷新卡片并提示结果）。 */
  function close() {
    if (m) { m.remove(); m = null; listEl = sumEl = errEl = runBtn = null;
             progEl = progFill = progTxt = null; }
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
    renderProg();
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

  /* 进度条：后端后台任务跑到哪了（`runInfo` 来自 start_verify / status 接口） */
  function renderProg() {
    if (!progEl) return;
    const run = runInfo;
    if (!run || !run.running) { progEl.hidden = true; return; }
    const total = Number(run.total) || 0;
    const done = Math.min(Number(run.done) || 0, total || Number(run.done) || 0);
    const pct = total > 0 ? Math.round(done * 100 / total) : 0;
    const c = run.counts || {};
    progEl.hidden = false;
    if (progFill) progFill.style.width = pct + "%";
    if (progTxt) {
      const modeTxt = run.mode === "agent" ? "Agent 模式 · "
        : run.mode === "mechanical" ? "机械模式 · " : "";
      if (stopping) {
        // 已经点了「停止核验」：进度已不再前进，等后端把在飞的那几条跑完
        progTxt.textContent = "正在停止核验…（已查完的条目会保存，剩下的留作「待核验」）";
      } else if (!total) {
        // 后端刚开跑、还没报第一批进度：别显示成“0 条从头开始”，
        // 让人以为又把已核验的全查了一遍
        progTxt.textContent = modeTxt + "核验中…（已核验的直接复用，只查剩下的）"
          + "　关掉弹窗也没关系，后台会继续跑";
      } else {
        progTxt.textContent = modeTxt + "核验中… " + done + " / " + total + " 条（✓ "
          + (c.passed || 0) + " · ✕ " + (c.failed || 0) + " · ? " + (c.pending || 0) + "）"
          + (run.reused ? "，复用 " + run.reused + " 条" : "")
          + "　关掉弹窗也没关系，后台会继续跑";
      }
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

  /* 主按钮文案跟着核验状态走：
     · 还有待核验的 → “核验未核验的（N 条）”，只补查这些；
     · 全部有结论但有核验不通过的 → “核验未通过的文献（N 条）”，只重查这些；
     · 全部通过 → “重新核验（全部重查）”，点击就是整篇重查。
       以前这时按钮是个空动作（只弹一句看不见的 toast），看起来就像按钮坏了。 */
  function updateRunLabel() {
    if (!runBtn) return;
    const c = counts();
    const pending = pendingCount();
    const failed = c.failed || 0;
    if (!c.total) {
      runBtn.textContent = "开始核验";
      runBtn.title = "这篇论文还没有识别到参考文献";
    } else if (pending > 0) {
      runBtn.textContent = "核验未核验的（" + pending + " 条）";
      runBtn.title = "只核验还没有结论的条目（已通过 / 不通过的直接复用，不联网）";
    } else if (failed > 0) {
      runBtn.textContent = "核验未通过的文献（" + failed + " 条）";
      runBtn.title = "只重查核验不通过的文献（已通过的结论保留，重新联网核验）";
    } else {
      runBtn.textContent = "重新核验（全部重查）";
      runBtn.title = "已全部核验通过：点击会整篇重新联网核验，覆盖已有结论";
    }
  }

  /* 主按钮：没有在跑 → 开始 / 补查未核验 / 重查未通过 / 全部重查；正在跑 → 停止核验 */
  function onRunClick() {
    if (busy) { stopRun(); return; }
    const c = counts();
    if (!c.total) { toast("这篇论文没有识别到参考文献，暂时无法核验"); return; }
    if (pendingCount() > 0) { run({ only_pending: true }); return; }
    if ((c.failed || 0) > 0) { run({ only_failed: true }); return; }
    run({ refresh: true });
  }

  /* 停止核验：后端是协作式的（下一轮调度就不再下发新任务，≤1s 生效），
     但已经在飞的那几条请求要自己跑完，所以要等 `running:false` 才算真停。
     期间按钮置灰显示「正在停止…」，避免重复点。 */
  async function stopRun() {
    if (!busy || stopping) return;
    stopping = true;
    if (runBtn) { runBtn.disabled = true; runBtn.textContent = "正在停止…"; }
    renderProg();
    try {
      const st = await api("/api/doc/" + docId + "/refs/verify/stop",
                           { method: "POST" });
      applyRun(st || {});
      if (st && st.running) startPoll();   // 还在收尾：继续轮询到它真正结束
    } catch (err) {
      stopping = false;
      setBusy(busy);
      const msg = "停止失败：" + ((err && err.message) || err);
      setErr(msg);
      showErr(msg);
    }
  }

  function setBusy(on) {
    busy = !!on;
    if (!busy) stopping = false;
    onRunning(busy);
    if (!m) return;
    // 核验中按钮**不置灰**：点它就是「停止核验」（后端协作式停止，见 stopRun）
    runBtn.disabled = !!stopping;
    if (busy) {
      runBtn.textContent = stopping ? "正在停止…" : "停止核验";
      runBtn.title = stopping
        ? "正在等后端收尾：已查完的条目已保存，未查的留作待核验"
        : "点击停止本轮核验：已查完的条目会保存，未查的留作待核验，下次接着查";
    } else {
      updateRunLabel();
    }
    const forceBtn = m.querySelector("#rvForceBtn");
    if (forceBtn) forceBtn.disabled = busy;
    m.classList.toggle("modal-busy", busy);
    renderProg();
  }

  /* ================= 进度轮询 =================
     后端 `POST /refs/verify` 立刻返回（核验在后台线程跑），这里按 1.5s 轮询
     `GET /refs/verify/status`：弹窗开着就更新进度条，关着就静默跟到结束。 */

  function startPoll() {
    if (pollTimer) return;
    pollStart = Date.now();
    ticks = 0;
    pollTimer = setInterval(tick, POLL_MS);
    tick();                            // 立刻来一次，不用等满 1.5s
  }

  function stopPoll() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  /* 把后端返回的进度套到 UI 上（弹窗没开就只记状态，打开时自然就显示） */
  function applyRun(st) {
    if (!st || typeof st !== "object") return;
    runInfo = st;
    stopping = !!(st.running && st.stopping);
    setBusy(!!st.running);
  }

  async function refreshData() {
    const d = await api("/api/doc/" + docId + "/refs").catch(() => null);
    if (d) onUpdated(d);
    render();
    return d;
  }

  /* 一轮核验结束：拉一次最新结果 → 重打引用标记 → 提示 */
  async function finish(st) {
    await refreshData();
    setBusy(false);
    if (st && st.error) {
      setErr(st.error);
      showErr(st.error);
      return;
    }
    if (st && st.message) { toast(st.message); return; }
    const c = counts();
    const left = pendingCount();
    if (left > 0) {
      // 进度条到 100% 只代表「本轮都查过了」，不代表每条都有结论：
      // 学术库没返回（网络不可用 / 被限流）的那些仍是「待核验」。
      toast("文献核验结束：通过 " + (c.passed || 0) + " / 不通过 " + (c.failed || 0)
            + "；还有 " + left + " 条待核验（多为学术库未返回 / 被限流），"
            + "可稍后再点「核验未核验的」重试");
    } else {
      toast("文献核验完成：通过 " + (c.passed || 0) + " / 不通过 " + (c.failed || 0)
            + " / 待核验 0");
    }
  }

  async function tick() {
    if (ticking) return;               // 上一次还没回来：跳过这一轮，别堆积请求
    ticking = true;
    try {
      let st = null;
      try {
        st = await api("/api/doc/" + docId + "/refs/verify/status");
      } catch (e) { st = null; }       // 偶发网络错误：下一轮再试
      if (st) applyRun(st);
      if (Date.now() - pollStart > POLL_MAX_MS) {
        stopPoll();
        setBusy(false);
        return;
      }
      if (!st) return;                 // 拿不到状态：保持轮询
      if (st.running) {
        // 每 3 轮（≈4.5s）顺便拉一次 /refs，让列表里的条目**边查边亮**
        if (++ticks % 3 === 0) await refreshData();
        return;
      }
      stopPoll();
      await finish(st);
    } finally {
      ticking = false;
    }
  }

  /* ================= 跑核验 =================
     only_pending=true（「核验未核验的」）：**只核验没有结论的** —— 已通过 / 不通过的一律由后端复用；
     only_failed=true（「核验未通过的文献」）：只复用已通过的结论，failed / pending 重新联网核验；
     refresh=true（「重新核验（全部重查）」/「强制重新联网核验」）：整篇全部重查。 */
  async function run(opts) {
    if (busy) return;
    opts = (typeof opts === "boolean") ? { refresh: opts } : (opts || {});
    const body = opts.refresh ? { refresh: true }
      : opts.only_failed ? { only_failed: true }
      : { only_pending: true };
    setErr("");
    stopping = false;                  // 新一轮核验：清掉上一轮的「停止中」状态
    setBusy(true);
    try {
      const st = await api("/api/doc/" + docId + "/refs/verify",
                           { method: "POST", json: body });
      applyRun(st);
      if (st && st.running) startPoll();
      else await finish(st);           // 全部命中缓存：后端瞬间就返回了
    } catch (err) {
      setBusy(false);
      const msg = "核验失败：" + ((err && err.message) || err);
      setErr(msg);
      showErr(msg);
    }
  }

  /* 页面加载 / 切换论文后调用：后端还在跑的话就把轮询接上（刷新页面不丢进度） */
  async function sync() {
    if (!docId || pollTimer) return;
    let st = null;
    try {
      st = await api("/api/doc/" + docId + "/refs/verify/status");
    } catch (e) { st = null; }
    if (!st) return;
    applyRun(st);
    if (st.running) { startPoll(); return; }
    if (st.finished_at && m) await refreshData();
  }

  async function open() {
    if (!docId) return;
    if (!m) build();
    setErr("");
    render();
    if (busy) { startPoll(); return; }                // 正在核验：直接显示进度
    let st = null;
    try {
      st = await api("/api/doc/" + docId + "/refs/verify/status");
    } catch (e) { st = null; }
    if (st) applyRun(st);
    if (st && st.running) { startPoll(); return; }
    setBusy(false);
    if (st && st.error) setErr(st.error);
    else if (st && st.finished_at) await refreshData();   // 关弹窗期间跑完了：刷新结果
    if (m) runBtn.disabled = false;
    updateRunLabel();
  }

  return { open, close, run, sync };
};
