/* ============ 版面布局：从 reader2.js 拆出来的模块 ============
   负责“渲染完成之后”的一切摆位：
     · 页面宽度与批注栏（`computePageTarget` / `applyNoteChrome`）；
     · 卡片（译文 / 笔记 / 所选句译文）把下面的版式顶开（`relayoutPage`）；
     · 右侧批注栏里笔记卡自上而下避让（`layoutSideNotes`）；
     · 文末 AI 面板宽度不够时的上下堆叠（`layoutAi`）。
   它是所有模块的“枢纽”：笔记 / 目录 / AI 三个模块都要反向调用 relayoutAll、relayoutPage。

   跨模块共享（装配见 reader2.js）：
     · curPageW / noteSide / noteW / noteLeft  本模块既读又写 → getter + setter
     · DOC / pages / itemById 系稳定引用（DOC 换论文会整体替换 → getter）
     · notesCount / notesOfBlock（r2-notes）、tocPanelOpen / TOC_W（r2-nav）装配在本段
       之后 → 转发调用，避免 TDZ
   ============================================================================ */
window.R2Layout = function (env) {
  "use strict";
  const $ = env.$;          // #id 查询（reader2 的局部简写）

  /* 页面比例（--page-scale）先按上次算出来的值铺上：文档没加载完时它还没人写，
     底部 AI 卡片这类浮层就会先按大字号出现、等版式算完才跳成小字号。
     页面实际的字体尺寸在 render() 里由 applyNoteChrome() 重新算，这里只影响"加载中"那一瞬。 */
  const PAGE_SCALE_KEY = "paperReader.pageScale";
  let pageScaleSaved = "";      // 上次写进 localStorage 的值：一样就不重复写（缩放时会反复调用）
  try {
    const savedScale = localStorage.getItem(PAGE_SCALE_KEY);
    if (savedScale) document.body.style.setProperty("--page-scale", savedScale);
  } catch (e) { /* storage unavailable */ }

  /* ================= 布局 =================
     两种展开形式：
       1) 译文卡：留在句子下方，把后续版式内容顶开(“顶开版式”)；
       2) 笔记卡：绝对定位在**页面右侧的批注栏**里，纵向对齐笔记对应句子所在行
          —— 与正文同高、不占版面；同页多张卡自上而下依次避让。
     有笔记时会给页面右侧“预留”批注栏宽度(见 --note-reserve)：
       窗口够宽 → 页面保持原尺寸并整体左移，右边让出批注栏；
       窗口不够宽 → 页面按可用宽度等比缩小(fit)，保证能并排；
       实在放不下(可用宽度 < 520px，或右侧面板展开中) → 笔记回到句子下方内嵌。 */
  function xOverlap(a, b, aw) {
    const w = aw || a.w;
    return Math.max(0, Math.min(a.x + w, b.x + b.w) - Math.max(a.x, b.x)) > 1;
  }
  /* ================= 栏（column）几何 =================
     译文/笔记卡片的宽度要跟**所在栏**一致，不能跟「块」一致：
     一个块常常只是同一行被公式切开的一小段（宽度忽大忽小），按块宽出卡就会
     一行宽一行窄、同一页里参差不齐。

     判定用**左边缘聚类**：一栏的正文绝大多数都从栏起点开始，而「从行中间开始的块」
     （公式切开的后半段）数量少、左边缘也各不相同，很自然会被筛掉。
     单栏论文 ⇒ 只有一个簇，栏宽 = 该簇里最长那一行；双栏论文 ⇒ 每栏一个簇。 */
  const COL_TOL = 16;        // 左边缘相差 ≤ 这个值算同一个「栏起点」
  const COL_MERGE = 24;      // 两个候选栏起点离得这么近 → 合并（首行缩进而已，不是分栏）
  function pageColumns(items) {
    const boxes = items.filter(it => it.kind === "blk" && (it.w || 0) > 8 && (it.h || 0) > 2);
    if (!boxes.length) return [];
    let left = Infinity, right = -Infinity;
    for (const b of boxes) { left = Math.min(left, b.x); right = Math.max(right, b.x + b.w); }
    const textW = right - left;
    if (!(textW > 0)) return [];

    const sorted = boxes.slice().sort((a, b) => a.x - b.x);
    const clusters = [];
    for (const b of sorted) {
      const last = clusters[clusters.length - 1];
      if (last && b.x - last.x <= COL_TOL) last.items.push(b);
      else clusters.push({ x: b.x, items: [b] });
    }
    // 太小的簇是「从行中间开始的碎片」，不当栏起点
    const minN = Math.max(2, Math.round(boxes.length * 0.15));
    let kept = clusters.filter(c => c.items.length >= minN);
    if (!kept.length) kept = [clusters.reduce((a, b) => (b.items.length > a.items.length ? b : a))];
    // 首行缩进造成的近邻簇并回左栏
    const merged = [];
    for (const c of kept) {
      const last = merged[merged.length - 1];
      if (last && c.x - last.x <= COL_MERGE) last.items.push(...c.items);
      else merged.push({ x: c.x, items: c.items.slice() });
    }
    // 栏宽 = 该簇里**行右边缘的 80 分位**：
    //   单栏论文大多数行都是满行 → 取到的是真正的栏右边界；
    //   少数短行（小节标题、最后一行）和跨栏 caption 都当成离群值忽略掉。
    //   ⚠️ 不能用「排除宽块再取 max」：单栏论文的正文本身就是最宽的那些块，
    //   把它们排除后只剩短行，栏宽会被算成 209px（线上踩过）。
    return merged.map(c => {
      const rights = c.items.map(b => b.x + b.w).sort((a, b) => a - b);
      const idx = Math.min(rights.length - 1, Math.floor((rights.length - 1) * 0.8));
      return { x: c.x, w: Math.max(1, rights[idx] - c.x) };
    });
  }
  // 某个块属于哪一栏（取横向重叠最多的那栏）；明显比栏还宽的块用它自己的范围
  function columnOf(it, cols) {
    if (!cols.length) return null;
    let best = null, bestOv = 0;
    for (const c of cols) {
      const ov = Math.min(it.x + it.w, c.x + c.w) - Math.max(it.x, c.x);
      if (ov > bestOv) { bestOv = ov; best = c; }
    }
    if (!best) return null;
    if (it.w > best.w + 4 && bestOv < it.w * 0.7) return { x: it.x, w: it.w };
    return best;
  }
  /* 块的视觉行数（卡片定宽用）：本地/Surya 一块是一行一个 `.ln`（linesData 逐行）；
     Unlimited-OCR 是流式排版的整段，块内换行由 ulLineBreaks() 还原成 `<br>`。 */
  function visualLineCount(it) {
    const lds = it.linesData || [];
    if (lds.length > 1) return lds.length;
    const el = it.el && it.el.querySelector(".ulln");
    if (!el) return 1;
    const br = el.getElementsByTagName("br").length;
    if (br) return br + 1;
    const lh = parseFloat(getComputedStyle(el).lineHeight) || 0;
    return lh > 0 ? Math.max(1, Math.round(el.offsetHeight / lh)) : 1;
  }
  // 页面尺寸与批注栏宽度只跟窗口/缩放/有无笔记有关，不依赖已渲染的 DOM
  /* Unlimited-OCR 文档的默认显示比例。
     这一套解析给的是 PDF 真实字号（正文 12pt、标题 28pt），按 CSS_W(900) 铺满后
     比网页阅读习惯大一号。这里把**页面基准宽度**乘一个系数 —— 因为 S = pageW / PDF宽，
     所以正文/标题/公式/图片/行高/文字坐标全部同比例缩，块与块的相对位置一点不变。
     （只缩 font-size 不行：版式是绝对定位的，字号变小后每段底部会空出一截。）
     1 = 与 PDF 等比，0.8 = 更小。只影响 parser=unlimited_ocr 的文档。 */
  const DOC_SCALE = 0.85;
  function basePageW() {
    const p = env.DOC && env.DOC.parser;
    const k = (p === "unlimited_ocr" || p === "unlimited_ocr_online") ? DOC_SCALE : 1;
    return env.CSS_W * k;
  }
  /* `zt` = 想按**哪个缩放档位**算（不传 = 当前 `<html>` 上那个）。
     缩放过渡期间版式还没落位，GZ() 还是旧值，要在动画开跑之前预判
     「目标档位下笔记栏还放不放得下」就得显式传它（见 switchSideFor）。 */
  function computePageTarget(zt) {
    /* 页面宽度**只由「文档基准宽 × 缩放档位」决定** —— 用户点了几倍就是几倍。
       走 <html> zoom 时 zoom 已经把页面放大到视觉上（所以 pageW 保持基准宽即等于
       「基准 × 档位」）；不支持 zoom 的老浏览器才直接把基准宽乘上档位。
       ⚠️ 以前这里还要跟「可用宽度」取 min（`pageW = min(want, room)`），那等价于
       「永远不允许横向滚动」：放大后布局视口只剩 clientWidth/zoom，目录(300)与笔记栏(25%)
       的占位又不变 → 页面被压回去。实测 1485px 窗口、120% 开目录：918 → 711 视觉宽，
       工具栏从 120% 掉到 93%（点放大反而变小）。现在放不下就横向滚动。
       `room` 仍然要算 —— 它只用来判断**笔记栏能不能并排**（并排时页面右侧得留出批注栏）。 */
    const z = zt > 0 ? zt : 0;
    /* 目标档位下的布局视口宽（clientWidth 是视觉宽，不随 zoom 变 → 可以直接除）；
       不传 zt 时仍用当前档位的 vpW()，与改前完全一致。 */
    const clientW = (z && env.vpWAt) ? env.vpWAt(z) : env.vpW();
    const want = env.ZOOM_OK ? basePageW() : basePageW() * (z || env.ZOOM());
    const drawerOpen = !!($("side") && $("side").classList.contains("open"));
    // 左侧目录展开时也要给它让出宽度，否则页面会被盖住
    const tocW = env.tocPanelOpen() ? env.TOC_W : 0;
    const need = env.notesCount() > 0 || !!env.editingKey;      // 有笔记(或正在写)才预留
    const reserve = clamp(Math.round(clientW * 0.25), 210, 330);
    const room = clientW - reserve - tocW - 36;         // 让出批注栏/目录后页面能用多宽
    /* 笔记栏能不能并排：页面宽度不再自动缩小，所以必须保证「页面 + 批注栏 + 目录」
       真的放得下才并排（room 里已经扣掉了批注栏与目录）。放不下就退回句子下方内嵌 ——
       否则页面会把批注栏挤出屏幕，右边留一条空白 + 多出一段横向滚动。 */
    const side = !drawerOpen && env.showNotesOn && need && room >= want;
    return {
      side, reserve, tocW,
      noteW: Math.max(190, reserve - 28),
      pageW: want,
    };
  }
  function applyNoteChrome(t) {
    document.body.classList.toggle("notes-side", t.side);
    document.body.style.setProperty("--note-reserve", t.reserve + "px");
    // 卡片(译文/笔记)字号跟着页面的实际渲染比例走，和正文一起缩放
    // (夹紧到 0.78~1.2，避免页面很小时字小到看不清)
    const scale = clamp(t.pageW / env.CSS_W, 0.78, 1.2).toFixed(3);
    document.body.style.setProperty("--page-scale", scale);
    // 记下来给下次进来时用（见上面的 PAGE_SCALE_KEY）：刷新后首帧就是对的字号
    if (scale !== pageScaleSaved) {
      pageScaleSaved = scale;
      try { localStorage.setItem(PAGE_SCALE_KEY, scale); } catch (e) { /* storage unavailable */ }
    }
    env.noteSide = t.side;
    env.noteW = t.noteW;
    env.noteLeft = t.pageW + 14;                            // 页面坐标：贴着页面右边线外侧
  }
  /* ---- 重排过渡：正文块的位移（shift）插值 ----
     并排 ↔ 内嵌切换要重建 DOM，卡片位置一变，下方正文会被「顶开」—— `it.shift`
     （写到 `.blk` 的 translateY，连同页面级公式框 `.fbox`）以前也是瞬时的。
     这里把重排前后同一块的两份位移都拿到，重排后先把块摆回旧位移，再跟卡片的 FLIP
     共用同一根时间轴插值到新位移（时长/缓动完全一致，卡与正文不会错拍）。
     ⚠️ 块的 transform 本来就被 shift 占用，所以不能套 FLIP，只能自己插值；
     ⚠️ `.fbox` 不在块的 DOM 子树里，必须跟着一起平移（与 relayoutPage 同口径）。 */
  function captureShift() {
    const out = {};
    (env.pages || []).forEach((pg, pi) => {
      (pg.items || []).forEach((it, i) => {
        if (!it.el) return;
        out[pi + "#" + i] = { kind: it.kind, shift: it.shift || 0 };
      });
    });
    return out;
  }
  function shiftTween(oldShift) {
    const all = [];
    (env.pages || []).forEach((pg, pi) => {
      (pg.items || []).forEach((it, i) => {
        if (!it.el) return;
        const o = oldShift[pi + "#" + i];
        if (o && o.kind === it.kind && Math.abs((it.shift || 0) - o.shift) >= 0.5) {
          all.push({ el: it.el, from: o.shift, to: it.shift || 0, fbs: it.formulaBoxes || [] });
        }
      });
    });
    /* 先把所有块/公式框恢复成布局值：上一次过渡被打断时不会留下旧插值 */
    (env.pages || []).forEach(pg => (pg.items || []).forEach(it => {
      if (!it.el) return;
      const v = it.shift ? "translateY(" + it.shift + "px)" : "";
      it.el.style.transform = v;
      const fbs = it.formulaBoxes || [];
      for (let i = 0; i < fbs.length; i++) fbs[i].style.transform = v;
    }));
    if (!all.length) return null;
    return function (q) {
      for (let i = 0; i < all.length; i++) {
        const t = all[i];
        const v = q >= 1 ? t.to : t.from + (t.to - t.from) * q;
        const s = Math.abs(v) < 0.05 ? "" : "translateY(" + (q >= 1 ? v : v.toFixed(2)) + "px)";
        t.el.style.transform = s;
        for (let j = 0; j < t.fbs.length; j++) t.fbs[j].style.transform = s;
      }
    };
  }
  /* ============ 「并排批注栏 ↔ 收回句子下方」的模式切换 ============
     笔记卡一直都在 `.exp` 里，两种模式的区别只是 `applyNoteSide` 写的 position/left/width
     + `relayoutPage` 里算不算它的高度（见 `inlineNotes`）—— 所以**不需要重建 DOM**：
     `applyNoteChrome(t)` 换掉 body 类 / `--note-reserve` / noteW，再重排「有笔记卡的页」即可。
     ⚠️ 别再退回 render()：页面宽度与版式坐标一点没变，整篇重建却要重造 15 页 / 9k 元素、
        重跑 finalize（公式框重新 fit 实测 ~0.7s）再整篇布局一次，全都压在缩放落位后的
        同一帧里 —— 实测单个长任务 2273ms，画面先冻住、之后笔记卡才滑出去。
     卡片与正文块的位移走 FLIP（`env.flipPlay`，与缩放过渡同一套时长/缓动）；
     `done` 在动画收尾时回调一次（「先切模式、再缩放」靠它接力，见 switchSideFor）。 */
  function applySideSwitch(t, done) {
    const flip = env.flipCapture ? env.flipCapture() : null;
    const shift0 = captureShift();
    applyNoteChrome(t);                       // body.notes-side + --note-reserve + noteW/noteLeft
    layoutAi();                               // 预留宽度变了，文末 AI 面板的左右/上下堆叠要重判
    /* 只有「有笔记卡的页」会变（顶开量算不算笔记卡高度就取决于这个模式），
       其余页的版式坐标一动没动 —— 没必要挨页重量。 */
    for (let pi = 0; pi < env.pages.length; pi++) {
      const pg = env.pages[pi];
      if (!pg || !(pg.items || []).some(it => it.nbox && !it.nbox.hidden)) continue;
      relayoutPage(pi);
    }
    const tween = shiftTween(shift0);         // 新位移已经写好 → 返回的 tween 先把它们摆回旧值
    if (env.flipPlay) env.flipPlay(flip, tween, done);
    else { if (tween) tween(1); if (done) done(); }
    env.paintFormulaMarks();                  // 公式框跟着挪了，高亮命中要重新对一遍
  }
  /* 缩放跨过「并排 ↔ 内嵌」临界时，**先**把笔记卡移到位、动画结束后**再**启动缩放过渡。
     原因：切模式本身只要几十毫秒（动不到主线程），但缩放落位（写 `<html> zoom`）要整篇
     重排 0.7~1.8s；如果反过来先缩放，FLIP 动画只能排在那次重排之后才跑得起来 ——
     用户看到的就是「缩放完 ⇒ 冻一下 ⇒ 卡片才慢慢滑出去」。先切模式则重排那一帧前后
     画面完全一致（卡片已经在终位），卡顿看不见。
     `zt` = 目标档位（按 vpWAt 预判该档位下还放不放得下批注栏）；返回 true 表示
     接管了这次缩放 —— 缩放过渡由 `done` 里启动。 */
  function switchSideFor(zt, done) {
    if (!env.DOC || !env.pages.length) return false;
    const t = computePageTarget(zt);
    if (t.side === env.noteSide) return false;
    applySideSwitch(t, done);
    return true;
  }
  /* `only` = 只重排这几页（Set，逐页加载时空口令：每次只排刚挂上的页，
     其余页的 DOM 一动没动，没必要重新量）。不传 = 全部页。 */
  function relayoutAll(only) {
    syncReadCenter();                                // 目录/抽屉开合会改预留宽度 → 中线先更新
    if (!env.DOC || !env.pages.length) return;      // 论文还没加载好（或加载失败）：别去碰 DOM
    const t = computePageTarget();
    if (Math.abs(t.pageW - env.curPageW) > 0.5) { env.render(); return; }   // 页面尺寸变了 → 整体重排
    /* 页面宽度现在与缩放档位无关（只跟文档基准宽走），所以改缩放不再需要整篇重建；
       「并排 ↔ 内嵌」的模式变了也只原地切一次（见 applySideSwitch 上方）。
       （缩放跨临界时，r2-nav 会先用 switchSideFor 把这一步提到缩放过渡之前。） */
    if (t.side !== env.noteSide) { applySideSwitch(t); return; }
    applyNoteChrome(t);
    layoutAi();
    env.pages.forEach((pg, pi) => {
      if (only && !only.has(pi)) return;
      relayoutPage(pi);
    });
    // 版式（含公式框位移）刚定下来：高亮公式框的“命中”是按几何算的，要重新对一遍
    env.paintFormulaMarks();
  }

  /* 文末面板：宽度不够时从“左右”变“上下”（.ai-stacked），上下结构下两块等宽。
     判断方式是先把类去掉、量一下两块是否真的落在同一行 —— 比猜一个阈值可靠
     （换行临界是两块 flex-basis 之和，改 CSS 后这里不用跟着改）。
     量完立刻恢复，整个过程在同一个任务里完成，不会闪。 */
  function layoutAi() {
    const box = $("aiBody"), chat = $("aiChat"), sum = $("aiSum");
    if (!box || !chat || !sum) return;
    box.classList.remove("ai-stacked");
    const wrapped = Math.abs(chat.offsetTop - sum.offsetTop) > 2;
    if (wrapped) box.classList.add("ai-stacked");
  }

  /* ---------- 页面卡片中线：浮动胶囊（页码 / AI 收起胶囊）的横向锚点 ----------
     这两个胶囊是 position: fixed，之前以**窗口**中线居中：目录（左 300px）或
     笔记抽屉（右 384px）一打开，正文整体平移，胶囊却留在原处 → 视觉错位。
     现在量的是**页面卡片 .page 自身的中线**（两枚胶囊由 r2-ai.js / .pageind 拼成
     一整个组，组的水平中心对齐这条线），写进 CSS 变量 --page-cx，
     CSS 里用 left: calc(var(--page-cx) + …) 定位。
     ⚠️ 不要退回用 #pages 容器的中线：页面正常时靠 margin:auto 居中，两者重合；
     但放大到页面比容器宽时 auto 外边距退化成 0，页面从容器左边开始向右溢出，
     容器中线就会明显偏左（实测 150% 下差 80px+），胶囊会骑到页面外侧去。
     按卡片中线算，横向滚动时也会跟着页面走。
     ⚠️ 量出来的是 **rect 口径**的数字，各家浏览器不一样：Chrome 的 getBoundingClientRect()
     不含 <html> zoom（数字≈CSS 长度），Firefox / Safari 会把 zoom 乘进去。
     而 --page-cx 是写进 CSS 的**长度**（.pageind 的 left）→ 必须先 / 掉 unit().k 换成 CSS 长度，
     否则 Firefox 上会被 zoom 再乘一次：150% 时两枚胶囊整组比页面中线偏出一大截。 */
  let lastCenterX = null;                 // 上次写入的值：一样就不重复写（滚动时会被反复调用）
  function readCenterX() {
    const pagesEl = $("pages");
    if (!pagesEl) return null;
    // 还没渲染出卡片时退回容器（首屏、加载中）
    const r = (pagesEl.querySelector(".page") || pagesEl).getBoundingClientRect();
    if (!r.width) return null;
    const k = env.unit ? (env.unit().k || 1) : 1;    // rect 单位 → CSS 长度（见 r2-view.js::unit）
    return (r.left + r.width / 2) / k;
  }
  function syncReadCenter() {
    const cx = readCenterX();
    if (cx == null) return null;
    const v = Math.round(cx * 100) / 100;
    if (v !== lastCenterX) {
      lastCenterX = v;
      document.documentElement.style.setProperty("--page-cx", v + "px");
    }
    syncNoticeCenter();                              // 顶部提示条也跟着页面中线走
    return cx;
  }

  /* ---------- 顶部提示条（.notice）对齐页面卡片中线 ----------
     提示条是**流内**块级元素，`margin: 12px auto` 让它按 body 全宽居中；而页面卡片
     居中在 `.reader-main` 的**内容盒**里。目录（左 300px）/ 笔记栏（右 384px）一开，
     内容盒整体平移，页面跟着走、提示条却还停在窗口中线 —— 实测能差 150px+（截图里
     就是这种错位）；放大到页面比内容盒宽、或横向滚动时同理。
     做法与 --page-cx 同源：量**两者 rect**（同一坐标系）求中线差，再把差值写成
     translateX。⚠️ rect 是视觉单位，转 CSS 长度要先 / unit().k（Firefox / Safari 的
     rect 会把 zoom 乘进去，见 r2-view.js::unit）。
     提示条的显隐/改字全走 common.js::showNotice，这里用 MutationObserver 兜住
     （只监听 hidden 与文本，写自己的 style.transform 不会触发它，不会自激）。 */
  function syncNoticeCenter() {
    const noticeEl = $("notice");
    if (!noticeEl || noticeEl.hidden) return;
    const pagesEl = $("pages");
    const target = pagesEl && (pagesEl.querySelector(".page") || pagesEl);
    if (!target) return;
    const k = env.unit ? (env.unit().k || 1) : 1;
    noticeEl.style.transform = "";                   // 先清掉上次的位移，量到的才是布局位置
    const nr = noticeEl.getBoundingClientRect();
    const pr = target.getBoundingClientRect();
    if (!nr.width || !pr.width) return;
    const dx = (pr.left + pr.width / 2 - nr.left - nr.width / 2) / k;
    if (Math.abs(dx) < 0.5) return;                  // 本来就对中：别留一个 0px 的 transform
    noticeEl.style.transform = "translateX(" + dx.toFixed(2) + "px)";
  }

  syncReadCenter();
  if ($("pages")) {
    // 预留宽度（目录 / 批注栏）变化会改变 #pages 的宽度；窗口缩放同理
    if (window.ResizeObserver) new ResizeObserver(syncReadCenter).observe($("pages"));
    window.addEventListener("resize", syncReadCenter);
    // 提示条什么时候出现是「运行时」的（fetch 失败、AI 整理失败…）：盯住它的显隐与文案，
    // 一出现就按当时的页面中线摆好，不用改 showNotice 的每个调用点
    const noticeEl = $("notice");
    if (noticeEl && window.MutationObserver) {
      new MutationObserver(syncNoticeCenter).observe(noticeEl, {
        attributes: true, attributeFilter: ["hidden"],
        childList: true, characterData: true, subtree: true,
      });
    }
    // 页面比可视区宽时会出现横向滚动，中线要跟着内容走（竖向滚动不受影响，别每次滚动都量）
    let lastScrollX = window.scrollX;
    window.addEventListener("scroll", () => {
      if (window.scrollX === lastScrollX) return;
      lastScrollX = window.scrollX;
      syncReadCenter();
    }, { passive: true });
  }
  // 右侧模式：把笔记容器绝对定位到页面右侧；否则清掉定位、回到句子下方内嵌
  function applyNoteSide(it) {
    const box = it.nbox;
    if (!box) return;
    const side = env.noteSide && !box.hidden;
    box.style.position = side ? "absolute" : "";
    box.style.minWidth = side ? "0" : "";
    box.style.width = side ? env.noteW + "px" : "";
    // nbox 绝对定位的包含块是 `.exp`（README：exp 是 position:absolute），
    // 它的页面 x = 块 x + exp.left，所以这里要再减掉 exp.left 才是真正的侧栏位置。
    const expLeft = it.exp ? (parseFloat(it.exp.style.left) || 0) : 0;
    box.style.left = side
      ? (env.noteLeft - it.x - (it.ulXShift || 0) - expLeft) + "px" : "";
    if (!side) box.style.top = "";
  }
  // 右侧笔记卡：先按“各宿主锚点”定高，再自上而下依次避让；返回最底部(页面坐标)
  function layoutSideNotes(items) {
    const boxes = items.filter(it => it.nbox && !it.nbox.hidden);
    for (const it of boxes) {
      const first = env.notesOfBlock(it)[0];
      let noteDy = 0;                                // 锚点相对块顶的偏移
      if (first && it.linesData && it.linesData.length) {
        const p = env.keyParts(first.block_id);
        let idx = 0;
        if (p.si >= 0 && it.sents && it.sents[p.si]) {
          idx = env.sentRange(it, p.si).a;
        } else if (String(first.block_id).startsWith("@fb:")) {
          const fb = (it.formulaBoxes || []).find(b => b._noteKey === first.block_id);
          const ref = fb && fb._selectRef;
          if (ref && ref.item === it && ref.si >= 0 && it.sents && it.sents[ref.si])
            idx = env.sentRange(it, ref.si).a;
        } else {
          const m = /^m(\d+)$/.exec(p.sub || "");
          if (m && it.inlineMath) {
            const f = it.inlineMath[parseInt(m[1], 10)];
            if (f) idx = f.a;
          }
        }
        const ld = it.linesData[env.lineOfChar(it, idx)] || it.linesData[0];
        noteDy = ld ? ld.dy : 0;
      }
      it.noteDy = noteDy;
      it.noteY = it.y + noteDy + (it.syShift || 0) + (it.ulShift || 0) + (it.shift || 0);  // 目标页面 y（含内容避让 + 译文顶开）
    }
    boxes.sort((a, b) => a.noteY - b.noteY);
    let cursor = -Infinity;
    for (const it of boxes) {
      const h = it.nbox.offsetHeight;
      const y = Math.max(it.noteY, cursor + env.NOTE_GAP);
      // ⚠️ nbox 挂在 `.exp` 里，而 `.exp` 是 `.blk` 的子元素 —— 块被内容避让
      //    （syShift/ulShift，走 style.top）和卡片顶开（shift，走 transform）挪动时，
      //    笔记卡**已经**跟着一起挪了。这里只补「目标页面 y」与「块当前页面 y」的差值；
      //    若再减去 `it.y + contentH`，位移量就被加了两遍：实测一张译文卡把正文顶开
      //    111px 时，笔记卡多下移了整整 111px，与它对应的句子彻底错位。
      const blkPageY = it.y + (it.syShift || 0) + (it.ulShift || 0) + (it.shift || 0);
      it.nbox.style.top = (y - blkPageY - it.contentH) + "px";   // 相对 .exp(块顶+contentH)
      cursor = y + h;
    }
    return boxes.length ? cursor : 0;
  }
  function relayoutPage(pi) {
    const pg = env.pages[pi];
    if (!pg) return;
    const items = pg.items;

    /* 卡片宽度默认 = **所在栏的宽度**（不是块的宽度）。
       块常常只是同一行被公式切开的一小段，按块宽出卡就会一行宽一行窄。
       但「窄且多行」的块是**独立的一格**（作者署名/机构、并列的小块）：它旁边的
       空白是这块自己的排版留白，不是本栏的正文。按栏宽铺卡会横跨到邻格甚至别栏上
       —— Attention 首页的作者卡片就是 446px 横贯三列署名。这类块改成跟块等宽。
       （单行的窄块不享受这条：那更可能是被公式切开的半行，仍按栏宽出卡。）
       先定宽再量高：宽度会改变换行行数，量高必须用最终宽度。 */
    const cols = pageColumns(items);
    for (const it of items) {
      if (it.kind === "img" && it.exp) {
        // 图片的笔记卡片：优先跟所在栏等宽（与正文卡对齐）；比栏还宽就用自己的范围
        const col = it.col = columnOf(it, cols);
        if (col && it.w <= col.w + 4) {
          it.cardX = col.x;
          it.cardW = col.w;
          it.exp.style.left = (col.x - it.x - (it.ulXShift || 0)).toFixed(1) + "px";
          it.exp.style.width = col.w.toFixed(1) + "px";
        } else {
          it.cardX = it.x + (it.ulXShift || 0);
          it.cardW = it.w;
          it.exp.style.left = "0px";
          it.exp.style.width = Math.max(1, it.w).toFixed(1) + "px";
        }
        continue;
      }
      if (it.kind !== "blk") continue;
      const col = it.col = columnOf(it, cols);
      const ownW = !!(col && it.w > 0 && it.w < col.w - 8 && visualLineCount(it) > 1);
      if (ownW) {
        it.cardX = it.x + (it.ulXShift || 0);
        it.cardW = it.w;
        it.exp.style.left = "0px";
        it.exp.style.width = it.w.toFixed(1) + "px";
      } else if (col) {
        it.cardX = col.x;
        it.cardW = col.w;
        it.exp.style.left = (col.x - it.x - (it.ulXShift || 0)).toFixed(1) + "px";
        it.exp.style.width = col.w.toFixed(1) + "px";
      } else {
        it.cardX = it.cardW = 0;
        it.exp.style.left = "";
        it.exp.style.width = "";
      }
    }

    /* nbox 的 offset parent 是 `.exp`（position:absolute），而 `applyNoteSide` 里的
       `noteLeft - it.x` 是按**块**坐标系算的 —— 必须把 `.exp` 自身的 left 偏移减掉，
       否则居中/按栏对齐的图片、公式块（exp.left 为负）会把侧栏卡片带进页面里。
       所以这一步必须放在上面定完 `.exp.left` 之后。 */
    for (const it of items) if (it.nbox) applyNoteSide(it);

    for (const it of items) {
      it.expH = 0; it.expW = 0;
      if (!it.exp || !it.exp.classList.contains("open")) continue;
      const inlineNotes = !env.noteSide && !!(it.nbox && !it.nbox.hidden);   // 右侧模式下笔记不占版面
      const tHidden = !it.tsec || it.tsec.hidden;
      const sHidden = !it.stbox || it.stbox.hidden;
      if (tHidden && sHidden && !inlineNotes) continue;
      it.expH = it.exp.offsetHeight;
      it.expW = Math.max(it.cardW || it.w, inlineNotes ? it.nbox.offsetWidth : 0);
    }
    // ⓪ Surya 内容和图片的避让（settleSuryaVertical 精确计算）：直接改 style.top，
    //    与卡片顶开（transform）互不干扰，幂等（同一布局内 syShift 不变）。
    //    ⚠️ 不走 ①/② 的位移链：那条链是给卡片设计的近似“同化”传播，会把
    //    精确的避让量再放大，反而让下方块被多推、造成新的重叠（第 2 页实测）。
    for (const it of items) {
      if (!it.surya || it.syShift === undefined) continue;
      it.el.style.top = (it.y + it.syShift).toFixed(1) + "px";
    }
    // ⓪-b Unlimited-OCR 内容和图片的二维避让（settleUnlimitedLayout 精确计算）：
    //    避让量存在 ulShift / ulXShift，与 Surya 的 syShift 各自独立。
    for (const it of items) {
      if (!it.unlimited || it.ulShift === undefined) continue;
      it.el.style.top = (it.y + it.ulShift).toFixed(1) + "px";
      it.el.style.left = (it.x + (it.ulXShift || 0)).toFixed(1) + "px";
    }
    /* ① 卡片矩形避让：一张展开的卡片占据**一块矩形**——
       纵向从宿主内容底往下 expH，横向是卡片宽度（expW）。

       规则（迭代到收敛，位移只取 max、不叠加）：
         · 纵向跟矩形相交、且横向重叠的块，顶边必须落到矩形底之下：
           `shift = 卡片底 − 块顶`。
         · 整块在矩形顶上方的（**同一视觉行被公式切成几块的左右邻块**）不动。
         · 同栏（横向重叠）的块位移必须单调不减 —— 否则被卡片推开的块会排到
           后面那些没被推的块上面去。

       ⚠️ 老写法是「命中一张卡就 `+= 卡片高`」，两个坑（线上实测 p7s3/p7s5 两张卡）：
         1) 判定用 `卡片顶 <= 我的底 + 0.5`，同行的邻块（底边与卡片顶只差 0.01px）
            也被推走；② 再把这个假位移传染给**卡片宿主自己**，卡片跟着一起下移，
            于是相对位置没变，卡片原地压住下面的正文；
         2) `+= 卡片高` 只在「块紧贴宿主内容底」时才够，块顶到卡片顶之间原有行距
            没算进去 → 卡片下方总要少推一截（实测压 15px）。 */
    const CARD_GAP = 6;                          // 卡片底与下方正文之间留的间隙
    const layoutX = it => it.x + (it.ulXShift || 0);
    const layoutY = it => it.y + (it.syShift || 0) + (it.ulShift || 0);
    // 卡片的横向范围：卡片已按栏（或按块自身）对齐（`exp.style.left`），所以不能再用
    // 宿主的 `x/w` 判重叠，要拿上面量出来的**卡片矩形**（cardX/cardW）去跟内容比。
    const cardHits = (o, it) => {
      const cx = o.cardW ? o.cardX : layoutX(o);
      const cw = o.expW || o.w;
      return Math.max(0, Math.min(cx + cw, layoutX(it) + it.w) -
                        Math.max(cx, layoutX(it))) > 1;
    };
    /* 阅读顺序：原始 y 更小 ⇒ 这块正文在卡片宿主**上方**。
       卡片只负责把它**下面**的内容顶开；一块上方的正文若被挤进了卡片矩形，
       说明它是被上面更早的卡片顶下来的 —— 这时要让卡片（连同宿主）挪到它下面，
       而不是把这块更早的正文继续往下拖。

       ⚠️ 少了这条判定会形成“级联下推”：A 卡把 T3 顶下去 → T3 落进 T4 卡的矩形
       → T3 又被 T4 卡顶下去 → 再落进 T5 卡…… 每次叠加一整张卡高 + 间隙，
       实测第 5 页 T3 被推到 594px、其后逐块 831/913px，卡下方空出半页
       （复算脚本可复现）。 */
    const isAbove = (it, o) => layoutY(it) < layoutY(o) - 0.5;
    for (const it of items) it.shift = 0;
    for (let pass = 0; pass <= items.length; pass++) {
      let grew = false;
      // (b) 同栏单调：后一块不能被甩到前一块上面（阅读顺序会乱、卡片区看着像“错行”）
      //     放在 (a) 前面：先把「宿主上面那块被顶开后，宿主自己也得跟着走」跑完，
      //     否则 (a) 会拿宿主还没跟上的旧位置去算卡片顶，一次就多推一截。
      for (let i = 1; i < items.length; i++) {
        const prev = items[i - 1], it = items[i];
        if (prev.kind !== "blk" || it.kind !== "blk") continue;
        if (Math.max(0, Math.min(layoutX(prev) + prev.w, layoutX(it) + it.w) -
                           Math.max(layoutX(prev), layoutX(it))) <= 1) continue;
        if ((it.shift || 0) < (prev.shift || 0) - 0.5) {
          it.shift = prev.shift || 0; grew = true;
        }
      }
      // (a) 卡片矩形：只把实际与卡片矩形相交、且横向重叠的内容移到卡片下方
      //     （`it` 不限于文字块：插图/表格压在卡片下面同样要顶开）。
      //     用实际相交判定而非块顶相对宿主块顶的位置，避免已避让下移的块仍压住卡片。
      //     cardTop 每轮重算：本规则里会改宿主的 shift（让位分支），矩形跟着动。
      for (const o of items) {
        if (!o.expH) continue;
        for (const it of items) {
          if (it === o) continue;
          if (!cardHits(o, it)) continue;
          const cardTop = layoutY(o) + o.contentH + (o.shift || 0);
          const cardBottom = cardTop + o.expH + CARD_GAP;
          const ih = it.kind === "blk" ? it.contentH : it.h;    // 内容高（插图直接用外框）
          const top = layoutY(it) + (it.shift || 0);
          // 上方的正文被顶进了卡片矩形：卡片让到它下面（见 isAbove 说明）
          if (isAbove(it, o)) {
            const need = top + ih + CARD_GAP - (layoutY(o) + o.contentH);
            if (need > (o.shift || 0) + 0.5) { o.shift = need; grew = true; }
            continue;
          }
          if (top >= cardBottom - 0.5) continue;                 // 已经在卡片下方
          if (top + ih <= cardTop + 0.5) continue;               // 整块在卡片上方
          const need = cardBottom - layoutY(it);
          if (need > (it.shift || 0) + 0.5) { it.shift = need; grew = true; }
        }
      }
      // (c) 卡与卡也不能叠（卡片现在都是整栏宽，宿主在同一视觉行的两张卡必定相交）：
      //     两张卡矩形纵向相交时，把**阅读顺序靠后**的那张整体往下推。
      for (let oi = 0; oi < items.length; oi++) {
        const o = items[oi];
        if (!o.expH) continue;
        const oTop = layoutY(o) + o.contentH + (o.shift || 0);
        const oBottom = oTop + o.expH + CARD_GAP;
        for (let ii = oi + 1; ii < items.length; ii++) {
          const it = items[ii];
          if (!it.expH) continue;
          if (!cardHits(o, it)) continue;
          const itTop = layoutY(it) + it.contentH + (it.shift || 0);
          if (itTop + it.expH <= oTop + 0.5 || itTop >= oBottom - 0.5) continue;
          const need = oBottom - (layoutY(it) + it.contentH);
          if (need > (it.shift || 0) + 0.5) { it.shift = need; grew = true; }
        }
      }
      // ② 传递位移：被顶开的宽元素会把压在它正下方的内容也带下去。
      //    在卡片避让循环内传播，确保传播后移动的卡片宿主会再次参与碰撞计算。
      let propagationGrew = true;
      while (propagationGrew) {
        propagationGrew = false;
        for (const it of items) {
          const bottom = layoutY(it) + (it.kind === "blk" ? it.contentH : it.h);
          for (const m of items) {
            if (m === it || m.shift <= it.shift) continue;
            if (layoutY(it) <= layoutY(m) + 1) continue;
            const mb = layoutY(m) + (m.kind === "blk" ? m.contentH : m.h);
            const overlapX = Math.max(0, Math.min(layoutX(m) + m.w, layoutX(it) + it.w) -
                                        Math.max(layoutX(m), layoutX(it)));
            if (mb <= bottom + 0.5 && overlapX > 1) {
              it.shift = m.shift;
              propagationGrew = true;
              grew = true;
            }
          }
        }
      }
      if (!grew) break;
    }
    for (const it of items) {
      it.el.style.transform = it.shift ? "translateY(" + it.shift + "px)" : "";
    }

    /* 页面级公式框覆盖层（`.fbox`）跟随所属文字块的“卡片顶开”位移。
       公式框是页面级绝对定位，不属于块的 DOM 子树，必须单独平移；
       否则展开译文卡后正文下移、公式还停在原位。 */
    for (const it of items) {
      if (!it.local || !(it.formulaBoxes || []).length) continue;
      const dy = it.shift || 0;
      for (const fb of it.formulaBoxes)
        fb.style.transform = dy ? "translateY(" + dy + "px)" : "";
    }

    const noteBottom = env.noteSide ? layoutSideNotes(items) : 0;

    let maxB = pg.h;
    for (const it of items) {
      const base = layoutY(it) + (it.kind === "blk" ? it.contentH : it.h);
      const sy = it.syShift || 0;         // Surya 内容避让量（走 style.top，不在 shift 里）
      const ul = it.ulShift || 0;         // Unlimited-OCR 内容避让量（同口径，独立字段）
      let b = base + (it.shift || 0);
      if (it.expH) b = Math.max(b, base + (it.shift || 0) + it.expH);
      if (b > maxB) maxB = b;
    }
    if (noteBottom > maxB) maxB = noteBottom;   // 右侧笔记卡也不能压到下一页
    pg.el.style.height = Math.max(pg.h, maxB + 22) + "px";
  }

  /* ============ 对外接口 ============ */
  return { computePageTarget, applyNoteChrome, relayoutAll, relayoutPage, layoutAi, xOverlap, pageColumns,
           syncReadCenter, readCenterX, basePageW, switchSideFor };
};
