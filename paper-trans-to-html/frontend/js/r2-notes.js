/* ============ 句子笔记（正文内嵌卡片 + 右侧“全部笔记”抽屉）：从 reader2.js 拆出来的模块 ============
   与 r2-math.js / r2-ai.js / r2-nav.js 同一套路：整段**按原样搬过来**（缩进没动），
   改动只有一类：跨模块共享的**可变状态**改成 `env.xxx`，因为本段会读写它们：
     · anno        —— 读句子笔记与独立笔记，并且**整体重新赋值**→ 需要 setter
     · editingKey  —— 正在编辑哪条笔记（`块id#句号`），段内多次赋值 → setter
     · noteDraft   —— 编辑框草稿，段内多次赋值 → setter
     · showNotesOn —— “显示笔记”开关，段内赋值 → setter
     · sel         —— 只读 → getter
     · DOC         —— 只读 → getter
     · myName      —— 当前登录账号（只读，用来区分“我写的”笔记）→ getter
   其余（$ / itemById / inkCache / docId 等 const，以及 20 多个函数声明）装配时取一次即可。

   装配（reader2.js 原位置）：
     const { notesOfBlock, notesCount, renderAllNotes, openNoteEditor, refreshSideList,
             openSidePanel, jumpToNoteId } =
       R2Notes({ … });
     `canWrite` / `renderTocAi` 声明在**本段之后**（共享权限段 / AI 段装配处），
     装配这一刻还在 TDZ → 包一层转发，调用时才去读。

   对外接口在文件末尾的 return，包含笔记列表、编辑与 Agent 定位操作。
   ============================================================================ */
window.R2Notes = function (env) {
  "use strict";
  const { $, itemById, docId, toScrollDelta, inkCache,
          keyParts, relayoutAll, placeBar, updateBar, relayoutPage, needWrite, findItem,
          sentKey, sentenceText, noteOf, selCount, selAnchor, isSelRef, pageOfItem,
          render, renderHmenuSwatches, setAnnoRanges, rebuildItem, selectSentence, syncExp,
          canWrite, renderTocAi,
          noteHostOf, pageOfBlockId, selectNoteKey, extraNoteHosts } = env;
  // 可选：KaTeX 三件套（笔记正文里的行内数学），由 reader2.js 装配传入
  const { renderInlineMath, katexReady, ensureKatex } = env;
  let freeDraft = null;

  /* ================= 笔记(内嵌在正文里) =================
     一条笔记可以挂在：
       · 句子         block_id = "块id#句号"（老规则，不变）
       · 行内公式     block_id = "块id#m<mi>"（mi = item.inlineMath 下标）
       · 整块公式     block_id = "块id"（公式块本身）
       · 图片         block_id = "@img:<页下标>:<文件>"
       · 页面公式框   block_id = "@fb:<页下标>:<boxId>"
     卡片直接插在宿主（文字块 / 图片）的 `.nbox` 里（与译文同一套“顶开版式”），
     默认全部展开；右侧面板只做“全部笔记”总览。 */
  function hostOf(key) { return noteHostOf ? noteHostOf(key) : null; }
  function noteOrder(key) {
    const k = String(key || "");
    if (k.charAt(0) === "@") return 1e9;
    const p = keyParts(k);
    if (p.si >= 0) return p.si;
    const m = /^m(\d+)$/.exec(p.sub || "");
    if (m) return 1e8 + parseInt(m[1], 10);
    return -0.5;                       // 整块公式笔记排最前
  }
  function notesOfBlock(item) {
    if (!item) return [];
    return (env.anno.notes || [])
      .filter(x => hostOf(x.block_id) === item)
      .sort((a, b) => noteOrder(a.block_id) - noteOrder(b.block_id));
  }
  function notesCount() { return (env.anno.notes || []).length; }

  /* 笔记作者标签：**只有共享论文才有** ——
     后端只在论文有共享名单时才下发 `note.by`（没共享时字段直接被摘掉，见
     backend/records.py::anno_with_authors），所以这里“有 by 就画”即可，
     不需要前端再判一次权限/共享。自己写的加 `.me`，一眼能分出哪些是我写的。 */
  function authorChip(note) {
    if (!note || !note.by) return null;
    const who = el("span", "nwho", note.by);
    if (env.myName && note.by === env.myName) who.classList.add("me");
    return who;
  }

  function renderNotes(item) {
    if (!item || !item.nbox) return;
    const box = item.nbox;
    box.textContent = "";
    const list = notesOfBlock(item);
    const editing = env.editingKey;
    for (const n of list) {
      const isEditing = !!editing && editing === n.block_id;
      if (!env.showNotesOn && !isEditing) continue;      // 关掉“显示笔记”时只留正在编辑的那条
      box.appendChild(noteCardEl(item, n, n.block_id, isEditing));
    }
    // 正在新写、但还没有存下来的那条：先放一个空的编辑卡
    if (editing && hostOf(editing) === item &&
        !list.some(n => n.block_id === editing)) {
      box.appendChild(noteCardEl(item, null, editing, true));
    }
    box.hidden = box.childElementCount === 0;
    // 对象（图片 / 整块公式）有笔记时加个标记；句子笔记由 setAnnoRanges 画下划线
    if (item.el && (item.kind === "img" ||
        (item.kind === "blk" && !(item.sents || []).length))) {
      item.el.classList.toggle("obj-hasnote", list.length > 0 || !!editing);
    }
    syncExp(item);
  }
  function renderAllNotes() {
    // 笔记卡重画时清掉上一次悬停留下的 .note-hover（标注框不能卡在“不透明”状态）
    document.querySelectorAll(".note-hover").forEach(el => el.classList.remove("note-hover"));
    for (const id in itemById) renderNotes(itemById[id]);
    if (extraNoteHosts) for (const it of extraNoteHosts()) renderNotes(it);
    const nc = $("notesCount");
    if (nc) nc.textContent = notesCount();
  }

  function clipText(s, n) {
    s = String(s == null ? "" : s);
    return s.length > n ? s.slice(0, n) + "…" : s;
  }
  function isTableHost(item) {
    if (!item) return false;
    if (item.table) return true;
    return !!(item.el && item.el.querySelector &&
      item.el.querySelector(".ultable, .sytable, .lctable"));
  }
  function tableLabel(item) {
    const t = String((item && item.text) || "").trim();
    const first = t ? t.split("\n")[0].trim() : "";
    return "表格" + (first ? "：" + first : "");
  }
  /* 笔记卡片标题区：按 key 判断这条笔记挂在句子 / 公式 / 图片 / 表格上 */
  function notePreview(item, key) {
    const k = String(key || "");
    if (k.startsWith("@img:")) {
      const cls = item && item.imgClass ? item.imgClass : "";
      return { kind: "img", hk: "🖼️ 图片笔记", text: "图片" + (cls ? " · " + cls : "") };
    }
    if (k.startsWith("@fb:")) {
      let latex = "";
      for (const fb of (item && item.formulaBoxes) || []) {
        if (fb._noteKey === k) { latex = fb.dataset.latex || ""; break; }
      }
      return { kind: "formula", hk: "🧮 公式笔记", text: clipText("公式：" + latex, 60) };
    }
    const p = keyParts(k);
    const m = /^m(\d+)$/.exec(p.sub || "");
    if (m) {
      const f = item && item.inlineMath && item.inlineMath[parseInt(m[1], 10)];
      return { kind: "formula", hk: "🧮 公式笔记",
               text: clipText("公式：" + ((f && f.latex) || ""), 60) };
    }
    if (p.si >= 0) {
      const sentTxt = sentenceText(item, p.si) || "（原文句已不存在）";
      return { kind: "sentence", hk: "📝 笔记",
               text: "「" + (sentTxt.length > 60 ? sentTxt.slice(0, 60) + "…" : sentTxt) + "」" };
    }
    if (isTableHost(item)) {
      return { kind: "table", hk: "📊 表格笔记", text: clipText(tableLabel(item), 60) };
    }
    const latex = (item && (item.latex || item.text)) || "";
    return { kind: "formula", hk: "🧮 公式笔记", text: clipText("公式：" + latex, 60) };
  }
  function notePlaceholder(kind) {
    const what = kind === "img" ? "这张图" : kind === "formula" ? "这个公式"
               : kind === "table" ? "这张表格" : "这一句";
    return "写下对" + what + "的理解、疑问或批注…（支持 Markdown；Ctrl+Enter 保存，Esc 取消）";
  }

  /* 一条对象笔记 key → 它对应的图片/公式标注元素（悬停笔记卡时给它们加 .note-hover） */
  function noteMarkEls(key, item) {
    const k = String(key || "");
    if (!item) return [];
    if (k.startsWith("@img:")) return item.el ? [item.el] : [];
    if (k.startsWith("@fb:")) {
      return (item.formulaBoxes || []).filter(fb => fb._noteKey === k);
    }
    const p = keyParts(k);
    const m = /^m(\d+)$/.exec(p.sub || "");
    if (m) {
      const mi = m[1];
      return item.el ? Array.from(item.el.querySelectorAll(
        '.katex-inline[data-mi="' + mi + '"], .mathbox.inline[data-mi="' + mi + '"]')) : [];
    }
    if (p.si < 0 && item.el) {
      if (isTableHost(item)) {                 // 表格块
        return Array.from(item.el.querySelectorAll(".ultable, .sytable, .lctable"));
      }
      const mb = item.el.querySelector(".mathbox");   // 整块公式
      return mb ? [mb] : [item.el];
    }
    return [];
  }

  function noteCardEl(item, note, key, editing) {
    const card = el("div", "ncard" + (editing ? " editing" : ""));
    card.dataset.nkey = key;      // 稳定标识：布局重排（并排 ↔ 内嵌）时用它做 FLIP 过渡（见 r2-view.js）
    const info = notePreview(item, key);

    const head = el("div", "nhead");
    head.appendChild(el("span", "nhk", info.hk));
    const who = authorChip(note);
    if (who) head.appendChild(who);
    head.appendChild(el("span", "nsent", info.text));
    const acts = el("span", "nact");
    // 只读共享：不画写入口（不然点了才报 403，体验很差）
    if (!editing && canWrite()) {
      const bEdit = el("button", "", note ? "编辑" : "写笔记");
      bEdit.addEventListener("click", () => {
        env.editingKey = key; env.noteDraft = note ? note.text : "";
        renderNotes(item); relayoutPage(item.pi); focusNoteBox(item);
      });
      acts.appendChild(bEdit);
      if (note) {
        const bDel = el("button", "del", "删除");
        bDel.addEventListener("click", () => deleteNote(note, item));
        acts.appendChild(bDel);
      }
    }
    head.appendChild(acts);
    card.appendChild(head);

    if (editing) {
      const ta = el("textarea", "ntext");
      ta.placeholder = notePlaceholder(info.kind);
      ta.value = env.noteDraft;
      ta.addEventListener("input", () => { env.noteDraft = ta.value; relayoutPage(item.pi); });
      ta.addEventListener("keydown", e => {
        if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); saveNote(item, key); }
        else if (e.key === "Escape") { e.preventDefault(); cancelNoteEdit(item); }
      });
      card.appendChild(ta);
      const row = el("div", "nrow");
      const bSave = el("button", "btn primary", "保存笔记");
      bSave.addEventListener("click", () => saveNote(item, key));
      const bCancel = el("button", "btn ghost", "取消");
      bCancel.addEventListener("click", () => cancelNoteEdit(item));
      row.append(bSave, bCancel);
      card.appendChild(row);
    } else {
      /* 笔记正文走 Markdown 渲染（r2-md.js，与 AI 对话同一套：标题/列表/粗体/代码/表格…；
         未加载到 R2Md 时退回纯文本），公式再由 KaTeX 就地渲染 */
      const body = el("div", "nbody md");
      noteMd(body, note ? note.text : "");
      card.appendChild(body);
    }
    /* 鼠标在对应笔记卡上：对应的标注框（默认 50% 红）变不透明 */
    const markHover = on => {
      for (const mark of noteMarkEls(key, item)) mark.classList.toggle("note-hover", on);
    };
    card.addEventListener("mouseenter", () => markHover(true));
    card.addEventListener("mouseleave", () => markHover(false));
    return card;
  }

  /* ---------- 笔记正文：Markdown + 行内数学 ----------
     先用 r2-md.js 渲染 Markdown（注意：其中的 `$…$` / `\(…\)` 会原样保留成文本），
     再借 r2-math.js 的 renderInlineMath() 就地换成 KaTeX。KaTeX 没加载过时先显示原文字，
     懒加载完成后再把所有笔记重画一遍（只试一次，失败就保持原文字）。 */
  let noteMathTried = false;
  function noteMd(host, text) {
    const s = text == null ? "" : String(text);
    host.classList.add("md");
    if (!window.R2Md || typeof window.R2Md.render !== "function") {
      host.textContent = s;
      return;
    }
    try { window.R2Md.render(host, s); } catch (e) { host.textContent = s; }
    noteMdMath(host, s);
  }
  function noteMdMath(host, text) {
    if (!renderInlineMath || !window.R2Md || !window.R2Md.hasMath(text)) return;
    // loose：笔记里的 `$…$` 是用户自己写的公式，不走「必须含 \ _ ^ { }」的防货币启发式，
    // 否则 $x=1$、$n_k$ 这种简单公式会原样留着不渲染。
    const paint = () => {
      try { renderInlineMath(host, { loose: true }); } catch (e) { /* ignore */ }
    };
    if (!katexReady || katexReady()) { paint(); return; }
    if (!ensureKatex || noteMathTried) return;
    noteMathTried = true;
    ensureKatex().then(ok => {
      if (!ok) return;
      renderAllNotes();            // 重画后 katexReady() 已为 true，noteMd 会直接渲染公式
      relayoutAll();
      refreshSideList();
      if (env.sel) { updateBar(); placeBar(true); }
    });
  }

  function focusNoteBox(item) {
    setTimeout(() => {
      const ta = item.nbox.querySelector("textarea");
      if (ta) { ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length); }
    }, 40);
  }

  /* 任意笔记 key 的页码下标（@img / @fb 直接从 key 里取；其余按块 id 查） */
  function pageIndexOfKey(key) {
    const k = String(key || "");
    if (k.startsWith("@img:") || k.startsWith("@fb:")) {
      const pi = parseInt(k.split(":")[1], 10);
      return isNaN(pi) ? -1 : pi;
    }
    const p = keyParts(k);
    const it = findItem(p.id);
    if (it && typeof it.pi === "number") return it.pi;
    if (pageOfBlockId) {
      const pi = pageOfBlockId(p.id);
      return pi >= 0 ? pi : -1;
    }
    return -1;
  }
  /* 打开指定 key 的内嵌笔记编辑器（句子 / 公式 / 图片都走这一条） */
  function openTargetNote(key, forceFocus) {
    if (!key || !needWrite()) return false;
    const host = hostOf(key);
    if (!host) {
      const pi = pageIndexOfKey(key);
      if (pi >= 0 && env.ensurePage) {
        env.ensurePage(pi).then(ok => { if (ok) openTargetNote(key, forceFocus); });
      } else {
        toast("这条笔记对应的内容还没加载出来");
      }
      return false;
    }
    const note = noteOf(key);
    env.editingKey = key;
    env.noteDraft = note ? note.text : "";
    if (!env.showNotesOn) { env.showNotesOn = true; $("chkShowNotes").checked = true; }
    renderNotes(host);
    relayoutAll();          // 首条笔记会触发“预留右侧批注栏”(可能需要整体重排)
    updateBar(); placeBar(true);
    if (forceFocus) focusNoteBox(host);
    return true;
  }

  // 选中句子 / 图片 / 整块公式 → 在它下面打开(或激活)内嵌笔记卡片
  function openNoteEditor(forceFocus) {
    if (!env.sel) { toast("请先选中一个句子、公式或图片"); return; }
    const target = env.sel.target;
    if (target && target.key) { openTargetNote(target.key, forceFocus); return; }
    if (!needWrite()) return;
    const anchor = selAnchor();
    if (!anchor) { toast("请先选中一个句子"); return; }
    const key = sentKey(anchor.item, anchor.si);
    if (selCount() > 1) toast("多选时笔记挂在所选的第 1 句上");
    openTargetNote(key, forceFocus);
  }
  // 工具条上的「公式笔记」：选中的句子旁边点过某个公式（行内公式 / 页面公式框）
  function openFormulaNoteEditor(forceFocus) {
    const ft = env.sel && env.sel.formulaTarget;
    if (!ft || !ft.key) { toast("请先点选一个公式"); return; }
    openTargetNote(ft.key, forceFocus);
  }

  function cancelNoteEdit(item) {
    env.editingKey = null; env.noteDraft = "";
    if (item) renderNotes(item);
    relayoutAll();          // 草稿取消后如果一条笔记都没了就收回预留
    updateBar(); if (env.sel) placeBar(true);
  }

  async function saveNote(item, key) {
    const ta = item.nbox.querySelector("textarea");
    const text = (ta ? ta.value : env.noteDraft).trim();
    if (!text) { toast("笔记内容为空"); return; }
    if (!needWrite()) return;
    try {
      env.anno = await api(`/api/doc/${docId}/anno`, {
        method: "POST", json: { action: "add_note", block_id: key, text },
      });
      env.editingKey = null; env.noteDraft = "";
      toast("笔记已保存 ✓");
      applyAnnoRefresh();
      env.markAiStale();
    } catch (err) { toast(err.message); }
  }

  async function deleteNote(note, item) {
    if (!needWrite()) return;
    if (!confirm("删除这条笔记？")) return;
    try {
      env.anno = await api(`/api/doc/${docId}/anno`, {
        method: "POST", json: { action: "remove_note", note_id: note.id },
      });
      if (env.editingKey === note.block_id) { env.editingKey = null; env.noteDraft = ""; }
      toast("笔记已删除");
      applyAnnoRefresh();
      env.markAiStale();
      if (item) relayoutPage(item.pi);
    } catch (err) { toast(err.message); }
  }

  $("chkShowNotes").addEventListener("change", e => {
    env.showNotesOn = e.target.checked;
    if (!env.showNotesOn) { env.editingKey = null; env.noteDraft = ""; }
    renderAllNotes();
    relayoutAll();
  });

  /* ---- 右侧笔记栏：句子笔记总览 + 独立笔记编辑 ---- */
  function sideOpen() { document.body.classList.add("side-open"); $("side").classList.add("open"); relayoutAll(); }
  function sideClose() { document.body.classList.remove("side-open"); $("side").classList.remove("open"); relayoutAll(); }
  $("btnNotes").addEventListener("click", () => {
    const isOpen = $("side").classList.contains("open");
    if (isOpen) sideClose(); else { sideOpen(); refreshSideList(); }
  });
  $("closeSide").addEventListener("click", sideClose);
  $("newFreeNote").addEventListener("click", () => openFreeEditor());

  function refreshSideList() {
    const list = $("spList");
    $("newFreeNote").hidden = !canWrite();
    list.textContent = "";
    const notes = (env.anno.notes || []).slice().reverse();
    const freeNotes = (env.anno.free_notes || []).slice().reverse();
    const total = notes.length + freeNotes.length;
    $("spCount").textContent = total ? total + " 条" : "";
    $("notesCount").textContent = total;
    if (freeDraft) renderFreeEditor(list);
    if (!total) {
      const d = el("div", "sp-empty");
      d.innerHTML = '<div class="big">💡</div>可以新建独立笔记，或点选论文中的句子、图片、公式、表格添加关联笔记';
      list.appendChild(d);
    }
    for (const n of freeNotes) renderFreeNoteCard(list, n);
    for (const n of notes) {
      const srcInfo = noteSource(n.block_id);
      const item = srcInfo.item;
      const card = el("div", "note-card");
      const p = keyParts(n.block_id);
      if (item && p.si >= 0 && isSelRef(item, p.si)) card.classList.add("cur");
      const shown = srcInfo.label.length > 90 ? srcInfo.label.slice(0, 90) + "…" : srcInfo.label;
      const src = el("div", "sent-src",
        "第 " + (srcInfo.page || "?") + " 页 · " + shown);
      const body = el("div", "body", n.text);
      const row = el("div", "row");
      const b1 = el("button", "", "定位"); b1.style.color = "var(--accent)";
      b1.addEventListener("click", () => jumpToKey(n.block_id));
      row.appendChild(b1);
      if (canWrite()) {                    // 只读共享：抽屉里也不给写入口
        const b2 = el("button", "", "编辑");
        const b3 = el("button", "del", "删除");
        b2.addEventListener("click", () => { jumpToKey(n.block_id, false); openTargetNote(n.block_id, true); });
        b3.addEventListener("click", () => deleteNote(n, item));
        row.append(b2, b3);
      }
      const who = authorChip(n);
      if (who) card.appendChild(who);      // 共享论文：先标「谁写的」
      card.append(src, body, row);
      list.appendChild(card);
    }
  }
  /* 侧栏里一条笔记的来源说明：第几页 + 原句 / 图片 / 公式 */
  function noteSource(key) {
    const k = String(key || "");
    let item = hostOf(k), page = 0, label = "";
    if (k.startsWith("@img:")) {
      const pi = parseInt(k.split(":")[1], 10);
      if (!isNaN(pi)) page = pi + 1;
      const cls = item && item.imgClass ? item.imgClass : "";
      label = "图片" + (cls ? " · " + cls : "");
    } else if (k.startsWith("@fb:")) {
      const pi = parseInt(k.split(":")[1], 10);
      if (!isNaN(pi)) page = pi + 1;
      let latex = "";
      for (const fb of (item && item.formulaBoxes) || []) {
        if (fb._noteKey === k) { latex = fb.dataset.latex || ""; break; }
      }
      label = "公式" + (latex ? "：" + "$" + latex + "$" : "");
    } else {
      const p = keyParts(k);
      if (!item) item = findItem(p.id);
      if (item && typeof item.pi === "number") page = item.pi + 1;
      else if (pageOfBlockId) { const pi = pageOfBlockId(p.id); if (pi >= 0) page = pi + 1; }
      const m = /^m(\d+)$/.exec(p.sub || "");
      if (m) {
        const f = item && item.inlineMath && item.inlineMath[parseInt(m[1], 10)];
        label = "公式" + (f && f.latex ? "：" + "$" + f.latex + "$" : "");
      } else if (p.si >= 0) {
        label = (item && item.sents && item.sents[p.si]) ? item.sents[p.si].text : "（原文句已不存在）";
      } else if (isTableHost(item)) {
        label = tableLabel(item);
      } else if (item && (item.latex || (item.sents || []).length === 0)) {
        label = "公式" + (item.latex ? "：" + "$" + item.latex + "$" : "");
      } else if (item && item.text) {
        label = item.text;
      } else {
        label = "（原文句已不存在）";
      }
    }
    if (!page && item && typeof item.pi === "number") page = item.pi + 1;
    return { item, page, label };
  }
  function openFreeEditor(note = null) {
    if (!needWrite()) return;
    freeDraft = note
      ? { id: note.id, title: note.title || "", text: note.text || "" }
      : { id: "", title: "", text: "" };
    sideOpen();
    refreshSideList();
    const input = $("spList").querySelector(".free-note-editor textarea");
    if (input) input.focus();
  }
  function renderFreeEditor(list) {
    const box = el("div", "free-note-editor");
    box.appendChild(el("b", "", freeDraft.id ? "编辑独立笔记" : "新建独立笔记"));
    const title = el("input");
    title.type = "text";
    title.maxLength = 200;
    title.placeholder = "标题（可选）";
    title.value = freeDraft.title;
    title.addEventListener("input", () => { freeDraft.title = title.value; });
    const text = el("textarea");
    text.maxLength = 12000;
    text.placeholder = "写下要保存的内容…";
    text.value = freeDraft.text;
    text.addEventListener("input", () => { freeDraft.text = text.value; });
    const row = el("div", "row");
    const save = el("button", "btn primary", "保存");
    save.addEventListener("click", saveFreeNote);
    const cancel = el("button", "btn ghost", "取消");
    cancel.addEventListener("click", () => { freeDraft = null; refreshSideList(); });
    row.append(save, cancel);
    box.append(title, text, row);
    list.appendChild(box);
  }
  async function saveFreeNote() {
    if (!needWrite()) return;
    const draft = freeDraft;
    if (!draft || !draft.text.trim()) { toast("笔记内容不能为空"); return; }
    try {
      env.anno = await api(`/api/doc/${docId}/anno`, {
        method: "POST",
        json: { action: draft.id ? "update_free_note" : "add_free_note",
          note_id: draft.id || undefined, title: draft.title.trim(), text: draft.text.trim() },
      });
      freeDraft = null;
      applyAnnoRefresh();
      env.markAiStale();
      toast("独立笔记已保存 ✓");
    } catch (err) { toast(err.message); }
  }
  function renderFreeNoteCard(list, note) {
    const card = el("div", "note-card free-note-card");
    card.dataset.noteId = note.id;
    if (note.title) card.appendChild(el("b", "free-note-title", note.title));
    const who = authorChip(note);
    if (who) card.appendChild(who);
    card.appendChild(el("div", "sent-src", "独立笔记"));
    card.appendChild(el("div", "body", note.text || ""));
    const row = el("div", "row");
    const locate = el("button", "", "定位");
    locate.addEventListener("click", () => jumpToNoteId(note.id));
    row.appendChild(locate);
    if (canWrite()) {
      const edit = el("button", "", "编辑");
      edit.addEventListener("click", () => openFreeEditor(note));
      const remove = el("button", "del", "删除");
      remove.addEventListener("click", () => deleteFreeNote(note));
      row.append(edit, remove);
    }
    card.appendChild(row);
    list.appendChild(card);
  }
  async function deleteFreeNote(note) {
    if (!needWrite()) return;
    if (!confirm("删除这条独立笔记？")) return;
    try {
      env.anno = await api(`/api/doc/${docId}/anno`, {
        method: "POST", json: { action: "remove_free_note", note_id: note.id },
      });
      applyAnnoRefresh();
      env.markAiStale();
      toast("独立笔记已删除");
    } catch (err) { toast(err.message); }
  }
  /* 定位到某条笔记的锚点（句子 / 公式 / 图片），并滚动过去。逐页加载时先把目标页取回来。 */
  function jumpToKey(key, scroll = true) {
    const k = String(key || "");
    const host = hostOf(k);
    const pi = pageIndexOfKey(k);
    if (!host && pi >= 0 && env.ensurePage) {
      env.ensurePage(pi).then(ok => { if (ok) jumpToKey(k, scroll); });
      return false;
    }
    let el = null;
    if (selectNoteKey) el = selectNoteKey(k);
    if (!el && host && host.el) el = host.el;
    if (!el) {
      const p = keyParts(k);
      const item = findItem(p.id);
      if (item) {
        if (p.si >= 0 && item.sents && item.sents[p.si]) selectSentence(item, p.si);
        el = item.el;
      }
    }
    if (!el) return false;
    if (scroll) {
      const r = el.getBoundingClientRect();
      window.scrollBy({ top: toScrollDelta(r.top - 130), behavior: "smooth" });
    }
    return true;
  }
  function jumpToNoteId(noteId) {
    const anchored = (env.anno.notes || []).find(n => n.id === noteId);
    if (anchored) {
      const key = anchored.block_id;
      // 页还没建：交给 jumpToKey 内部 ensurePage 后再定位
      if (!hostOf(key) && pageIndexOfKey(key) < 0) return false;
      return jumpToKey(key) !== false;
    }
    const free = (env.anno.free_notes || []).find(n => n.id === noteId);
    if (!free) return false;
    sideOpen();
    refreshSideList();
    requestAnimationFrame(() => {
      const card = Array.from($("spList").querySelectorAll("[data-note-id]"))
        .find(node => node.dataset.noteId === noteId);
      if (card) card.scrollIntoView({ behavior: "smooth", block: "center" });
    });
    return true;
  }
  function applyAnnoRefresh() {
    for (const id in itemById) { const it = itemById[id]; setAnnoRanges(it); rebuildItem(it); }
    renderAllNotes();
    relayoutAll();
    refreshSideList();
    renderTocAi();                     // 笔记条数变了：目录侧栏那块也刷新一下
    if (env.sel) { updateBar(); placeBar(true); }
  }

  /* 切主题：正文颜色与高亮的荧光样式都要重算一遍（全是 inline 样式，CSS 盖不住） */
  window.addEventListener("themechange", () => {
    inkCache.clear();
    renderHmenuSwatches();
    if (!env.DOC) return;
    render();
    applyAnnoRefresh();
  });

  /* ============ 对外接口 ============ */
  return { notesOfBlock, notesCount, renderAllNotes, openNoteEditor, openFormulaNoteEditor,
    refreshSideList, openSidePanel: () => { sideOpen(); refreshSideList(); }, jumpToNoteId };
};
