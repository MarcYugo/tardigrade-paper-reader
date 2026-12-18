/* 首页：上传转换 + 论文阅读记录列表 */
(function () {
  const drop = document.getElementById("drop");
  const fileInput = document.getElementById("file");
  const cardsEl = document.getElementById("cards");
  const sharedWrap = document.getElementById("sharedWrap");
  const sharedEl = document.getElementById("sharedCards");
  const emptyEl = document.getElementById("empty");
  const statsEl = document.getElementById("stats");
  const overlay = document.getElementById("overlay");
  const ovText = document.getElementById("ovText");
  const filterSeg = document.getElementById("filterSeg");
  const newFolderBtn = document.getElementById("newFolderBtn");
  let filter = "all";
  let allDocs = [];
  let docsLoaded = false;

  /* ---------- 文件夹（iOS 风格拖拽打包） ----------
     数据：folders = [{ id, name, docs: [docId…] }]，一篇论文只属于一个文件夹。
     存储：随账号存在服务端 `users.prefs.folders`（/api/prefs），换浏览器/换设备一致；
            localStorage 只做本地缓存（断网/接口报错时兜底，旧版本数据首次读取时迁移上去）。
     交互：卡片拖到另一张卡片上 → 新建文件夹（或并入对方所在文件夹）；
           卡片拖到文件夹块上 → 放入；文件夹块拖到文件夹块上 → 合并；
           点文件夹块 → 毛玻璃面板里展开，可以把卡片拖到面板外/底部区域移出。 */
  const FOLDERS_KEY = "paperReader.folders";
  let folders = [];
  let openFolderId = null;
  let drag = null;                 // { kind: "doc" | "folder", id, from: "grid" | "folder" }
  let folderBgEl = null;
  let USER = "user";
  let folderSaveTimer = null;
  let folderSaveBusy = false;
  let folderSaveDirty = false;
  let folderSaveWarned = false;

  function folderKey() { return FOLDERS_KEY + ":" + USER; }
  function normalizeFolders(list) {
    return (Array.isArray(list) ? list : [])
      .filter(f => f && f.id && Array.isArray(f.docs))
      .map(f => ({ id: String(f.id), name: String(f.name || "文件夹"),
                   docs: f.docs.map(String) }));
  }
  /* 本地缓存（只加速与兜底，真正的“账号数据”在服务端） */
  function cacheFolders() {
    try { localStorage.setItem(folderKey(), JSON.stringify({ v: 1, folders })); } catch (e) { /* ignore */ }
  }
  function loadLocalFolders() {
    try {
      const raw = localStorage.getItem(folderKey());
      const j = raw ? JSON.parse(raw) : null;
      folders = normalizeFolders(j && j.folders);
    } catch (e) { folders = []; }
  }
  function snapshotFolders() {
    return folders.map(f => ({ id: f.id, name: f.name, docs: f.docs.slice() }));
  }
  /* 合并短时间内的多次修改（拖拽/改名连着触发），只发一次请求 */
  function saveFolders() {
    cacheFolders();
    folderSaveDirty = true;
    if (folderSaveTimer || folderSaveBusy) return;
    folderSaveTimer = setTimeout(flushFolderSave, 150);
  }
  async function flushFolderSave() {
    folderSaveTimer = null;
    if (folderSaveBusy || !folderSaveDirty) return;
    folderSaveBusy = true;
    folderSaveDirty = false;
    try {
      await api("/api/prefs", { method: "POST", json: { folders: snapshotFolders() }, keepalive: true });
      folderSaveWarned = false;
    } catch (err) {
      folderSaveDirty = true;                 // 下次操作时重试；本地缓存已是最新
      if (!folderSaveWarned) {
        folderSaveWarned = true;
        toast("文件夹没能同步到账号：" + err.message, 4000);
      }
    } finally {
      folderSaveBusy = false;
      if (folderSaveDirty && !folderSaveTimer && !folderSaveWarned) {
        folderSaveTimer = setTimeout(flushFolderSave, 800);
      }
    }
  }
  /* 进页时以服务端为准；服务端还没有 folders（升级后首次）且本地有老数据 → 迁移一次 */
  async function syncFoldersFromServer() {
    let prefs = null;
    try { prefs = await api("/api/prefs"); } catch (e) { prefs = null; }
    if (prefs && Array.isArray(prefs.folders)) {
      folders = normalizeFolders(prefs.folders);
      cacheFolders();
      return;
    }
    loadLocalFolders();
    if (prefs && folders.length) {
      folderSaveDirty = true;
      await flushFolderSave();
    }
  }
  function newFolderId() { return "f" + Date.now().toString(36) + Math.random().toString(36).slice(2, 6); }
  function docOf(id) { return allDocs.find(d => d.id === id) || null; }
  function folderOf(docId) { return folders.find(f => f.docs.indexOf(docId) >= 0) || null; }

  /* 删掉的论文 / 取消共享的论文要从文件夹里摘掉（一篇只留一处） */
  function pruneFolders() {
    if (!docsLoaded) return;
    const mineIds = new Set(allDocs.filter(d => d.mine).map(d => d.id));
    const seenDoc = new Set();
    const seenFolder = new Set();
    let changed = false;
    const next = [];
    folders.forEach(f => {
      if (seenFolder.has(f.id)) { changed = true; return; }
      seenFolder.add(f.id);
      const keep = [];
      f.docs.forEach(id => {
        if (!mineIds.has(id) || seenDoc.has(id)) { changed = true; return; }
        seenDoc.add(id); keep.push(id);
      });
      if (keep.length !== f.docs.length) { changed = true; f.docs = keep; }
      next.push(f);
    });
    folders = next;
    if (changed) saveFolders();
  }

  /* ---------- 上传 ---------- */
  function pick() { fileInput.click(); }
  drop.addEventListener("click", pick);
  fileInput.addEventListener("change", () => upload(fileInput.files));
  ["dragover", "dragenter"].forEach(ev => drop.addEventListener(ev, e => {
    e.preventDefault();
    // 页面内部拖卡片时不要把上传框也点亮（只有拖文件进来才是“放下即上传”）
    if (drag) return;
    if (e.dataTransfer && e.dataTransfer.types && e.dataTransfer.types.indexOf("Files") < 0) return;
    drop.classList.add("drag");
  }));
  ["dragleave", "drop"].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove("drag"); }));
  drop.addEventListener("drop", e => upload(e.dataTransfer.files));

  async function upload(files) {
    const f = files && files[0];
    if (!f) return;
    if (!/\.pdf$/i.test(f.name)) { toast("请选择 PDF 文件", 3000); return; }
    overlay.classList.add("show");
    ovText.textContent = "正在解析并转换：" + f.name + " …";
    try {
      const fd = new FormData();
      fd.append("file", f);
      const meta = await api("/api/convert", { method: "POST", body: fd });
      toast("转换完成 ✅");
      location.href = "reader.html?id=" + meta.id;
    } catch (err) {
      toast("转换失败：" + err.message, 4000);
    } finally {
      overlay.classList.remove("show");
    }
  }

  /* ---------- 列表 ---------- */
  const ST = { unread: ["未读", "tag unread"], reading: ["在读", "tag reading"], done: ["已读完", "tag done"] };

  function cardHtml(d) {
    const st = ST[d.status] || ST.unread;
    const pct = Math.round((d.progress || 0) * 100);
    const date = (d.last_read_at || d.created_at || "").replace("T", " ").slice(0, 16);
    const mine = !!d.mine;
    // 自己的：显示“共享 N 人”；别人的：显示来自谁 + 我的权限
    const permTag = mine
      ? (d.shared_count ? `<span class="tag share">共享 ${d.shared_count}</span>` : "")
      : `<span class="tag share">来自 ${esc(d.owner)} · ${d.perm === "write" ? "可写" : "只读"}</span>`;
    const acts = mine
      ? `<button class="btn" data-act="share" title="把这篇（含笔记）共享给别的账号">🔗 共享${d.shared_count ? " (" + d.shared_count + ")" : ""}</button>
         <button class="btn danger" data-act="del">删除</button>`
      : `<button class="btn ghost" data-act="leave" title="不再看这篇共享给我的论文">退出共享</button>`;
    return `<div class="card${mine ? "" : " shared-card"}" data-id="${esc(d.id)}"${mine ? ' draggable="true"' : ""}>
      <div class="tags"><span class="${st[1]}">${st[0]}</span>
        ${d.notes ? `<span class="tag note">笔记 ${d.notes}</span>` : ""}
        ${d.highlights ? `<span class="tag hl">高亮 ${d.highlights}</span>` : ""}
        ${permTag}</div>
      <h3 title="${esc(d.title)}">${esc(d.title)}</h3>
      <div class="meta">
        <span>${d.num_pages || 0} 页</span>
        <span>${pct}%</span>
        ${date ? `<span>${esc(date)}</span>` : ""}
      </div>
      <div class="bar"><i style="width:${pct}%"></i></div>
      <div class="actions">
        <button class="btn primary" data-act="open">阅读</button>
        ${acts}
      </div>
    </div>`;
  }

  /* ---------- 文件夹块的渲染 ---------- */
  function miniCardHtml(d) {
    const pct = Math.round((d.progress || 0) * 100);
    return `<div class="mini-card"><div class="mc-title">${esc(d.title)}</div>
      <div class="mc-bar"><i style="width:${pct}%"></i></div></div>`;
  }

  function folderTileHtml(f) {
    const docs = f.docs.map(docOf).filter(Boolean);
    const CAP = 6;
    const shown = docs.length > CAP ? docs.slice(0, CAP - 1) : docs;
    let minis = shown.map(miniCardHtml).join("");
    if (docs.length > shown.length) minis += `<div class="mini-card mini-more">+${docs.length - shown.length}</div>`;
    if (!docs.length) minis = `<div class="folder-empty">空文件夹<br>把论文卡片拖进来</div>`;
    return `<div class="folder-tile" data-fid="${esc(f.id)}" draggable="true" tabindex="0" role="button"
        title="点击打开 · 把卡片拖到这里放入 · 拖到别的文件夹可合并">
      <div class="ft-head">
        <span class="ft-ico">📁</span>
        <span class="ft-name">${esc(f.name)}</span>
        <span class="ft-count">${docs.length}</span>
      </div>
      <div class="folder-mini">${minis}</div>
    </div>`;
  }

  function render() {
    const list = allDocs.filter(d => filter === "all" || d.status === filter);
    const mine = list.filter(d => d.mine);
    const others = list.filter(d => !d.mine);
    const visibleMine = new Set(mine.map(d => d.id));
    const inFolder = new Set();
    folders.forEach(f => f.docs.forEach(id => inFolder.add(id)));
    // 筛选时：文件夹里只要有一篇符合条件就显示（全部筛选下空文件夹也显示）
    const tiles = folders.filter(f => filter === "all" || f.docs.some(id => visibleMine.has(id)));
    cardsEl.innerHTML = tiles.map(folderTileHtml).join("")
      + mine.filter(d => !inFolder.has(d.id)).map(cardHtml).join("");
    sharedEl.innerHTML = others.map(cardHtml).join("");
    sharedWrap.hidden = others.length === 0;
    emptyEl.hidden = list.length > 0;
    renderStats();
    if (openFolderId) paintFolder();
  }

  function renderStats() {
    const unread = allDocs.filter(d => d.status === "unread").length;
    const reading = allDocs.filter(d => d.status === "reading").length;
    const done = allDocs.filter(d => d.status === "done").length;
    const others = allDocs.filter(d => !d.mine).length;
    statsEl.innerHTML = `<span>共 ${allDocs.length} 篇</span>
      <span>在读 ${reading}</span><span>读完 ${done}</span><span>未读 ${unread}</span>`
      + (others ? `<span>共享给我 ${others}</span>` : "");
  }

  async function load() {
    try {
      allDocs = await api("/api/docs");
      docsLoaded = true;
    } catch (err) { allDocs = []; }
    pruneFolders();
    render();
  }

  async function handleAct(btn) {
    const card = btn.closest(".card");
    const id = card.dataset.id;
    const doc = allDocs.find(d => d.id === id) || {};
    if (btn.dataset.act === "open") location.href = "reader.html?id=" + id;
    if (btn.dataset.act === "share") openShareModal(id, doc.title || "", load);
    if (btn.dataset.act === "del") {
      if (!confirm("确定删除该论文及其全部标注、笔记吗？")) return;
      try {
        await api("/api/doc/" + id, { method: "DELETE" });
        toast("已删除");
        load();
      } catch (err) { toast(err.message); }
    }
    if (btn.dataset.act === "leave") {
      if (!confirm("退出共享？你将不再看到这篇论文及其笔记（论文本身不会被删）。")) return;
      try {
        await api("/api/doc/" + id + "/share/leave", { method: "POST" });
        toast("已退出共享");
        load();
      } catch (err) { toast(err.message); }
    }
  }

  /* 自己的卡片和“共享给我的”两块共用一个点击入口 */
  sharedEl.addEventListener("click", e => {
    const btn = e.target.closest("button[data-act]");
    if (btn) handleAct(btn);
  });
  cardsEl.addEventListener("click", e => {
    const btn = e.target.closest("button[data-act]");
    if (btn) { handleAct(btn); return; }
    const tile = e.target.closest(".folder-tile");
    if (tile) openFolder(tile.dataset.fid);
  });
  cardsEl.addEventListener("keydown", e => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const tile = e.target.closest(".folder-tile");
    if (!tile) return;
    e.preventDefault();
    openFolder(tile.dataset.fid);
  });

  filterSeg.addEventListener("click", e => {
    const b = e.target.closest("button[data-f]");
    if (!b) return;
    filter = b.dataset.f;
    filterSeg.querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b));
    render();
  });

  /* ============================================================
     文件夹：增删改
     ============================================================ */
  function addToFolder(fid, docId) {
    const f = folders.find(x => x.id === fid);
    if (!f || f.docs.indexOf(docId) >= 0) return;
    const cur = folderOf(docId);
    if (cur) cur.docs = cur.docs.filter(id => id !== docId);   // 一篇只在一个文件夹里
    f.docs.push(docId);
    saveFolders();
    render();
    toast(`已放入「${f.name}」`);
  }

  /* 把一张卡片拖到另一张卡片上：对方已在文件夹里就并入，否则新建文件夹 */
  function mergeDocs(dragId, targetId) {
    const tf = folderOf(targetId);
    if (tf) { addToFolder(tf.id, dragId); return; }
    const sf = folderOf(dragId);
    if (sf) { addToFolder(sf.id, targetId); return; }
    const f = { id: newFolderId(), name: "文件夹 " + (folders.length + 1), docs: [targetId, dragId] };
    folders.push(f);
    saveFolders(); render();
    openFolder(f.id);                       // 像 iOS 一样，建好直接把名字那行选中方便改名
    const nameEl = folderBgEl && folderBgEl.querySelector("#folderName");
    if (nameEl) { nameEl.focus(); nameEl.select(); }
  }

  function mergeFolders(srcId, dstId) {
    const src = folders.find(x => x.id === srcId);
    const dst = folders.find(x => x.id === dstId);
    if (!src || !dst || src === dst) return;
    src.docs.forEach(id => { if (dst.docs.indexOf(id) < 0) dst.docs.push(id); });
    folders = folders.filter(f => f !== src);
    saveFolders();
    if (openFolderId === srcId) openFolderId = dstId;
    render();
    toast(`已合并到「${dst.name}」`);
  }

  function removeFromFolder(fid, docId) {
    const f = folders.find(x => x.id === fid);
    if (!f) return;
    const before = f.docs.length;
    f.docs = f.docs.filter(id => id !== docId);
    if (before === f.docs.length) return;
    saveFolders();
    render();
    toast(`已从「${f.name}」移出`);
  }

  /* ============================================================
     文件夹面板（点开后铺满窗口的毛玻璃层）
     ============================================================ */
  function ensureFolderBg() {
    if (folderBgEl) return folderBgEl;
    const bg = el("div", "folder-bg");
    bg.id = "folderBg";
    bg.hidden = true;
    bg.addEventListener("click", e => {
      if (e.target === bg) { closeFolder(); return; }
      const btn = e.target.closest("button[data-act]");
      if (btn) handleAct(btn);
    });
    bg.addEventListener("dragstart", onFolderDragStart);
    bg.addEventListener("dragend", endDrag);
    bg.addEventListener("dragover", onFolderDragOver);
    bg.addEventListener("dragleave", onFolderDragLeave);
    bg.addEventListener("drop", onFolderDrop);
    document.body.appendChild(bg);
    folderBgEl = bg;
    return bg;
  }

  function openFolder(fid) {
    if (!folders.some(f => f.id === fid)) return;
    openFolderId = fid;
    ensureFolderBg();
    paintFolder();
    folderBgEl.hidden = false;
    document.body.classList.add("folder-open");
  }

  function closeFolder() {
    openFolderId = null;
    if (folderBgEl) { folderBgEl.hidden = true; folderBgEl.innerHTML = ""; }
    document.body.classList.remove("folder-open", "pr-dragging");
  }

  function paintFolder() {
    const f = folders.find(x => x.id === openFolderId);
    if (!f) { closeFolder(); return; }
    const bg = ensureFolderBg();
    const docs = f.docs.map(docOf).filter(Boolean);
    bg.innerHTML = `<div class="folder-panel" role="dialog" aria-modal="true" aria-label="文件夹">
        <div class="fp-head">
          <span class="fp-ico">📁</span>
          <input class="folder-name" id="folderName" maxlength="24" spellcheck="false"
                 value="${esc(f.name)}" title="点击可改名（回车确认）">
          <span class="fp-count">${docs.length} 篇</span>
          <div class="fp-acts">
            <button class="btn danger" id="fpDissolve">解散文件夹</button>
            <button class="btn" id="fpClose">关闭</button>
          </div>
        </div>
        <div class="fp-hint">拖动卡片可以重新整理；把卡片拖到面板外（或底部「移出」区域）就放回桌面。</div>
        <div class="cards folder-cards" id="folderCards">${
          docs.map(cardHtml).join("") || `<div class="folder-empty">文件夹是空的 —— 先关掉它，把桌面上的论文卡片拖进来</div>`
        }</div>
        <div class="fp-outzone" id="fpOut">↩ 拖到这里移出文件夹</div>
      </div>`;
    const nameEl = bg.querySelector("#folderName");
    nameEl.addEventListener("change", () => {
      const v = nameEl.value.trim() || "文件夹";
      const cur = folders.find(x => x.id === openFolderId);
      if (!cur) return;
      cur.name = v;
      saveFolders();
      render();
      toast("已重命名");
    });
    nameEl.addEventListener("keydown", e => {
      if (e.key === "Enter") { e.preventDefault(); nameEl.blur(); }
      if (e.key === "Escape") { e.stopPropagation(); nameEl.blur(); }
    });
    bg.querySelector("#fpClose").addEventListener("click", closeFolder);
    bg.querySelector("#fpDissolve").addEventListener("click", () => {
      if (!confirm(`解散「${f.name}」？论文卡片会回到列表，论文本身不会被删除。`)) return;
      folders = folders.filter(x => x.id !== openFolderId);
      saveFolders();
      closeFolder();
      render();
      toast("文件夹已解散");
    });
  }

  /* ============================================================
     拖拽（HTML5 DnD，只处理页面内部的拖动）
     ============================================================ */
  function makeDragGhost(e, d) {
    let label = "论文";
    if (d.kind === "doc") { const doc = docOf(d.id); if (doc) label = doc.title; }
    else { const f = folders.find(x => x.id === d.id); if (f) label = f.name; }
    const g = el("div", "drag-ghost", (d.kind === "folder" ? "📁 " : "📄 ") + label);
    document.body.appendChild(g);
    try { e.dataTransfer.setDragImage(g, 16, 16); } catch (err) { /* ignore */ }
    setTimeout(() => g.remove(), 0);
  }

  function clearDropMarks() {
    cardsEl.querySelectorAll(".drop-target, .drop-over").forEach(x => x.classList.remove("drop-target", "drop-over"));
  }
  function markDrop(target, cls) {
    cardsEl.querySelectorAll(".drop-target, .drop-over").forEach(x => {
      if (x !== target) x.classList.remove("drop-target", "drop-over");
    });
    target.classList.add(cls);
  }

  function endDrag() {
    drag = null;
    document.body.classList.remove("pr-dragging");
    cardsEl.querySelectorAll(".dragging").forEach(x => x.classList.remove("dragging"));
    clearDropMarks();
    if (folderBgEl) {
      folderBgEl.classList.remove("can-out", "drag-src-folder");
      folderBgEl.querySelectorAll(".dragging, .hot").forEach(x => x.classList.remove("dragging", "hot"));
    }
  }

  function onGridDragStart(e) {
    const card = e.target.closest("#cards .card");
    const tile = e.target.closest("#cards .folder-tile");
    if (card) drag = { kind: "doc", id: card.dataset.id, from: "grid" };
    else if (tile) drag = { kind: "folder", id: tile.dataset.fid, from: "grid" };
    else return;
    (card || tile).classList.add("dragging");
    e.dataTransfer.effectAllowed = "move";
    try { e.dataTransfer.setData("text/plain", drag.id); } catch (err) { /* ignore */ }
    makeDragGhost(e, drag);
    document.body.classList.add("pr-dragging");
  }

  function onGridDragOver(e) {
    if (!drag) return;
    const tile = e.target.closest("#cards .folder-tile");
    const card = e.target.closest("#cards .card");
    if (drag.kind === "doc" && card && card.dataset.id !== drag.id) {
      e.preventDefault(); e.dataTransfer.dropEffect = "move";
      markDrop(card, "drop-target");
    } else if (tile && !(drag.kind === "folder" && tile.dataset.fid === drag.id)) {
      e.preventDefault(); e.dataTransfer.dropEffect = "move";
      markDrop(tile, "drop-over");
    } else {
      clearDropMarks();
    }
  }

  function onGridDrop(e) {
    if (!drag) return;
    const tile = e.target.closest("#cards .folder-tile");
    const card = e.target.closest("#cards .card");
    clearDropMarks();
    if (drag.kind === "doc") {
      if (tile) { e.preventDefault(); addToFolder(tile.dataset.fid, drag.id); endDrag(); return; }
      if (card && card.dataset.id !== drag.id) {
        e.preventDefault(); mergeDocs(drag.id, card.dataset.id); endDrag(); return;
      }
    } else if (drag.kind === "folder" && tile && tile.dataset.fid !== drag.id) {
      e.preventDefault(); mergeFolders(drag.id, tile.dataset.fid); endDrag();
    }
  }

  /* ---- 面板内的拖拽：只支持“拖出去” ---- */
  function onFolderDragStart(e) {
    const card = e.target.closest("#folderCards .card");
    if (!card) return;
    drag = { kind: "doc", id: card.dataset.id, from: "folder" };
    card.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move";
    try { e.dataTransfer.setData("text/plain", drag.id); } catch (err) { /* ignore */ }
    makeDragGhost(e, drag);
    document.body.classList.add("pr-dragging");
    if (folderBgEl) folderBgEl.classList.add("drag-src-folder");
  }

  function onFolderDragOver(e) {
    if (!drag || drag.from !== "folder") return;
    const out = e.target.closest("#fpOut");
    if (out) {
      e.preventDefault(); e.dataTransfer.dropEffect = "move";
      out.classList.add("hot");
      return;
    }
    // 面板本身（卡片网格 / 标题栏）不接受放置，只有面板外的暗区和底部「移出」区可以
    if (e.target.closest(".folder-panel")) {
      const oz = folderBgEl && folderBgEl.querySelector("#fpOut");
      if (oz) oz.classList.remove("hot");
      return;
    }
    e.preventDefault(); e.dataTransfer.dropEffect = "move";
  }

  function onFolderDragLeave(e) {
    const out = e.target.closest("#fpOut");
    if (out) out.classList.remove("hot");
  }

  function onFolderDrop(e) {
    if (!drag || drag.from !== "folder") return;
    const out = e.target.closest("#fpOut");
    const outsidePanel = !e.target.closest(".folder-panel");
    if (!out && !outsidePanel) return;
    e.preventDefault();
    const fid = openFolderId;
    const docId = drag.id;
    endDrag();
    removeFromFolder(fid, docId);
  }

  /* ---------- 桌面上的拖拽入口（事件委托，卡片是重绘出来的） ---------- */
  cardsEl.addEventListener("dragstart", onGridDragStart);
  cardsEl.addEventListener("dragend", endDrag);
  cardsEl.addEventListener("dragover", onGridDragOver);
  cardsEl.addEventListener("dragleave", e => {
    // 只清掉“离开卡片”那一下的提示；移到网格空隙时也清，避免残留高亮
    if (!e.relatedTarget || !cardsEl.contains(e.relatedTarget)) clearDropMarks();
  });
  cardsEl.addEventListener("drop", onGridDrop);

  newFolderBtn.addEventListener("click", () => {
    const f = { id: newFolderId(), name: "文件夹 " + (folders.length + 1), docs: [] };
    folders.push(f);
    saveFolders();
    render();
    toast(`已新建「${f.name}」，把论文卡片拖到它上面即可放入`);
    const tile = cardsEl.querySelector(`.folder-tile[data-fid="${f.id}"]`);
    if (tile) tile.scrollIntoView({ block: "nearest", behavior: "smooth" });
  });

  // Esc 关闭文件夹面板
  document.addEventListener("keydown", e => {
    if (e.key === "Escape" && openFolderId) closeFolder();
  });

  // 从阅读页“后退”回来时页面可能来自 bfcache（没有重新请求），而那边刚改过标题/
  // 进度/笔记数：回到前台就重新拉一次列表，保证和阅读页显示的一致。
  window.addEventListener("pageshow", e => { if (e.persisted) load(); });

  /* 文件夹按账号存在服务端：先拿到用户名，再拉账号偏好里的文件夹，最后拉论文列表 */
  (async function init() {
    try {
      const st = await authStatus();
      USER = (st && st.username) || "user";
    } catch (e) { USER = "user"; }
    await syncFoldersFromServer();
    await load();
  })();
})();
