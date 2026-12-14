// 26-pending.js 【AI改】
// ---------------------------------------------------------------------------
// 固定待办带：把所有会话里「正在等我」的东西并到一处
// ---------------------------------------------------------------------------
// 里面住三类东西：
//   · 选择题（ask_user）：模型阻塞在那一轮，等人在 600 秒内选一个
//   · 人工作业（handoff）：模型派出去、人不做它就走不下去的活
//   · 采集条：probe.js 自己搬进来（它只借这条带子的位置，逻辑还在它那儿）
//
// 为什么不再把卡片画进消息区：那几个挂载点天生跟着「某一轮」走 ——
// 主界面插进 tab.box、任务台插进所有会话共用的 #dtLog。于是有三个老毛病：
//   1. 换到别的会话，就不知道还有谁在等我（那一轮的 DOM 可能已经不在了）；
//   2. 刷新之后卡片要靠 /api/chat/live 补画，补画一失败就永远不显示；
//   3. 任务台几张卡挤在同一块日志区里，A 会话的做完按钮会落到 B 会话头上。
// 这条带子只读 GET /api/pending 一份快照（服务端是终态，不看流），
// 每 2 秒一比；内容没变就一个 DOM 都不动，所以固定显示、不会闪、不会串台。
//
// 交互约定：**点选项 = 先切到那一轮所在的会话，再提交**。
// 顺序不能反 —— 人得看见自己这一点落到哪个会话里，否则又是一次
// 「我点了，但不知道它去了哪」。

// 带子的样式。写在 JS 里而不是 style.css：整条带子（含 37-detached 里那个
// 容器）只有这一个部件用，跟着它一起加载 / 一起删，别在几万行的全局样式表
// 里再埋一段没人认领的规则。
const PD_CSS = `
/* 整条带子照旧卡（style.css 的 .ask-card）那套视觉：底 --hover、描边 --border、
   圆角 10px、按钮 16px 气泡。全用主题变量，亮暗两套自动跟 —— 早先这里写死的是
   深棕 hex，亮色主题下就是一块突兀的深棕色块。 */
/* 【AI改】带子从"文档流里的一块"改成**浮层**：它是常驻提示，占位会把会话栏和
   消息区整个往下顶（任务台那边顶掉待办清单 + 进度条 + 日志区）。改成 absolute
   之后一行都不占，直接盖在下面的东西上；top 由 pdDockTop() 按平台算。
   z-index 取 30：.task-box 是 40、#bdChat > .dt-down 是 6，别抢它们。 */
.pend-dock{position:absolute;left:0;right:0;top:0;z-index:30;max-height:38vh;
  overflow:auto;background:var(--hover);border:1px solid var(--border);
  border-radius:10px;box-shadow:0 6px 18px rgba(0,0,0,.28);
  margin:0;padding:8px 10px}
.pend-dock.hidden{display:none}
.pend-dock:empty{display:none}
/* 【AI改】浮层还有一档"折成一行"：只留标题，点标题才摊开成上面那个 38vh 浮层。
   默认折叠 —— 常驻的东西展开着就是在替人挡消息。折叠时连采集条一起藏，
   采集中的计时挪进标题文案（pdPaint 里补"· 采集中"）。 */
.pend-dock.min{max-height:none;overflow:visible;padding:4px 10px}
.pend-dock.min .pd-list,.pend-dock.min .pd-probe{display:none}
.pd-head{font-size:11.5px;font-weight:600;color:var(--muted);margin:0 0 2px;
  cursor:pointer;user-select:none}
.pd-head:hover{color:var(--accent)}
.pd-row{display:block;padding:5px 2px;border-top:1px solid var(--border);
  font-size:12px;color:var(--text)}
.pd-row:first-of-type{border-top:0}
.pd-row-head{display:flex;align-items:center;gap:6px;cursor:pointer;
  border-radius:6px}
.pd-row-head:hover{color:var(--accent)}
.pd-caret{flex:0 0 auto;width:10px;text-align:center;color:var(--muted)}
/* 【AI改】「✎ 写一句」放**这一行的标题行**上，不进展开体：它是这张卡的兜底入口，
   不是方案块之一。放展开体里时，plans 卡一横排它就成了"第 N+1 个格子"跟方案平分
   （隐式网格下 grid-column:1/-1 不生效，见 .pd-body.pd-plans 那段注释）。 */
/* 特异度要压过 .pd-row button（那条是 0,1,1，还带 12.5px 字和 5px 12px 内距），
   所以这里写成 .pd-row-head .pd-say / .pd-jump（0,2,0），否则缩小和圆角全被吃掉。
   两者外观同一套：「✎ 写一句」和它左边的两个固定快捷回答是一组。 */
.pd-row-head .pd-say,.pd-row-head .pd-jump{flex:0 0 auto;padding:1px 8px;border-radius:10px;
  border:1px solid var(--border);background:var(--panel);color:var(--muted);
  font-size:11px;cursor:pointer}
/* 靠右交给整组最左那颗（first-of-type 命中标题行第一个 button；badge/who/text 都是 span）：
   三颗各写 margin-left:auto 会平分剩余空白，中间空出一大片。 */
.pd-row-head button:first-of-type{margin-left:auto}
.pd-row-head .pd-say:hover,.pd-row-head .pd-jump:hover{color:var(--accent)}
.pd-detail{color:var(--text);white-space:pre-wrap}
.pd-body{display:flex;flex-direction:column;align-items:flex-start;gap:3px;
  margin:4px 0 2px 24px}
/* width:100% 治"输入框只占左半边、右边一大片空"：.pd-body 是 align-items:flex-start
   的 column flex，子项宽度是 shrink-to-fit；.ask-custom 那条 flex:1 1 100% 算的是百分
   之百的**这个窄容器**，不是整行。撑满后那条 100% 才有意义。 */
.pd-actions{display:flex;flex-wrap:wrap;gap:6px;margin-top:4px;width:100%}
.pd-opt{display:flex;align-items:center;gap:4px;cursor:pointer;
  color:var(--text);padding:1px 4px;border-radius:6px;max-width:100%}
/* hover 用 --panel 而不是 --hover：带子自己的底就是 --hover，同色等于看不见 */
.pd-opt:hover{background:var(--panel)}
.pd-opt.on{color:var(--accent)}
.pd-box{flex:0 0 auto;color:var(--muted)}
.pd-opt.on .pd-box{color:var(--accent)}
.pd-opt-text{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pd-empty{color:var(--muted)}
.pd-body button:disabled{opacity:.45;cursor:default;border-color:var(--border)}
.pd-badge{flex:0 0 auto;min-width:18px;text-align:center;border-radius:6px;
  background:var(--panel);color:var(--accent);font-size:11px;padding:1px 5px;
  border:1px solid var(--border)}
.pd-who{flex:0 0 auto;color:var(--muted);max-width:22%;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap}
.pd-text{flex:1 1 auto;color:var(--text);overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap}
/* 按钮照旧卡 .ask-card .ask-opt 那套气泡：12.5px 字、5px 12px 内距、16px 圆角、
   --border 描边、--panel 底，hover 只换描边色不换底（旧卡就是这样）。 */
.pd-row button{flex:0 0 auto;font:inherit;font-size:12.5px;line-height:1.4;
  padding:5px 12px;border-radius:16px;cursor:pointer;
  background:var(--panel);color:var(--text);border:1px solid var(--border)}
.pd-row button:hover{border-color:var(--accent)}
/* 「✎ 自定义…」入口与旧卡一致：虚线框 + 弱色，别让人以为它也是一条答案 */
.pd-row button.pd-custom{border-style:dashed;color:var(--muted)}
.pd-row .pd-go{color:var(--accent)}
.pd-row .pd-warn{color:var(--danger)}
.pd-plan{margin:3px 0;border:1px solid var(--border);border-radius:10px;
  padding:4px 8px;max-width:100%;align-self:stretch}
.pd-plan-head{cursor:pointer;color:var(--text);font-weight:600;
  white-space:normal;line-height:1.45}
.pd-plan-head:hover{text-decoration:underline}
/* 组内条目走**块级流**，不走 flex：flex 里 .pd-opt-text 的宽度受 flex-basis 和
   min-width:0 支配，实测某个内核上 white-space:normal 也不生效（文字仍单行被裁）。
   块级流下文字改 display:inline，换行由 inline 布局天然处理，不依赖 flex 计算。
   全局 .pd-opt 仍是 flex —— 普通选择题靠它单行省略，只有 .pd-plan 后代改块。 */
.pd-plan .pd-opt{display:block;padding-left:6px}
.pd-plan .pd-opt-text{display:inline;white-space:normal;word-break:break-word}
/* 块级流里 flex 的 gap 失效，方框和文字之间靠 margin 拉开 */
.pd-plan .pd-box{margin-right:4px}
/* 【AI改】多块方案**横向等分**：2/3/4 块各占 1/2、1/3、1/4，不折行。
   用 grid 不用 flex：flex 版（flex:1 1 0 + min-width:0）实测三块仍按内容宽挤在左边、
   右边留一大片 —— flex-basis 与容器宽度两条链任一没算对都是这个现象，静态分不清。
   grid 的 minmax(0,1fr) 直接把列宽定成"可用宽 / 块数"，与内容宽无关，一次兜住两种可能。
   不用 n2/n3/n4 三个类：grid-auto-flow:column 按子项数自动出列。
   只在 body 带 .pd-plans 时生效 —— 1 块仍然竖排撑满（一块横向没意义），
   普通选择题的 .pd-body 一个字节都不动。 */
.pd-body.pd-plans{display:grid;grid-auto-flow:column;
  grid-auto-columns:minmax(0,1fr);align-items:stretch;gap:6px}
/* 容器是块级 grid：宽度自动等于父容器的可用宽（.pd-row 是 block），不需要再写 width
   —— 那条反而会溢出 .pd-body 左侧 24px 的缩进。等高由容器 align-items:stretch 管，
   .pd-plan 自己那套 flex / align-self / min-width 全删（语义已由 grid 承担），
   只留 margin:0：grid 下 margin 会把 item 顶出等高线。
   列宽能被撑破的两个口子都已堵上：minmax(0,1fr) 的 min 是 0（普通 1fr 等于 minmax(auto,1fr)，
   会被内容撑开），.pd-plan 的 padding/border 由 style.css:19 的全局 border-box 吸收。 */
.pd-body.pd-plans .pd-plan{margin:0}
/* actions 是 body 的直属子节点：不显式跨满所有列的话，「✎ 写一句」会挤到方案块右边。 */
.pd-body.pd-plans .pd-actions{grid-column:1/-1}
.pd-probe:empty{display:none}
/* 【AI改】人工作业的「✎ 自定义…」复用 30-chat.js 的 openCustomBox：
   它靠给容器加 .custom 藏掉原有按钮，但 style.css 那条选择器是
   .ask-card .ask-opts.custom > .ask-opt，而带子的容器是 .pd-actions、
   按钮由 pdBtn 建（className 就是传进去的 cls，没有基础类，「完成」「取消」
   传的是空串）—— 所以这里只能用元素选择器 > button，写 .pd-btn 一条都不命中。
   .ask-custom* 同理：style.css 里全挂在 .ask-card 后代下，.pd-body 不在其内，
   不补这段输入框会是裸的。注意本段在模板字符串里，注释里不能再出现反引号。 */
.pd-actions.custom > button{display:none}
/* sticky 治"一输文字就滚走、看不到自己写的字"：openCustomBox 结尾调 inp.focus()，
   浏览器为了让聚焦元素可见，会去滚**最近的 overflow 祖先** —— 带子
   .pend-dock 正是 max-height:38vh + overflow:auto，而输入框在最底部，于是整段内容
   被滚到底、标题和选项全被顶出视野。吸附在滚动容器底部之后它本来就在视野里，
   浏览器没有可滚的理由。底色必须给（--hover 与带子同色），否则下面内容会透上来。 */
.pd-actions.custom{position:sticky;bottom:0;background:var(--hover);
  padding:4px 0 2px;z-index:1}
/* 输入框对齐旧卡 .ask-card .ask-custom-in：16px 圆角、--accent 描边、--bg 底 */
.pd-body .ask-custom{display:flex;gap:6px;flex:1 1 100%;margin-top:4px}
.pd-body .ask-custom-in{flex:1 1 auto;min-width:0;font:inherit;font-size:12.5px;
  padding:5px 10px;border-radius:16px;border:1px solid var(--accent);
  background:var(--bg);color:var(--text)}
.pd-body .ask-custom-in:focus{outline:none;border-color:var(--accent)}
`;

const PD = {
  on: false,        // 轮询开了没
  busy: false,      // 上一次请求还在路上：别叠加，慢的那一下会自动跳拍
  sig: "",          // 上次画出来的内容签名；一样就不重排 DOM（否则按钮会被点飞）
  data: null,       // 最近一次 /api/pending 的原始响应
  timer: 0,
  // 展开态 / 勾选态按 ask id 存：这两个是**人的操作**，不是服务端状态，
  // 每 2 秒的快照里没有它们，只能自己记着，否则下一拍就被画回折叠。
  open: {},
  pick: {},
  // 整条带子展开着还是折成一行（只留标题）。**全局单例、不随会话变** ——
  // 切会话不该把整块收起来，所以 pdForget 特意不清它。默认折叠。
  dockOpen: false,
};

const PD_MS = 2000;

function pdEscape(s) {
  return String(s == null ? "" : s);
}

function pdWsBase(ws) {
  const s = pdEscape(ws).replace(/[\\/]+$/, "");
  const i = Math.max(s.lastIndexOf("/"), s.lastIndexOf("\\"));
  return i >= 0 ? s.slice(i + 1) : s;
}

// 带子挂在谁身上：只剩任务台的 #dtPendDock（日志区上方）。
// 主界面原来那个 #pendDock 已随旧前台一起删掉（2026-12-10，会话区内嵌 #board 之后
// 主界面显示的也是任务台那套 DOM），所以这里只查一个 id。
// 以前是 ["pendDock", "dtPendDock"] 两个都画 —— 那是"同一份数据、两份视图"的年代。
function pdDocks() {
  const out = [];
  for (const id of ["dtPendDock"]) {
    const el = document.getElementById(id);
    if (el) out.push(el);
  }
  return out;
}

// 选择题是不是已被待办带接管（30-chat.js 的 renderAsk：pdKick 可用时卡片只进带子，
// tab.box 里一个节点都不建、恒返回 false）。
// 为什么要有这一句：凡是按 `.ask-card` 判「有没有卡」的地方（askHasLiveCard、补画
// 兜底），在带子模式下**永远**读到 false，于是每 20 秒补画一次、建一行空行、删一条
// 真实历史行。它们得先问这里，别再各自去猜。
// 口径只有两条：PD.on 由 pdBoot 置 true 后不回退；pdDocks 找的是**当前文档里**的
// 容器，只要那个带子在场就算接管了（2026-12-10 起只剩 #dtPendDock 一个）。
function pendBandOn() {
  if (typeof PD === "undefined" || !PD || !PD.on) return false;
  return pdDocks().length > 0;
}

// 问后端「要哪几个工作区」：任务台按它列表里出现过的 ws，主界面用当前工作区。
// 任务台自己就能跨工作区，所以两边的口径本来就不一样。
function pdWsList() {
  const list = [];
  const add = function (w) {
    w = pdEscape(w).trim();
    if (w && list.indexOf(w) < 0) list.push(w);
  };
  if (typeof DT !== "undefined" && DT && Array.isArray(DT.items)) {
    for (const it of DT.items) if (it) add(it.ws);
  }
  if (typeof S !== "undefined" && S) add(S.workspace);
  return list;
}

// 会话标题：优先后端给的 sessions[ws][sid]，退回去用 handoff 自带的 title
function pdSessTitle(d, ws, sid, fallback) {
  const all = (d && d.sessions) || {};
  const m = all[ws] || all[pdEscape(ws).toLowerCase()];
  if (m && m[sid]) return m[sid];
  return pdEscape(fallback) || pdEscape(sid);
}

function pdWho(d, r) {
  const wsName = pdWsBase(r.ws) || "（未知工作区）";
  const sid = pdEscape(r.sid);
  const title = r.k === "hand" ? pdEscape(r.title) : pdSessTitle(d, r.ws, sid);
  const name = (title || "").trim();
  return name ? wsName + " · " + name : wsName + " · " + sid;
}

// 【AI改】待办带埋点：这一拍真的画出了哪些 ask 行。
//
// 为什么要有：用户报过「插话早就执行完了，很久以后又冒出一张卡」。判这件事要把
// 服务端的发卡记录（agent.log 的 ask.emit / pending.dump）和这里对齐，同一个
// ask id 前 6 位：
//   ask.emit 有 + pd.ask 有 = 真发出去的卡，只是画得晚（轮询 / 补画时序）
//   ask.emit 无 + pd.ask 有 = 幽灵卡：服务端没发过，是别处画出来的
//   ask.emit 有 + pd.ask 无 = 发了，但待办带没画出来
// 2 秒轮询一次，所以只在「id + 文案」组合变了才记，别把 runtime.log 刷满。
let pdAskLogSig = "";

function pdLogAsks(list) {
  if (typeof rtLog !== "function") return;
  const sig = list.map(function (a) {
    return a.id + "\u0001" + a.q;
  }).join("\u0002");
  if (sig === pdAskLogSig) return;
  pdAskLogSig = sig;
  if (!list.length) { rtLog("pd.ask", "空", { n: 0 }); return; }
  for (let i = 0; i < list.length; i++) {
    const a = list[i];
    rtLog("pd.ask", "", {
      id: a.id.slice(0, 6), ws: a.ws, sid: a.sid,
      q: a.q.replace(/\s+/g, " ").slice(0, 24),
      kind: a.kind, opts: a.opts,
    });
  }
}

// 把快照摊平成一行行「待办」。行的顺序就是画出来的顺序：
// 选择题在前（它是阻塞的、有超时），人工作业在后。
function pdRows(d) {
  const rows = [];
  const asks = (d && Array.isArray(d.asks)) ? d.asks : [];
  const hands = (d && Array.isArray(d.handoffs)) ? d.handoffs : [];
  const seen = [];      // 埋点用：留**原文** question，rows 里的 text 已转义
  for (const a of asks) {
    if (!a || !a.id) continue;
    seen.push({ id: String(a.id), ws: String(a.ws || ""),
      sid: String(a.sid || ""), q: String(a.question || ""),
      kind: String(a.kind || ""),
      opts: Array.isArray(a.options) ? a.options.length : 0 });
    rows.push({
      k: "ask",
      id: pdEscape(a.id),
      ws: pdEscape(a.ws),
      sid: pdEscape(a.sid),
      text: pdEscape(a.question),
      options: Array.isArray(a.options) ? a.options : [],
      multi: !!a.multi,
      // 分套方案（todo 的 ask 用）：每套 {title, items}。发下来的是什么就画什么，
      // 前端不参与"要不要分套"的判断 —— 那是服务端按有没有分支决定的。
      plans: Array.isArray(a.plans) ? a.plans : [],
      kind: pdEscape(a.kind),
    });
  }
  for (const h of hands) {
    if (!h || !h.hid) continue;
    rows.push({
      k: "hand",
      id: pdEscape(h.hid),
      ws: pdEscape(h.ws),
      sid: pdEscape(h.sid),
      title: pdEscape(h.title),
      text: pdEscape(h.text),
      detail: pdEscape(h.detail),
      ats: Array.isArray(h.ats) ? h.ats : [],
      capture: !!h.capture,
    });
  }
  pdLogAsks(seen);
  return rows;
}

// 签名里**不放**倒计时这类每秒都变的字段：变了就整条重排，按钮会被点飞。
function pdSig(d, rows) {
  const parts = [];
  for (const r of rows) {
    if (r.k === "ask") {
      // plans 必须进签名：换一套方案的条目而标题不变时，只比 options 会判成"没变"，
      // 界面上就还是旧那几套的条目。
      parts.push(["ask", r.id, r.ws, r.sid, r.text, r.kind, r.multi ? 1 : 0,
        r.options.join("\u0001"),
        r.plans.map(function (p) {
          return String((p && p.title) || "") + "\u0001" +
            ((p && p.items) || []).join("\u0001");
        }).join("\u0002")].join("\u0002"));
    } else {
      parts.push(["hand", r.id, r.ws, r.sid, r.text, r.detail,
        r.ats.length, r.capture ? 1 : 0].join("\u0002"));
    }
  }
  return parts.join("\u0003");
}

function pdBtn(text, cls, onClick) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = cls || "";
  b.textContent = text;
  b.addEventListener("click", function (ev) {
    ev.preventDefault();
    ev.stopPropagation();
    onClick();
  });
  return b;
}

// 这一行摊开了吗。默认值**跟着会话走**：当前会话的那几条默认摊开（人正看着它，
// 再点一次是白点），别的会话默认折叠（带子是常驻的，几条题全摊开屏幕就吃光了）。
// PD.open 记人的**显式**动作：true 展开 / false 收起 / 没这个 key = 跟默认走。
// 服务端快照里没有这个态，所以切会话后没人动过的行会跟着换默认值。
function pdOpen(r) {
  const v = PD.open[r.id];
  if (v === true || v === false) return v;
  return pdIsCur(r);
}

// 这一行是不是「我现在正看着的那个会话」。两边口径不同：任务台看它自己的
// 选中项（选中终端时一律不算当前），主界面要求工作区一致且标签页就是它。
function pdIsCur(r) {
  if (typeof DETACHED_BOARD !== "undefined" && DETACHED_BOARD) {
    if (typeof DT === "undefined" || !DT || !DT.key) return false;
    const k = (typeof dtKey === "function")
      ? dtKey("chat", r.ws, r.sid)
      : ("chat|" + (r.ws || "") + "|" + r.sid);
    return DT.key === k;
  }
  if (typeof S === "undefined" || !S) return false;
  if ((r.ws || "") !== (S.workspace || "")) return false;
  const key = (typeof tabKey === "function")
    ? tabKey(r.sid, r.ws || S.workspace)
    : ((r.sid || "") + "@" + (r.ws || ""));
  return !!S.activeSid && S.activeSid === key;
}

// 展开 / 勾选态拼成签名的一段，交给 pdPaint 一起比（见那里的注释）。
// 两类行都要算：漏掉 hand 的话「点开人工作业没反应」—— 内容签名没变，
// pdPaint 会认为整块没动，一个 DOM 都不重建。
function pdViewSig(rows) {
  const parts = [];
  for (const r of rows) {
    if (r.k !== "ask" && r.k !== "hand") continue;
    if (!pdOpen(r)) { parts.push("-"); continue; }
    parts.push(r.k === "ask" ? "o" + "\u0003" + pdPickOf(r).join("\u0001") : "o");
  }
  return parts.join("\u0002");
}

// 展开 / 收起一行。展开时**先切到那一轮所在的会话再摊开** ——
// 人得看见自己这一点落到哪个会话里；反序就成了「我点了，不知道它去了哪」。
// 收起不切：收个行不该把屏幕拽走。
async function pdExpand(r) {
  if (pdOpen(r)) {
    // 显式收起：记 false，不能 delete —— delete 会掉回「跟着会话走」的默认值，
    // 当前会话那一行就永远收不起来（点了没反应）。
    PD.open[r.id] = false;
    pdPaint();
    return;
  }
  await pdGo(r);
  PD.open[r.id] = true;
  pdPaint();
}

// 切了会话：人手动点过的展开 / 折叠作废，回到「当前会话摊开、别的折叠」的默认。
// 必须显式清 —— pdExpand 收起记的是 false 而不是 delete，留着就等于人还按着它，
// 切到别处那几条也跟着以人的旧选择出现。
// 勾选态 PD.pick **不动**：那是人正在填的答案草稿，切走再切回应当还在。
function pdForget() {
  if (!Object.keys(PD.open).length) return;
  PD.open = {};
  if (PD.data) pdPaint();   // 有数据就立刻重画，不等下一拍轮询
}

// 这一行当前勾了哪些。plans（分套方案）默认**全勾** —— 人拿到的是「这几套我大体都要，
// 只想去掉一两项」，所以值得记的只是"取消掉的那几条"。非 plans（老的 items 多选）默认空。
// 三态和 pdOpen 同一个道理：undefined = 跟默认走，显式数组 = 人改过了。
function pdPickOf(r) {
  const cur = PD.pick[r.id];
  if (cur) return cur;
  // 兜底：没有 plans 的 todo 卡 = 服务端删掉 items 入口之前留下的老 rec（刷新后靠
  // /api/pending 还会画出来）。语义仍是"这几条本来就要做，只去掉不要的"，所以默认全勾。
  // 普通 ask_user 卡也没有 plans，但那不是清单，仍然是空。
  if (!r.plans.length) return r.kind === "todo" ? r.options.slice() : [];
  // plans 卡的每条身份是「组下标 \u0001 条目」，不是条目文本本身：几组里都写
  // 「改 pdBody」时它们是彼此独立的两处，点一处不该联动别处。
  // 几组同时可勾、跨组也行 —— 没有"先选一组"这一层了：点组头＝把那组勾中的交上去。
  const out = [];
  r.plans.forEach(function (p, i) {
    const seen = {};
    for (const it of ((p && p.items) || [])) {
      const s = String(it);
      // 同一组里写重复了只留一个：那确实就是一件事
      if (seen[s]) continue;
      seen[s] = 1;
      out.push(i + "\u0001" + s);
    }
  });
  return out;
}

// 勾选身份还原成条目文本（提交用）。非 plans 的卡本来就是文本，原样返回。
// 跨组同名条目还原后会有两条一样的文本，去重交给写清单那侧的 agent_todo.normalize
// —— 那本来就是"同一件事合并成一条"，不是这里该管的。
function pdPickText(k) {
  const s = String(k);
  const i = s.indexOf("\u0001");
  return i < 0 ? s : s.slice(i + 1);
}

// 点组头 = 就用这一组，**点完即提交**（不再有"选中高亮 + 底部提交"两步）。
// 交的是这一组里**当前勾中的**那几条：默认全勾，人取消了哪条就不带哪条。
// 一条都没勾 = 这一轮没目标，说清就行、不提交（空数组会被服务端判成 empty）。
function submitPlan(r, i) {
  const out = [];
  for (const k of pdPickOf(r)) {
    if (String(k).indexOf(i + "\u0001") === 0) out.push(pdPickText(k));
  }
  if (!out.length) { toast("这一组一条都没勾"); return; }
  pdAnswer(r, out);
}

function pdPick(r, label) {
  // 先按默认铺开再 toggle：否则人取消一条，pick 就变成"只剩这一条"。
  const pick = pdPickOf(r).slice();
  const i = pick.indexOf(label);
  if (i >= 0) pick.splice(i, 1);
  else pick.push(label);
  PD.pick[r.id] = pick;
  pdPaint();
}

// 展开后的内容：选项直接就是 todo 行。勾中的文本提交时**整份替换**该会话的
// 清单 —— 「接下来按哪几条干」由人这一次勾选定下来，不用再口述一遍。
function pdBody(r) {
  const body = document.createElement("div");
  // 多块方案横向等分（PD_CSS 的 .pd-body.pd-plans）：1 块仍竖排撑满 —— 一块横向没意义，
  // 而且普通选择题也是 .pd-body，不能跟着变成 row。
  body.className = "pd-body" + (r.plans.length > 1 ? " pd-plans" : "");
  // 列数必须**显式**给：只靠 grid-auto-flow:column 出来的是隐式网格，隐式网格里
  // 没有"最后一条线"，CSS 里的 grid-column:1/-1 因此失效 —— 结果是非 .pd-plan 的
  // 直属子项也占一格，跟方案块平分（「✎ 写一句」当初就是这么跑到第 4 格去的）。
  if (r.plans.length > 1) {
    body.style.gridTemplateColumns = "repeat(" + r.plans.length + ",minmax(0,1fr))";
  }
  const pick = pdPickOf(r);
  // 分套方案：几组**一起显示**，组内条目默认全勾、可逐条取消（取消的只是那一条）。
  // 点组标题 = 就用这一组，**点完即提交** —— 不做持久选中态：交了这卡就没了，
  // 留着高亮只会让人以为还得再点一次「提交」（底部已经没有提交按钮了）。
  if (r.plans.length) {
    r.plans.forEach(function (p, i) {
      const blk = document.createElement("div");
      blk.className = "pd-plan";
      const items = [];
      for (const x of ((p && p.items) || [])) {
        const s = String(x);
        if (items.indexOf(s) < 0) items.push(s);
      }
      const multiPlan = r.plans.length > 1;
      const hd = document.createElement("div");
      hd.className = "pd-plan-head";
      // 多块时组头只留「方案 N · 标题（M 项）」：1/4 宽下再缀「点这里就用这组」会折三四行，
      // 那句说明挪进 title（鼠标悬停可见）。单块时宽度够，仍带在文案里。
      hd.textContent = (multiPlan
        ? "方案 " + (i + 1) + " · " + pdEscape((p && p.title) || "")
        : pdEscape((p && p.title) || "本轮清单")) +
        "（" + items.length + " 项" + (multiPlan ? "" : "，点这里就用这组") + "）";
      hd.title = "点这一行＝交这一组里勾中的那几条";
      hd.addEventListener("click", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        submitPlan(r, i);
      });
      blk.appendChild(hd);
      // 组内条目复用选项行（[ ] / [x]）：默认全勾，人只需取消不想要的那几条。
      for (const it of items) {
        const key = i + "\u0001" + it;   // 勾选身份带组号，见 pdPickOf
        const on = pick.indexOf(key) >= 0;
        const line = document.createElement("div");
        line.className = "pd-opt" + (on ? " on" : "");
        const box = document.createElement("span");
        box.className = "pd-box";
        box.textContent = on ? "[x]" : "[ ]";
        line.appendChild(box);
        const txt = document.createElement("span");
        txt.className = "pd-opt-text";
        txt.textContent = "· " + pdEscape(it);
        txt.title = it;
        line.appendChild(txt);
        line.addEventListener("click", function (ev) {
          ev.preventDefault();
          ev.stopPropagation();
          pdPick(r, key);
        });
        blk.appendChild(line);
      }
      body.appendChild(blk);
    });
  } else {
    if (!r.options.length) {
      const empty = document.createElement("span");
      empty.className = "pd-empty";
      empty.textContent = "（这道题没给选项，用「写一句」回）";
      body.appendChild(empty);
    }
    for (const opt of r.options) {
      // raw 是原值（提交用），label 只是显示用的转义结果 ——
      // 混用会把 &amp; 这种实体交到服务端去。
      const raw = String(Array.isArray(opt) ? opt[0] : opt);
      const on = pick.indexOf(raw) >= 0;
      const line = document.createElement("div");
      line.className = "pd-opt" + (on ? " on" : "");
      const box = document.createElement("span");
      box.className = "pd-box";
      box.textContent = on ? "[x]" : "[ ]";
      line.appendChild(box);
      const txt = document.createElement("span");
      txt.className = "pd-opt-text";
      txt.textContent = pdEscape(raw);
      txt.title = raw;
      line.appendChild(txt);
      line.addEventListener("click", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        // 单选：点一项就是答案
        if (!r.multi) { pdAnswer(r, raw); return; }
        pdPick(r, raw);
      });
      body.appendChild(line);
    }
  }
  const acts = document.createElement("div");
  acts.className = "pd-actions";
  // 只有**普通多选 ask**（没有 plans）才画提交按钮：它没有组头可点，删了就交不出去。
  // plans 卡一律靠点组头提交，底部只剩「✎ 写一句」。
  if (r.multi && !r.plans.length) {
    const go = pdBtn("提交" + (pick.length ? "（" + pick.length + " 项）" : ""),
      "pd-submit", function () {
        if (!pick.length) { toast("先勾几条"); return; }
        pdAnswer(r, pick.map(pdPickText));
      });
    go.disabled = !pick.length;
    acts.appendChild(go);
  }
  // 「✎ 写一句」不在这里 —— 它在标题行（pdRow 的 .pd-say 按钮），
  // 放展开体里会被 grid 当成一格，跟方案块平分。
  // acts 空着就**不要 append**：空的 .pd-actions 也是 body 的直属子项，
  // 在 .pd-plans 里照样占一格。
  if (acts.children.length) body.appendChild(acts);
  return body;
}

// 一行待办：默认只露一条摘要（谁在等、在等什么），选择题点摘要才展开。
// 为什么默认折叠：带子是常驻的，几条题的选项全摊开会把屏幕吃掉，而多数时候
// 人只想先扫一眼"现在有几件事卡在我这"。
// 人工作业展开后的内容：说明 + 截止提醒 + 三个动作。
// 【AI改】以前「完成 / 取消 / 切过去」平铺在摘要行上，handoff 根本没有折叠态；
// 现在摘要行只留「工作区 · 谁 · 一句话」，动作全进展开体，跟选择题同构。
function pdHandoffBody(r) {
  const body = document.createElement("div");
  body.className = "pd-body";
  if (r.detail) {
    const d = document.createElement("span");
    d.className = "pd-detail";
    d.textContent = r.detail;
    body.appendChild(d);
  }
  if (r.ats && r.ats.length) {
    const at = document.createElement("span");
    at.className = "pd-empty";
    at.textContent = "提醒：" + r.ats.map(function (a) {
      if (!a) return "";
      return [a.label, a.at].filter(Boolean).join(" ");
    }).filter(Boolean).join(" / ");
    body.appendChild(at);
  }
  const acts = document.createElement("div");
  acts.className = "pd-actions";
  acts.appendChild(pdBtn("完成", "", function () { pdHandoff(r, "done"); }));
  acts.appendChild(pdBtn("取消", "", function () { pdHandoff(r, "cancelled"); }));
  // 【AI改】「自定义答案」入口。旧卡片一早就有一个（30-chat.js:2335 的 b3，
  // 注释写明「自定义文本按『已完成 + 备注』提交」），卡片搬进带子时只搬了
  // 完成 / 取消 / 切过去三个，这一个丢了 —— 于是活做完了但结果不止一句话时，
  // 人只能交一张空回执，AI 下一轮还得问一遍「结果怎么样」，一次作业拆成两轮。
  // 语义与旧卡一致：写的文本按 `done` 提交，进后端 `_handle_handoff_done` 的 note。
  acts.appendChild(pdBtn("✎ 自定义…", "pd-custom", function () {
    // openCustomBox 是 30-chat.js 的全局（index.html 先加载它），带子这边直接复用；
    // 老页面 / 单测里没有它就退回 prompt，功能不缺、只是不能多行。
    if (typeof openCustomBox === "function") {
      openCustomBox(acts, {
        placeholder: "写结果 / 备注，回车提交（算作已完成）",
        onCommit: function (t) { return pdHandoff(r, "done", t); },
      });
    } else {
      const v = window.prompt("结果 / 备注（回车提交，算作已完成）：", "");
      if (v == null) return;
      pdHandoff(r, "done", v);
    }
  }));
  acts.appendChild(pdBtn("切过去", "pd-go", function () { pdGo(r); }));
  body.appendChild(acts);
  return body;
}

function pdRow(d, r) {
  const row = document.createElement("div");
  row.className = "pd-row pd-" + r.k;
  row.title = r.detail || r.text;

  const head = document.createElement("div");
  head.className = "pd-row-head";

  const badge = document.createElement("span");
  badge.className = "pd-badge";
  badge.textContent = r.k === "ask" ? "?" : "人";
  head.appendChild(badge);

  const who = document.createElement("span");
  who.className = "pd-who";
  who.textContent = pdWho(d, r);
  who.title = r.ws + " / " + r.sid;
  head.appendChild(who);

  const txt = document.createElement("span");
  // 拆出来的那张清单卡（kind=todo）不加警示色：它是「你写的那句」的回执，
  // 不是要你当心的确认；标题也换个词，免得看着像又冒出来一个新问题。
  txt.className = "pd-text" + (r.k === "ask" && r.kind
    && r.kind !== "plain" && r.kind !== "todo" ? " pd-warn" : "");
  txt.textContent = r.k === "ask"
    ? ("【" + (r.kind === "todo" ? "勾选清单" : "在等回答") + "】" + r.text)
    : r.text;
  head.appendChild(txt);
  row.appendChild(head);

  // 【AI改】「✎ 写一句」放这里（标题行），不放展开体：展开体里它会被 grid 当成
  // 第 N+1 个格子，跟方案块平分（现场看到的就是「三块方案 + 右边一个写一句」）。
  // 语义不变：普通询问里这句就是答案；清单卡上它把「现有清单 + 新的一句」一起重排。
  if (r.k === "ask") {
    // 【AI改】两个固定快捷回答：把「✎ 写一句」里最常打的两句话固化成按钮。
    // 确认卡（kind=confirm）不加：它上传的自定义文本会被服务端的五档白名单退回去，
    // 点了等于白点，反倒让人以为已经答了。
    if (r.kind !== "confirm") {
      [["仅更新文档", "仅更新文档：这一轮不要再改代码，把结论落进 md 就算完事。"],
        ["仅回复", "仅回复：不要再动任何文件，直接把结论回复给我。"]].forEach(function (p) {
        head.appendChild(pdBtn(p[0], "pd-jump", function () {
          pdAnswer(r, p[1], true, p[0]);
        }));
      });
    }
    const say = pdBtn("✎ 写一句", "pd-say", function () {
      const v = window.prompt("给这个会话写一句（清单卡会拿现有清单和新的一句一起重排）：", "");
      if (v == null) return;
      const text = String(v).trim();
      if (text) pdAnswer(r, text, true);
    });
    // 不能顺手把这一行也展开了：pdBtn 的点击会冒到 head 上的展开监听，
    // 单独拦一层（同元素同阶段、注册在后，拦得住后续冒泡）。
    say.addEventListener("click", function (ev) { ev.stopPropagation(); });
    head.appendChild(say);
  }

  const caret = document.createElement("span");
  caret.className = "pd-caret";
  caret.textContent = pdOpen(r) ? "▾" : "▸";
  head.appendChild(caret);
  // 两类行都能点开：选择题摊开是选项 / 勾选，人工作业摊开是说明和
  // 完成 / 取消 / 切过去。共同点是「点开 = 先切到它所属的会话」，
  // 所以走同一个 pdExpand，不再各写一套。
  head.addEventListener("click", function (ev) {
    ev.preventDefault();
    ev.stopPropagation();
    // 展开是人的动作：pdGo 内部已经单独 toast 过失败，这里再把 promise
    // 兜住，免得一次未处理的 reject 把点击行为整体打断。
    const p = pdExpand(r);
    if (p && typeof p.catch === "function") p.catch(function () {});
  });
  if (pdOpen(r)) row.appendChild(r.k === "ask" ? pdBody(r) : pdHandoffBody(r));
  return row;
}

// 【AI改】浮层的 top：带子不再占文档流，得自己算「盖在哪儿」。
// 主界面要**让过会话标签栏** —— 否则它压住标签栏，连切标签都点不到（折成一行
// 也照样压，二十来像素的条子一样要命）。任务台贴顶：待办清单 / 进度条 / 日志区
// 本来就在最上面，它就是要盖在它们上面（这正是用户要的"覆盖而不是往下顶"）。
// 用 offsetHeight 实测而不是写死：标签栏没有标签时 style.css 的 .sess-tabs:empty
// 是 display:none，offsetHeight 正好是 0。
function pdDockTop(dk) {
  if (dk && dk.id === "dtPendDock") return 0;
  const tabs = document.getElementById("sessTabs");
  return (tabs && tabs.offsetHeight) || 0;
}

// 点标题 = 折叠 / 展开整条带子。全局单例、不随会话变（见 PD.dockOpen 的注释）。
function pdDockToggle() {
  PD.dockOpen = !PD.dockOpen;
  pdPaint();
}

// 带子里的三段是**固定**的兄弟节点：标题 / 采集条（probe.js 的，不属于这里）/
// 待办行。probe.js 把横幅插进 .pd-probe 里，所以这里绝不能整块 textContent=""
// —— 清掉之后它要等下一拍才回来，屏幕上就是"采集中"闪一下没了。
function pdParts(dk) {
  let head = dk.querySelector(".pd-head");
  let probe = dk.querySelector(".pd-probe");
  let list = dk.querySelector(".pd-list");
  if (!head) { head = document.createElement("div"); head.className = "pd-head"; }
  // 标题的点击只绑一次：pdParts 每拍都跑，重复 addEventListener 会让一次点击
  // 触发 N 次折叠（N 是偶数时看着就是"点了没反应"）。
  if (!head.dataset.dockBound) {
    head.dataset.dockBound = "1";
    head.addEventListener("click", pdDockToggle);
  }
  if (!probe) { probe = document.createElement("div"); probe.className = "pd-probe"; }
  if (!list) { list = document.createElement("div"); list.className = "pd-list"; }
  // 只在**顺序不对**时才动节点。appendChild 对已在文档里的节点是「先从父节点摘下、
  // 再插回」—— 每拍无条件搬一次，`.pd-list` 里正在聚焦的 <input> 会立刻 blur，
  // 表现就是「点进输入框打不进字」（pdPaint 每 2 秒跑一次）。
  // 判据看相对位置、不看 dk.children.length：带子以后加节点时，长度法会把
  // "顺序对但多了一个"误判成需要重排。
  const kids = dk.children;
  const at = Array.prototype.indexOf.call(kids, head);
  if (at < 0 || kids[at + 1] !== probe || kids[at + 2] !== list) {
    dk.appendChild(head);   // 走到这里说明确实要重排，一动就动全
    dk.appendChild(probe);
    dk.appendChild(list);
  }
  return { head: head, probe: probe, list: list };
}

// 画一遍。内容没变就直接返回 —— 这不是优化，是正确性：
// 每 2 秒重建 DOM，正在按的按钮会在按下和松开之间被换掉，点击就丢了。
function pdPaint() {
  const d = PD.data;
  const rows = pdRows(d);
  const docks = pdDocks();
  if (!docks.length) return;

  // 签名 = 服务端内容 + 本地展开 / 勾选态。少了后半截，点开的那一行下一拍
  // 就会被 sig 判定成"没变"而不重画（表现为点了没反应）。
  // 【AI改】整条带子的折叠态也拼进来：点标题来回折，内容一模一样，不比它
  // 就会被判成没变 —— 点标题毫无反应。
  const sig = rows.length
    ? pdSig(d, rows) + "\u0004" + (PD.dockOpen ? "1" : "0") + "\u0005" + pdViewSig(rows)
    : "";
  for (const dk of docks) {
    const p = pdParts(dk);
    if (!rows.length) {
      p.head.textContent = "";
      p.list.textContent = "";
      p.head.style.display = "none";
      const probing = !!p.probe.textContent.trim();
      // 没有待办、只有采集条时不能折成一行：折叠会把 .pd-probe 藏掉，
      // "正在采"就彻底看不见了。所以有采集就一律铺开。
      dk.classList.toggle("min", !probing && !PD.dockOpen);
      dk.style.top = pdDockTop(dk) + "px";
      if (probing) dk.classList.remove("hidden");
      else dk.classList.add("hidden");
      continue;
    }
    p.head.style.display = "";
    dk.classList.remove("hidden");
    // 【AI改】浮层两件事每拍都写：折成一行还是展开；top 让过多少（主界面避开
    // 标签栏）。这两个不进 sig 判定 —— top 要跟着标签栏高度变，而标签栏出现 /
    // 消失未必改内容签名。
    dk.classList.toggle("min", !PD.dockOpen);
    dk.style.top = pdDockTop(dk) + "px";
    p.head.textContent = "待办 " + rows.length + " 件"
      + (PD.dockOpen ? " ▾" : " ▸")
      + (PD.dockOpen || !p.probe.textContent.trim() ? "" : " · 采集中");
    if (sig === PD.sig) continue;
    p.list.textContent = "";
    for (const r of rows) p.list.appendChild(pdRow(d, r));
  }
  PD.sig = sig;
}

async function pdPoll() {
  if (!PD.on || PD.busy) return;
  if (typeof document !== "undefined" && document.hidden) return;
  const docks = pdDocks();
  if (!docks.length) return;
  PD.busy = true;
  try {
    let q = "";
    for (const w of pdWsList()) q += (q ? "&" : "?") + "ws=" + encodeURIComponent(w);
    // ws 显式传空：工作区已经写在 query 里了（可能不止一个），别再让 api()
    // 追加一个当前工作区上去 —— 任务台会给后端带错口径。
    const r = await api("/api/pending" + q, null, { ws: "" });
    PD.data = r || {};
    pdPaint();
  } catch (e) {
    // 轮询失败保持上一屏：带子是常驻提示，闪成空的比不刷新更吓人。
  } finally {
    PD.busy = false;
  }
}

// 有人点了东西 / 收到 SSE 说状态变了 → 立刻拉一次，不等下一拍。
function pdKick() {
  try { pdPoll(); } catch (e) { /* 带子只是提示，坏了自己不该抛 */ }
}

// 切到某一轮所在的会话。主界面按 workspace → 标签页两级切；
// 任务台那边切它自己的选中项（它就是跨工作区的列表）。
async function pdGo(r) {
  if (typeof DETACHED_BOARD !== "undefined" && DETACHED_BOARD
      && typeof dtSelect === "function") {
    try {
      await dtSelect({ kind: "chat", ws: r.ws, id: r.sid });
    } catch (e) {
      toast("切会话失败：" + e.message, true);
    }
    return;
  }
  if (typeof S === "undefined" || !S) return;
  if (r.ws && r.ws !== S.workspace && typeof applyWorkspace === "function") {
    try {
      await applyWorkspace(r.ws, {});
    } catch (e) {
      toast("切工作区失败：" + e.message, true);
      return;
    }
  }
  const key = (typeof tabKey === "function")
    ? tabKey(r.sid, r.ws || S.workspace)
    : r.sid;
  if (!S.tabs[key] && typeof ensureTab === "function") {
    try { ensureTab(r.sid, pdSessTitle(PD.data, r.ws, r.sid, r.title), r.ws || S.workspace); }
    catch (e) { /* 建标签失败就只提示提交结果，下面照常提交 */ }
  }
  if (typeof switchTabByUser === "function") switchTabByUser(key);
  else if (typeof switchTab === "function") switchTab(key);
}

// 提交答案。勾中的那几项就是 value：普通 ask_user 拿它当答案，清单卡
// （todo(action=ask)）拿它当这一轮的 todo —— 由服务端按卡的种类决定。
// custom=true：这是「✎ 写一句」交上去的一句话。普通 ask_user 里它就是答案；
// 清单卡（todo(action=ask)）上它会触发「拿上一版清单一起重排」—— 两种情况都由
// 服务端按卡的种类处理，这里只提交 value，不传也不猜清单。
async function pdAnswer(r, value, custom, short) {
  // 【AI改】诊断：谁点的提交。带子上"没人点却答掉了"要先分清是哪条路 ——
  // 这一条、旧卡片的 submit、还是某处 DOM 事件穿透，栈里一眼看得出来。
  try {
    console.log("[pdAnswer]", r.id, Array.isArray(value) ? "n=" + value.length : "one",
      custom ? "custom" : "", new Error().stack);
  } catch (e) { /* 诊断不能影响提交 */ }
  // 先切会话再提交：提交完这一轮就继续跑了，人是靠"切过去看到气泡"确认的。
  await pdGo(r);
  const body = { ask_id: r.id, value: value, ws: r.ws, sid: r.sid };
  if (custom) body.custom = true;
  try {
    const res = await api("/api/ask/answer", body, { ws: r.ws || "" });
    if (!res || !res.ok) throw new Error("这题可能已经超时，或已经被别处答过");
    const shown = Array.isArray(value) ? value.join(" / ") : value;
    // 卡片已经没了，本地这几个态留着只会越攒越多
    delete PD.open[r.id];
    delete PD.pick[r.id];
    // short：快捷按钮上的字（「仅更新文档」/「仅回复」），只用来给回执换个说法 ——
    // 走的是同一句 custom，服务端分不出也不需要分出是哪颗按钮点的。
    toast(custom ? (short ? "已提交：" + short : "已提交你写的那句")
      : "已提交：" + shown);
  } catch (e) {
    toast("提交失败：" + e.message, true);
    pdKick();
    return;
  }
  pdKick();
}

// 【AI改】第三个形参 note：带子上「✎ 自定义…」写的那段文本走 `done` + note 提交。
// 不传（点「完成」）就是空串，行为与以前一致 —— 所以「取消」那条 prompt 保留在
// `!note && status === "cancelled"` 后面，两条入口互不影响。
async function pdHandoff(r, status, note) {
  // 【AI改】同理留栈：人工作业也有"没人点就完成"的报告。
  try {
    console.log("[pdHandoff]", r.id, status, new Error().stack);
  } catch (e) { /* 同上 */ }
  await pdGo(r);
  note = String(note || "").trim();
  if (!note && status === "cancelled") {
    const v = window.prompt("取消这件人工作业的理由（模型会看到）：", "已不需要做了");
    if (v == null) return;
    note = String(v).trim();
  }
  try {
    const res = await api("/api/handoff/done",
      { ws: r.ws, sid: r.sid, id: r.id, status: status, note: note },
      { ws: r.ws || "" });
    if (!res || res.ok === false) throw new Error("服务端没接这个回执");
    toast(status === "done" ? "已标记完成" : "已取消");
  } catch (e) {
    toast("提交失败：" + e.message, true);
    pdKick();
    return;
  }
  pdKick();
}

function pdBoot() {
  if (PD.on) return;
  PD.on = true;
  const css = document.createElement("style");
  css.id = "pdCss";
  css.textContent = PD_CSS;
  document.head.appendChild(css);
  // 第一拍晚一点：首屏还有 login / 工作区 / 会话列表在抢连接，
  // 这条带子是"锦上添花"的提示，别去挤它们。
  setTimeout(function () { pdPoll(); }, 1200);
  PD.timer = setInterval(pdPoll, PD_MS);
  // 切回来 / 持久化之后马上对一次：定时器在后台是被浏览器掐住的，
  // 光靠它会出现"切回来还是十分钟前那屏"。
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) pdKick();
  });
}

// 必须等 load 之后再起：这个文件排在 30-chat / 37-detached 前面，
// 那两份里的 DT / S / sendBtn 还在 TDZ 里，脚本一执行就开轮询会直接
// 报 "Cannot access 'DT' before initialization"（静态检查也会拦这一条）。
if (document.readyState === "complete") {
  setTimeout(pdBoot, 0);
} else {
  window.addEventListener("load", pdBoot);
}

// ---------------------------------------------------------------------------
// 卡顿归因：pdPaint 重建待办 / 卡片的 DOM，条目一多就是一次几秒的同步操作
// （日志里每次卡顿前面都有一条 pd.ask）。包一层，不改函数体。
// ---------------------------------------------------------------------------
(function () {
  const raw = pdPaint;
  pdPaint = function () {
    const self = this, args = arguments;
    return rtCur("pd", function () { return raw.apply(self, args); });
  };
})();
