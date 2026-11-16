/* dirsync 前端：右键「与他人比较」＋ 目录对比视图 ＋ 编辑区并排 diff。
 *
 * 这条链路**只读不写**：真正的落盘（apply / 备份）只留给模型工具 `dir_sync`。
 * 界面上没有"一键合并"按钮是有意的 —— 两个任意目录之间没有共同 base，
 * 按按钮"合并"等于闭着眼睛整文件覆盖，出了事只能从备份里捞。
 *
 * 三块内容：
 *   1. 四个右键槽位（本地文件/目录、远程文件/目录）各注册一条「与他人比较 ▸」
 *   2. 活动栏 ⇄ 视图：差异清单（点一行打开编辑区对比）
 *   3. 编辑区面板：复用内核 `openEditorDiff()`，自己画左右两栏
 *
 * 面板样式用的是 style.css 里那套 `.diff-*`（SVN 也在用）。**只借 CSS 类名，
 * 不调 svn_tools 的函数** —— svn_tools 可能被禁用，插件之间也不该互相依赖。
 */
(function () {
  "use strict";

  var PLUGIN = "dirsync";
  var LS_PICK = "dirsync.pick";
  var LS_LAST = "dirsync.lastTarget";

  //: 清单里的状态简写，和 `__init__.py` 的 `_STATE_MARK` 保持一致
  var MARK = { only_left: "L", only_right: "R", modified: "M", same: "=" };
  var STATE_TEXT = {
    only_left: "只在左（右无此文件）",
    only_right: "只在右（左无此文件）",
    modified: "两侧内容不同",
    same: "两侧一致",
  };
  //: 「过滤」按钮的循环顺序
  var ONLY_SEQ = ["changed", "only_left", "only_right", "modified", "all"];
  var ONLY_TEXT = {
    changed: "只看差异", only_left: "只看只在左", only_right: "只看只在右",
    modified: "只看内容不同", all: "全部",
  };

  // 当前这份对比（视图和编辑区面板共用一份，交换左右时一起翻）
  var ST = {
    planId: "", left: null, right: null, counts: null,
    rows: [], only: "changed", total: 0,
  };

  // 标记的比较源：先「标记为比较源」，再到另一个文件/目录上「与它比较」
  var PICK = null;
  try {
    var raw = localStorage.getItem(LS_PICK);
    if (raw) PICK = JSON.parse(raw);
  } catch (e) { PICK = null; }

  function byId(id) { return document.getElementById(id); }

  function shortName(p) {
    var s = String(p || "").replace(/[\\/]+$/, "");
    var i = Math.max(s.lastIndexOf("/"), s.lastIndexOf("\\"));
    return i >= 0 ? s.slice(i + 1) : s;
  }

  function fmtSize(n) {
    if (n === null || n === undefined) return "?";
    var v = Number(n);
    if (!isFinite(v)) return "?";
    if (v < 1024) return v + "B";
    if (v < 1024 * 1024) return (v / 1024).toFixed(1) + "K";
    return (v / (1024 * 1024)).toFixed(1) + "M";
  }

  /** 拼文件完整路径。本地/远程都用 `/`：后端 norm_root 两个方向都认。 */
  function joinRoot(root, rel) {
    var r = String(root || "").replace(/[\\/]+$/, "");
    var s = String(rel || "").replace(/^[\\/]+/, "");
    if (!r) return s;
    if (!s) return r;
    return r + "/" + s;
  }

  function toastMsg(text, bad) {
    if (typeof toast === "function") toast(text, !!bad);
  }

  //: 目录扫描可能几十秒（远程 `find` 整棵树），`api()` 默认 15s 会直接掐断 ——
  //: 表现是"扫描失败：请求超时"，但后端其实还在跑。
  var OPT_SCAN = { timeout: 300000 };
  //: 单文件对比：远程要走 SFTP 读两边，给宽一点
  var OPT_FILE = { timeout: 60000 };

  /** 调插件接口。`api` 在超时 / 网络错误时会抛，这里统一收成 null。 */
  async function dsApi(action, body, opts) {
    var payload = Object.assign(
      { ws: (typeof S !== "undefined" && S.workspace) || "" }, body || {});
    try {
      var r = await api("/api/plugin/" + PLUGIN + "/" + action, payload, opts);
      return (r && r.result) || null;
    } catch (e) {
      toastMsg(String((e && e.message) || e), true);
      return null;
    }
  }

  // -------------------------------------------------------------------------
  // 右键菜单：「与他人比较 ▸」
  // -------------------------------------------------------------------------
  /** 打开二级菜单。label 末尾的 `▸` 让内核把主菜单留着（见 40-tree.js 的
   *  ctxRunItem），所以这里能把浮层贴到主菜单右边。 */
  function dsMenu(target) {
    var box = document.createElement("div");
    box.className = "ctx";
    box.style.position = "fixed";

    var title = document.createElement("div");
    title.className = "title";
    title.textContent = target.isDir ? "与他人比较（目录）" : "与他人比较（文件）";
    box.appendChild(title);

    function closeSub() {
      box.remove();
      if (typeof ctxSubClosed === "function") ctxSubClosed(box);
    }

    function item(label, fn) {
      var b = document.createElement("button");
      b.textContent = label;
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();
        closeSub();
        if (typeof hideCtx === "function") hideCtx();   // 主菜单也收掉
        fn();
      });
      box.appendChild(b);
      return b;
    }

    item("输入另一个路径…", function () { dsAskTarget(target); });
    item("标记为比较源", function () {
      PICK = { path: target.path, isDir: !!target.isDir, name: target.name };
      try { localStorage.setItem(LS_PICK, JSON.stringify(PICK)); } catch (e) { /* 隐私模式 */ }
      toastMsg("已标记：" + PICK.name + "　（去另一个文件/目录上「与它比较」）");
    });
    if (PICK && PICK.path && PICK.path !== target.path) {
      item("与「" + (PICK.name || shortName(PICK.path)) + "」比较", function () {
        dsCompare(PICK, target);
      });
      item("取消比较源标记", function () {
        PICK = null;
        try { localStorage.removeItem(LS_PICK); } catch (e) { /* 同上 */ }
        toastMsg("已取消标记");
      });
    }

    document.body.appendChild(box);

    // 贴主菜单右侧，位置算法交给内核（会限宽，不再翻到左边压住一级菜单）
    if (typeof ctxSubPlace === "function") {
      ctxSubPlace(box);
    } else {
      var rect = box.getBoundingClientRect();
      box.style.left = Math.max(
        8, Math.min(120, window.innerWidth - rect.width - 8)) + "px";
      box.style.top = "8px";
    }

    if (typeof ctxSubOpen === "function") ctxSubOpen(box, closeSub);
  }

  /** 手输目标路径。提示词跟当前项同类型（文件/目录），省得选错。 */
  function dsAskTarget(target) {
    var last = "";
    try { last = localStorage.getItem(LS_LAST) || ""; } catch (e) { last = ""; }
    var def = last || ((typeof S !== "undefined" && S.workspace) || "");
    var what = target.isDir ? "目录" : "文件";
    var p = prompt("输入要对比的" + what + "路径"
      + "\n（本地绝对路径，或 ssh://user@host:端口/服务器上的绝对路径）", def);
    if (p === null) return;
    var path = String(p).trim();
    if (!path) return;
    if (path === target.path) { toastMsg("两边是同一个路径", true); return; }
    try { localStorage.setItem(LS_LAST, path); } catch (e) { /* 同上 */ }
    // isDir 未知：让 dsCompare 先按文件试，报"这是一个目录"再改走目录扫描
    dsCompare({ path: path, isDir: null, name: shortName(path) }, target);
  }

  // -------------------------------------------------------------------------
  // 比较
  // -------------------------------------------------------------------------
  async function dsCompare(a, b) {
    if (!a || !b || !a.path || !b.path) return;
    if (a.path === b.path) { toastMsg("两边是同一个路径", true); return; }
    // ⇄ 图标是「按需显示」的（VIEWS 里 ondemand: True），默认不在活动栏上。
    // 真正要比的那一刻才让它冒出来 —— 放在 dsCompare 而不是 dsMenu：
    // 弹右键菜单时还只是"想比"，那会儿就冒图标属于噪音。
    if (typeof viewReveal === "function") viewReveal("dirsync");
    if (a.isDir === true || b.isDir === true) return dsCompareDirs(a, b);
    if (a.isDir === false && b.isDir === false) return dsCompareFiles(a, b);
    // 有一侧类型未知（手输的路径）：文件对比很便宜，先试它
    var res = await dsApi("file_diff", { left: a.path, right: b.path }, OPT_FILE);
    if (res && res.ok && !res.dir_hint) {
      return dsShowPanel(a.name + " ↔ " + b.name, res,
        { left: a.path, right: b.path });
    }
    return dsCompareDirs(a, b);
  }

  async function dsCompareFiles(a, b) {
    var res = await dsApi("file_diff", { left: a.path, right: b.path }, OPT_FILE);
    if (!res || !res.ok) {
      toastMsg((res && res.summary) || "对比失败", true);
      return;
    }
    dsShowPanel(a.name + " ↔ " + b.name, res, { left: a.path, right: b.path });
  }

  async function dsCompareDirs(a, b) {
    toastMsg("正在扫描两个目录…（大工程要十几秒）");
    var res = await dsApi("scan", { left: a.path, right: b.path }, OPT_SCAN);
    if (!res || !res.ok) {
      toastMsg((res && res.summary) || "扫描失败", true);
      return;
    }
    ST.planId = res.plan_id || "";
    ST.left = res.left || null;
    ST.right = res.right || null;
    ST.counts = res.counts || {};
    ST.rows = [];
    ST.total = 0;
    ST.only = "changed";
    dsPaintOnly();
    if (typeof switchView === "function") switchView("dirsync");
    await dsLoadList();
    toastMsg(res.summary || "扫描完成");
  }

  // -------------------------------------------------------------------------
  // 视图：差异清单
  // -------------------------------------------------------------------------
  function dsInitView() {
    var swap = byId("dsSwap");
    if (swap) swap.addEventListener("click", dsSwapSides);
    var rescan = byId("dsRescan");
    if (rescan) rescan.addEventListener("click", dsRescan);
    // ✕ 收起：图标和视图一起藏起来。隐藏逻辑、要不要退回文件树都由内核的
    // viewConceal 负责（它还要判断"当前是不是正停在这个视图上"），这里只转发。
    var hide = byId("dsHide");
    if (hide) hide.addEventListener("click", function () {
      if (typeof viewConceal === "function") viewConceal("dirsync");
    });
    var only = byId("dsOnly");
    if (only) only.addEventListener("click", function () {
      var i = ONLY_SEQ.indexOf(ST.only);
      ST.only = ONLY_SEQ[(i + 1) % ONLY_SEQ.length];
      dsPaintOnly();
      if (ST.planId) dsLoadList();
    });
    dsPaintOnly();
    dsRenderList();
  }

  function dsOnShow() {
    if (ST.planId) dsLoadList();
    else dsRenderList();
  }

  function dsPaintOnly() {
    var b = byId("dsOnly");
    if (b) {
      b.textContent = ONLY_TEXT[ST.only] || "差异";
      b.title = "点击切换：只看差异 → 只在左 → 只在右 → 内容不同 → 全部";
    }
  }

  /** 交换左右**只影响显示与统计**，不重扫：清单里的 rel 两边一样，
   *  state 翻一下就行，点开条目时拼路径用的是 ST.left/ST.right。 */
  function dsSwapSides() {
    if (!ST.planId) return;
    var t = ST.left; ST.left = ST.right; ST.right = t;
    var c = ST.counts || {};
    ST.counts = { only_left: c.only_right || 0, only_right: c.only_left || 0,
                  modified: c.modified || 0, same: c.same || 0 };
    for (var i = 0; i < ST.rows.length; i++) {
      var s = ST.rows[i].state;
      if (s === "only_left") ST.rows[i].state = "only_right";
      else if (s === "only_right") ST.rows[i].state = "only_left";
    }
    dsPaintSummary();
    dsRenderList();
  }

  async function dsRescan() {
    if (!ST.left || !ST.right) { toastMsg("还没有对比结果，先从右键菜单发起一次", true); return; }
    await dsCompareDirs(
      { path: ST.left.root, isDir: true, name: shortName(ST.left.root) },
      { path: ST.right.root, isDir: true, name: shortName(ST.right.root) });
  }

  async function dsLoadList() {
    var box = byId("dsList");
    if (!ST.planId) { dsRenderList(); return; }
    if (box) {
      box.textContent = "";
      var wait = document.createElement("div");
      wait.className = "view-empty";
      wait.textContent = "读取清单…";
      box.appendChild(wait);
    }
    var res = await dsApi("plan_list",
      { plan_id: ST.planId, only: ST.only, limit: 3000 }, { timeout: 60000 });
    if (!res || !res.ok) {
      ST.rows = [];
      ST.total = 0;
      dsPaintSummary();
      dsRenderList((res && res.summary) || "读取清单失败");
      return;
    }
    ST.rows = res.rows || [];
    ST.total = res.total || ST.rows.length;
    ST.left = res.left || ST.left;
    ST.right = res.right || ST.right;
    ST.counts = res.counts || ST.counts;
    dsPaintSummary();
    dsRenderList();
  }

  function dsPaintSummary() {
    var el = byId("dsSummary");
    if (!el) return;
    if (!ST.planId) { el.textContent = "未加载"; el.title = ""; return; }
    var c = ST.counts || {};
    el.textContent = "只在左 " + (c.only_left || 0) + " / 只在右 " + (c.only_right || 0)
      + " / 内容不同 " + (c.modified || 0) + " / 一致 " + (c.same || 0)
      + "　· 列 " + ST.rows.length + (ST.total > ST.rows.length ? " / " + ST.total : "");
    el.title = "左 " + ((ST.left && ST.left.root) || "?")
      + "\n右 " + ((ST.right && ST.right.root) || "?");
  }

  function dsRenderList(emptyText) {
    var box = byId("dsList");
    if (!box) return;
    box.textContent = "";
    var empty = document.createElement("div");
    empty.className = "view-empty";
    if (!ST.planId) {
      empty.innerHTML = "右键任意<b>文件</b>或<b>文件夹</b> → 「与他人比较 ▸」<br><br>"
        + "两种走法：① 直接输入另一个路径<br>"
        + "② 先「标记为比较源」，再到另一个上「与它比较」<br><br>"
        + "目录对比的结果显示在这里；点一行在编辑区并排看差异。";
      box.appendChild(empty);
      return;
    }
    if (!ST.rows.length) {
      empty.textContent = emptyText || ("这一类没有条目（当前过滤：" + (ONLY_TEXT[ST.only] || "差异") + "）");
      box.appendChild(empty);
      return;
    }
    var frag = document.createDocumentFragment();
    for (var i = 0; i < ST.rows.length; i++) {
      frag.appendChild(dsEntryRow(ST.rows[i]));
    }
    box.appendChild(frag);
  }

  function dsEntryRow(r) {
    var el = document.createElement("div");
    el.className = "vrow";
    el.style.cssText = "display:flex;gap:8px;align-items:center;cursor:pointer";

    var mark = document.createElement("span");
    mark.textContent = MARK[r.state] || "?";
    mark.title = STATE_TEXT[r.state] || r.state;
    var color = r.state === "modified" ? "#d29922"
      : (r.state === "only_left" ? "#3fb950" : (r.state === "only_right" ? "#f85149" : "#8b949e"));
    mark.style.cssText = "flex:0 0 16px;text-align:center;font-weight:600;color:" + color;

    var name = document.createElement("span");
    name.textContent = r.rel;
    name.title = r.rel + "\n" + (STATE_TEXT[r.state] || "");
    name.style.cssText = "flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap";

    var size = document.createElement("span");
    size.style.cssText = "flex:0 0 auto;font-size:11px;color:var(--muted)";
    if (r.state === "modified") size.textContent = fmtSize(r.ls) + " → " + fmtSize(r.rs);
    else if (r.state === "only_left") size.textContent = fmtSize(r.ls);
    else if (r.state === "only_right") size.textContent = fmtSize(r.rs);
    else size.textContent = "";

    el.appendChild(mark);
    el.appendChild(name);
    el.appendChild(size);
    el.addEventListener("click", function () { dsOpenEntry(r); });
    return el;
  }

  /** 清单里的一条 → 编辑区并排面板。缺的一侧传空串（面板会画成整列红/绿）。 */
  async function dsOpenEntry(r) {
    var lroot = (ST.left && ST.left.root) || "";
    var rroot = (ST.right && ST.right.root) || "";
    var lp = r.state === "only_right" ? "" : joinRoot(lroot, r.rel);
    var rp = r.state === "only_left" ? "" : joinRoot(rroot, r.rel);
    var res = await dsApi("file_diff", { left: lp, right: rp }, OPT_FILE);
    if (!res || !res.ok) {
      toastMsg((res && res.summary) || "读取失败", true);
      return;
    }
    dsShowPanel(r.rel, res, { left: lp, right: rp });
  }

  // -------------------------------------------------------------------------
  // 编辑区并排面板
  // -------------------------------------------------------------------------
  function dsShowPanel(title, res, where) {
    if (typeof openEditorDiff !== "function") {
      toastMsg("当前页面还是旧版本，刷新一下才能用编辑器内对比", true);
      return;
    }
    openEditorDiff("对比 " + title, function (box) {
      dsPaint(box, title, res, where);
    });
  }

  function mkEl(tag, cls, text) {
    var d = document.createElement(tag);
    if (cls) d.className = cls;
    if (text !== null && text !== undefined) d.textContent = text;
    return d;
  }

  function dsPane(cls) { return mkEl("div", cls); }

  /** 一个格子：行号 + 正文。空行也必须建，否则左右两栏从这一行起整体错位。 */
  function dsCell(text, no, kind, right) {
    var c = mkEl("div", "diff-cell" + (kind ? " diff-" + kind : "")
      + (right ? " diff-right" : ""));
    c.appendChild(mkEl("span", "ln", (no === null || no === undefined) ? "" : no));
    c.appendChild(mkEl("span", "tx", (text === null || text === undefined) ? "" : text));
    return c;
  }

  function dsRowWrap(cell) {
    var d = mkEl("div", "diff-row");
    d.appendChild(cell);
    return d;
  }

  function dsPaint(box, title, res, where) {
    // 每次重画都重建结构：这个容器是内核的 #edDiffView，svn 也可能刚用它画过，
    // 复用旧结构反而要处理"上一次残留的导航条/箭头"。
    box.textContent = "";
    box.classList.add("diff-host");

    var nav = mkEl("div", "diff-nav");
    nav.appendChild(mkEl("span", "", res.summary || ""));
    if (res.truncated) {
      var warn = mkEl("span", "", "（行数截断：只画了一部分）");
      warn.style.color = "var(--danger)";
      nav.appendChild(warn);
    }
    var full = mkEl("button", "", "展开全部上下文");
    full.title = "把折叠的未改动段落也铺开（大文件会慢）";
    full.addEventListener("click", async function () {
      full.disabled = true;
      var res2 = await dsApi("file_diff",
        { left: where.left, right: where.right, context: -1, max_rows: 50000 },
        OPT_FILE);
      full.disabled = false;
      if (res2 && res2.ok) dsPaint(box, title, res2, where);
      else toastMsg((res2 && res2.summary) || "展开失败", true);
    });
    if ((res.rows || []).some(function (r) { return r.k === "fold"; })) {
      nav.appendChild(full);
    }
    // 再给一个「收起 ⇄」：文件对比是开在编辑区、**不切视图**的，光靠对比视图
    // 面板里那个 ✕ 够不着 —— 用户比完一个文件想收掉图标，现在得先进 ⇄ 再点。
    // 按钮只在 dirsync 画的面板上有（svn 那边用同一个 openEditorDiff 但不走这里）。
    var hideBtn = mkEl("button", "", "收起 ⇄");
    hideBtn.title = "把对比视图和活动栏上的 ⇄ 图标一起收起来（下次右键「与他人比较」再出现）";
    hideBtn.addEventListener("click", function () {
      if (typeof viewConceal === "function") viewConceal("dirsync");
    });
    nav.appendChild(hideBtn);
    box.appendChild(nav);

    var scroll = mkEl("div", "diff-scroll");
    box.appendChild(scroll);

    var l = res.left || {}, r = res.right || {};
    var head = mkEl("div", "diff-head",
      "左 " + (l.path || "（无此文件）") + sideNote(l)
      + "　｜　右 " + (r.path || "（无此文件）") + sideNote(r)
      + "　（两栏各自横向滚，中间拖动条调宽度）");
    head.title = head.textContent;
    scroll.appendChild(head);

    var body = mkEl("div", "diff-body");
    scroll.appendChild(body);

    var lp = dsPane("diff-pane diff-pane-l");
    var lcol = mkEl("div", "diff-col");
    lp.appendChild(lcol);
    var bar = mkEl("div", "diff-bar");
    bar.title = "拖动调整左右宽度（双击恢复各占一半）";
    var rp = dsPane("diff-pane diff-pane-r");
    var rcol = mkEl("div", "diff-col");
    rp.appendChild(rcol);
    body.appendChild(lp);
    body.appendChild(bar);
    body.appendChild(rp);

    var rows = res.rows || [];
    var fragL = document.createDocumentFragment();
    var fragR = document.createDocumentFragment();
    for (var i = 0; i < rows.length; i++) {
      var row = rows[i];
      if (row.k === "fold") {
        var lab = "⋯ 未改动 " + row.n + " 行（点这里展开）";
        var fl = mkEl("div", "diff-fold", lab);
        var fr = mkEl("div", "diff-fold", lab);
        fr.style.visibility = "hidden";
        var open = async function (ev) {
          if (ev) { ev.preventDefault(); ev.stopPropagation(); }
          var res2 = await dsApi("file_diff",
            { left: where.left, right: where.right, context: -1, max_rows: 50000 });
          if (res2 && res2.ok) dsPaint(box, title, res2, where);
          else toastMsg((res2 && res2.summary) || "展开失败", true);
        };
        fl.addEventListener("click", open);
        fragL.appendChild(dsRowWrap(fl));
        fragR.appendChild(dsRowWrap(fr));
        continue;
      }
      var leftKind = row.k === "add" ? "empty" : (row.k === "del" ? "del" : "");
      var rightKind = row.k === "del" ? "empty" : (row.k === "add" ? "add" : "");
      fragL.appendChild(dsRowWrap(dsCell(row.l, row.ln, leftKind, false)));
      fragR.appendChild(dsRowWrap(dsCell(row.r, row.rn, rightKind, true)));
    }
    lcol.appendChild(fragL);
    rcol.appendChild(fragR);

    if (!rows.length) {
      lcol.appendChild(mkEl("div", "diff-tip",
        (res.note || "没有可显示的行（两侧一致，或文件太大/是二进制）")));
      rcol.appendChild(mkEl("div", "diff-tip", ""));
    }

    dsSyncScroll(lp, rp);
    dsDragBar(bar, body);
    lp.scrollTop = 0; rp.scrollTop = 0;
  }

  function sideNote(s) {
    if (!s) return "";
    if (!s.exists) return "（" + (s.error || "不存在") + "）";
    if (s.binary) return "（二进制 " + fmtSize(s.size) + "）";
    if (s.truncated) return "（超限 " + fmtSize(s.size) + "）";
    return "（" + s.line_count + " 行 / " + fmtSize(s.size) + "）";
  }

  /** 纵向必须同步，横向各滚各的 —— 一错行 diff 就看不出对应关系了。 */
  function dsSyncScroll(a, b) {
    var lock = false;
    function bind(src, dst) {
      src.addEventListener("scroll", function () {
        if (lock) return;
        lock = true;
        dst.scrollTop = src.scrollTop;
        lock = false;
      });
    }
    bind(a, b);
    bind(b, a);
  }

  function dsDragBar(bar, body) {
    bar.addEventListener("dblclick", function () {
      body.style.removeProperty("--diff-l");
    });
    bar.addEventListener("pointerdown", function (ev) {
      ev.preventDefault();
      var rect = body.getBoundingClientRect();
      var move = function (e) {
        if (!rect.width) return;
        var pct = ((e.clientX - rect.left) / rect.width) * 100;
        pct = Math.max(15, Math.min(85, pct));
        body.style.setProperty("--diff-l", pct.toFixed(2) + "%");
      };
      var up = function () {
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
        document.body.classList.remove("diff-resizing");
      };
      document.body.classList.add("diff-resizing");
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
    });
  }

  // -------------------------------------------------------------------------
  // 注册
  // -------------------------------------------------------------------------
  if (typeof menuRegister === "function") {
    // 四个槽位都注册：本地/远程、文件/目录。`remote.*` 是内核新加的槽位，
    // 老前端上没有对应 menuRender 调用，注册了也不会显示（无害）。
    ["tree.file", "tree.dir", "remote.file", "remote.dir"].forEach(function (slot) {
      menuRegister(slot, PLUGIN, {
        label: "与他人比较 ▸",
        order: 120,
        run: function (data) {
          data = data || {};
          if (!data.path) return;
          dsMenu({
            path: data.path,
            isDir: !!data.isDir,
            name: data.name || shortName(data.path),
          });
        },
      });
    });
  }

  if (typeof viewRegister === "function") {
    viewRegister({
      view: "dirsync",
      title: "目录对比",
      setters: dsInitView,
      onshow: dsOnShow,
    });
  }
})();
