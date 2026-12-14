// ---------------------------------------------------------------------------
// 工作空间任务台（独立窗口 `/?detached=board`）
//
// 任务台只有这一种形态：**永远开在独立窗口里**。放到主界面右栏里看着像个
// 分栏，但会话的流、终端的输出都是"发起连接的那个页面"私有的，另一个窗口
// 拿不到 —— 真要跨窗口看同一个后台任务，只能走后端那份账本。
//
// 数据来源（全是后端）：
//   · 主窗口的 DOM 一概用不上，这里是另一个 JS 上下文；
//       /api/sessions         所有工作区的会话列表
//       /api/chat/active      哪些会话此刻还在生成
//       /api/chat/live        某个会话正在写的正文（后端 tee 了一份）
//       /api/chat/stop        停掉某个会话的生成
//       /api/term/jobs        所有终端命令（含别的窗口发起的）
//       /api/term/tail        某条命令的增量输出
//       /api/term/kill        停掉某条命令
//
// 换句话说：**这个窗口能看、能发、能停，但停和看都走后端那条账本**，
// 而不是靠"把主窗口的 DOM 搬过来"。
//
// 边界：终端命令的**存续**仍取决于发起它的那条连接 —— 后端探到 EOF 会杀
// 进程树（见 _client_gone）。所以主窗口一关，正在跑的命令也会结束；这里
// 跟的是"还活着的任务"，不是"能独立续命的任务"。
// ---------------------------------------------------------------------------
"use strict";

const DT = {
  on: false,
  items: [],
  // 右键「关闭会话」关掉的会话：只从 items 里拿掉（会话文件没动），
  // 留在这里给「历史会话」弹窗当第二张表。dtLoadItems 每拍重建。
  closedItems: [],
  remotes: [],              // 远程工作区（ssh://...），dtLoadItems 每次刷新
  sig: "",
  key: "",                  // "chat|ws|sid" / "term|jobid"
  timer: 0,                 // 下一拍的 setTimeout id（见 dtSchedule）
  busy: false,              // 上一拍还在飞：这一拍直接跳过，别让请求叠起来
  ownJob: "",               // 本窗口发起的终端命令 id（它的输出走 SSE，不靠 tail）
  // 顶部这几个字段只描述**当前正在看**的那个会话；切走时它的运行态存进 bg，
  // 切回来再装回去。以前只有一套字段，会话4 还在生成时切到会话6：
  //   · 会话4 的流回调继续往 live 里追加 → 会话6 的窗口里蹦出会话4 的正文；
  //   · sending 一直是 true → 会话6 点发送走 `if (sending) return`，静默发不出去。
  // 待办清单（主界面的 tab 上新常驻那一份）。字段名照抄 25-tabs.js 的
  // `todoEl / todoItems / todoOpen` —— 渲染直接复用 30-chat.js 的 renderTodo，
  // 形状对不上的话它一进去就 return。sid / ws 是给 clearTodo 回写磁盘用的。
  // sig = 上次画过的内容指纹（见 dtPaintTodo）。
  todo: { todoEl: null, todoItems: [], todoOpen: true, sid: "", ws: "", sig: "" },
  chat: {
    ws: "", sid: "", seq: -1, running: false, sending: false,
    // 增量账本（/api/chat/live 的 sn/off/tx/rlen/rx）：后端每拍把新的号发回来，
    // 下一拍原样带回去就只收增量。-1 = 还没同步过（这一拍照旧拿全量）。
    sn: -1, off: -1, tx: -1, rlen: -1, rx: -1,
    // 这个会话用的智能体（src/modes/*.json 的 id）。空 = 用默认模式；
    // 真正的值以会话文件为准（dtLoadHistory 拿到 /api/session 的 agent 后覆盖）。
    agent: "",
    // 历史怎么进上下文（auto 自动压缩 / user 只带用户消息 / none 不带历史 /
    // lite 精简 / notes 结论历史）：**全局**设置，存在 .ai/ui.json，见 S.compactMode。
    reasoning: "",          // 本轮模型的思考过程（只给界面，见 /api/chat/live）
    // 思考过程最近一次**真的长出新字**的时刻（Date.now()）。dtThinking()
    // 用它判「还在思考」，而不是「本轮还没有正文和工具」—— 见那个函数。
    rAt: 0,
    trace: "",              // 本轮工具轨迹（后端 /api/chat/live 带回来的）
    traceSig: "",           // 上次画过的 trace，变了才重建工具行（免得每秒闪）
    segs: [],               // 有序段：[{kind:"text",text} | {kind:"tool",id,name,args,result,ok}]
    // 段身份数组，和 segs 一一对应。以前是一个拼起来的 sig 字符串：任意一段
    // 变了就整行 `textContent=""` 重铺，旧元素上的 _mdSrc 缓存全丢 → 每多一段
    // 就把前面所有段（最多 300）的 markdown 重算一遍，复杂度 O(n²)。交付那一步
    // segs 一次涌进上百段，全在这一帧里跑完，界面就死了。
    // 现在按前缀比对：只有新段才建节点、才算 markdown。
    segKeys: [],
    segEls: [],             // 和 segs 一一对应的 DOM（被折掉的早期工具行是 null）
    segMoreEl: null,        // 「⋯ 还有 N 条更早的工具记录」那颗按钮
    // 实时路径的工具行账本，**时间序**（最早的在前）：超上限时从头部摘节点。
    // 只留 segEls 不够 —— 那儿按下标存，找不出"哪几行最早"。
    toolRows: [],
    // ---- 历史重铺的增量账本 ----
    // 每轮结束（running -> 不 running）都会 dtPaintChat(true)。以前那条路径是
    // `log.textContent=""` 再照 history 全量重建：节点一换，挂在节点上的 _mdSrc
    // 缓存全失效，一页 20 条里每段正文 / 每块阶段结论都要重跑 mdToHtml，一轮
    // 150~300 次；翻过页之后按 pages 线性放大。现在比对历史前缀，只摘尾巴、
    // 只建新增的那几条。
    histKeys: [],           // 历史消息的稳定身份（dtMsgKey），和第几条一起比
    histEls: [],            // 和 histKeys 一一对应的 .dt-msg 节点
    histSid: "",            // 上面这两份属于哪个会话键：跨会话一律整块重铺
    histMore: null,         // 顶部「加载更早」按钮的引用（增量时要复用/更新文案）
    busy: "",               // 临时状态提示（如「校验中…」）：来自 /api/chat/live，不落历史
    // SSE 里的 notice（「正在压缩上下文…」「已附带 2 个文件」）：主界面由
    // addNotice 单独画，任务台以前整条分支都没有 —— 见下面 readSSE 里的说明。
    // 和 busy 分开存：busy 每秒被 /api/chat/live 覆盖，notice 不该被它冲掉。
    notice: "",
    // ---- 历史分页 ----
    // 首屏只铺最后 DT_PAGE 条，更早的点日志区顶部的「加载更早」往回翻。
    // 以前 /api/session 不带任何参数 = 全量：一个 8MB 的界面流水要一次铺出
    // 两万来个节点，切一次会话就是几秒白屏 —— 任务台"转圈很久"的主因就在这。
    more: false,            // 前面还有更早的历史
    start: 0,               // 下一页的 before（后端给的**绝对**下标）
    total: 0,               // 服务端一共多少条（按钮上写"还有 N 条"）
    anchorH: 0,             // 「加载更早」插入前的 scrollHeight，重铺后靠它钉住视野
    pages: 1,               // 已经铺了几页（每轮结束会重拉历史，按这个数重新要）
    // 一次性标记：这一次是**用户切换过来的**（点会话 / 新建 / 其他窗口选中）。
    // 置上之后 dtPaintChat 强制贴底、dtLoadHistory 只要最新一页，铺完即清。
    // 为什么不复用 sameSid：点**同一个**会话时 sameSid 为真，stick 会退化成
    // dtNearBottom，用户上翻过就再也不回到底部 —— 「点一下会话没滚到最新」。
    forceBottom: false,
    bg: {},                 // 会话键 -> { live, trace, running, seq }（后台会话的运行态）
    sendingSet: new Set(),  // 每个会话键各自一把发送锁
    // /api/chat/live 的分频用：上次拉的时间 + 那次是哪个会话。
    // 正文一秒拉一次太浪费 —— 空闲时没人看它，只是用它发现"别处又开跑了"。
    pollAt: 0,
    pollKey: "",
    // 会话键 -> [{id,text,files,urgent}]：这个会话的排队消息，urgent=点过「立即发送」
    q: {},
  },
  //: 任务台终端是"一条命令一个进程"，`cd` 不会留在 shell 里 —— 所以当前目录
  //: 得前端自己记（后端把纯 cd 接住并回 {cwd}，见 _handle_exec）。
  term: { job: "", ws: "", off: 0, running: false, cwd: "", prevCwd: "",
        // sgr：输出区当前的 ANSI 颜色状态（termSgrNew() 的实例，null = 还没开始）。
        // 终端输出经常"这一段设色、下一段才复位"，跨推送必须接着走。
        sgr: null,
        // ---- 流式（/api/term/shell/stream）----
        stream: null,     // { job, abort }：当前那条长连接（null = 没连）
        pending: "",      // 已收到、还没画的文本（rAF 一次性画，别每条都动 DOM）
        raf: 0,           // 上面那笔的 requestAnimationFrame 句柄
        outChars: 0,      // #dtOut 里大致的字符数（触发截断用，粗算即可）
        // atBottom：用户是不是正看着最底部。只在 scroll 事件里更新（见
        // dtTrackBottom）—— 每帧现读 scrollHeight 会强制同步重排，是最贵的一步。
        atBottom: true,
        cwdBuf: "",       // 尾部 4KB 缓冲：[工作目录] 行可能被切在两块之间
        retryAt: 0,       // 下次允许重连的时刻（断开后退避，别每拍都撞）
        // lastRx：最后一次收到输出的时刻。"一直运行中、却一直没有输出"是判断
        // 远端 PTY 已经断了的唯一线索（见 dtHead 里的 stuck 判定）。
        lastRx: 0,
        // stuck：这一拍认为终端多半已经断了（状态行变成可点的「⟳ 重开终端」）
        stuck: false,
      },
  built: false,
  seen: new Set(),          // 已经收过的附件 id（广播 + 队列会各来一次）
};

function dtOn() {
  return (typeof DETACHED_BOARD !== "undefined") && DETACHED_BOARD;
}

//: 首屏铺多少条历史。口径和主界面一致（30-chat.js 的 UI_TAIL_MESSAGES = 20）：
//: 用户要的是"接着上一条说"，不是一进来就铺满几百条。
const DT_PAGE = 20;
//: 一个工具行容器最多直接铺多少行，超过的折成一颗「展开」（见 dtFillTools）。
//: 只按"条数"分页挡不住这个：一条消息就能带 800 多个 segs（实测 s4 有 891），
//: 一页 20 条里只要夹着这么一条，建节点还是要跑上千次。
//: **露出来的是最新的 cap 行，折起来的是更早的**：任务台就是拿来看"刚跑了什么"的，
//: 折掉最新的等于把用户在等的那几行藏起来（以前方向反了，被反馈过）。
const DT_MAX_TOOLS = 30;
//: 历史对齐时允许旧列表整体平移多少格去搜重叠段（见 dtPaintChat 的 shift）。
//: 正常交付是 1（末轮多一条、窗口前移一格），最多的动作是「加载更早」整页 20 条。
//: 取 DT_PAGE 就够；再大的位移说明历史被压缩过，那条路本来就该退回整块重铺。
const DT_MSG_SHIFT = DT_PAGE;

//: 常驻终端「挂着运行中、却一直没有一行输出」多久就认为它可能已经断了（毫秒）。
//: 只用来**给一个重开的入口**，不自动杀：make -j / 大 svn up 可以十几分钟
//: 一行不输出，误杀比让用户自己多点一下贵得多（见 md/远程终端卡在运行中.md）。
const DT_STUCK_MS = 5 * 60 * 1000;

/**
 * 任务台里「一个会话」的唯一键：**必须带工作区**。
 *
 * 会话是按工作区编号的，每个工作区都有自己的 `s1`。以前 bg（后台运行态）、
 * 发送锁、排队队列全都只用 sid 当键 —— p60 的 `s1` 和 gp 的 `s1` 撞在同一个
 * 槽位上，表现就是"切到 gp 的会话 1，看到的却是 p60 正在跑的内容"。
 */
function dtSessKey(ws, sid) {
  // 工作区部分用 dtWsKey 归一化：同一个目录可能一处写 `D:\a\b`、另一处写
  // `d:/a/b`，不归一化就会出现"明明是同一个会话，却被当成两个槽位"。
  return dtWsKey(ws) + "|" + String(sid || "");
}

/** 排队等结束：入队 + 提示，附件跟着条目走（不会丢图）。 */
function dtQueueHere(key, text) {
  const dq = dtQueuePush(key, text, S.attachments);
  if (!dq) return;
  S.attachments = [];
  dtRenderAttn();
  dtQueueRender();
  toast("已排队 " + (DT.chat.q[key] || []).length + " 条，这一轮结束后自动发送");
}


/** 当前任务台正在看的那个会话的键。 */
function dtCurKey() {
  return dtSessKey(DT.chat.ws, DT.chat.sid);
}

function dtKey(kind, ws, id) {
  return kind + "|" + (ws || "") + "|" + id;
}

/**
 * 工作区路径的比对键。
 *
 * 后端 `/api/chat/active` 回的是 `_STORES` 的键 —— 那是 `os.path.normcase`
 * 过的（Windows 上 `/` 转 `\` 且**转小写**）。前端 `S.trees` 里是原始写法
 * （`D:\workspace\demo`）。不归一化直接拼 key，就永远对不上，列表里所有会话
 * 都显示成"空闲"，耗时和停止键自然也不出现。
 *
 * 规则本体收在 00-core.js 的 wsNorm（主界面标签栏查待答标记用的是同一条），
 * 这里只保留这个名字 —— 任务台内部三十多处都按 dtWsKey 调，改名得全动。
 */
function dtWsKey(ws) { return wsNorm(ws); }

// 以前这里有个 dtEsc（转 & < >），三处用途全在 <pre> 文本上下文、没有属性
// 拼接，和 01-md-core.js 的 escHtml 等价 —— 已统一过去，别再加第二份转义。

// 超长正文的降级（`mdIsLong` / `mdLongHtml`）在 01-md-core.js：异步那条路
// （`dtMdInto` / `chatMdInto`）由 `mdAsync` 里的闸统一处理，这里只剩同步这一条
// 需要自己判一次。
function dtMd(s) {
  // 和主界面一样过一层净化：<trace> 块 / 裸工具标记不该出现在气泡里
  const text = (typeof sanitizeText === "function")
    ? sanitizeText(s || "") : (s || "");
  if (mdIsLong(text)) return mdLongHtml(text);
  return (typeof mdToHtml === "function") ? mdToHtml(text) : escHtml(text);
}

// 异步版：把一版 Markdown 写进节点，渲染在 worker 里做（见 01-md-core.js 的
// mdAsync）。任务台每秒轮询一次，正文一长，dtMd 那条路就是每秒把整篇正文重
// 解析一遍 —— 事件循环被占住，点哪都不动。
//
// 节点既是缓存账本（_mdSrc / _mdHtml），也是 mdAsync 的 key：落盘前核这两个
// 字段，晚到的旧结果直接丢掉，不会出现"内容退一版又跳回来"。
// 比 _mdHtml 而不是 innerHTML：末尾那个闪烁光标是后插进元素的，读 innerHTML
// 永远对不上，于是就变成每秒重绘一遍。
function dtMdInto(node, raw) {
  if (!node) return;
  const src = String(raw || "");
  if (node._mdSrc === src) return;
  node._mdSrc = src;
  mdAsync(node, src, (html, clean) => {
    if (!node.isConnected) return;         // 节点被重铺换掉了
    if (node._mdSrc !== src) return;       // 这期间源又变了
    const text = String(clean == null ? src : clean);
    // 超长正文的 <pre> 降级由 mdAsync 里的闸给出（见 01-md-core.js），
    // 这里拿到的 html 已经是最终形态，不再自己判一次长度。
    const h = text ? (html || "…") : "";
    if (node._mdHtml === h) return;
    node._mdHtml = h;
    node.innerHTML = h;
    // 生成途中也能点路径：不然非得等这一轮结束、重铺历史之后才行
    if (text.length < 60000) dtLinkify(node, DT.chat.ws);
  });
}

// 消息里「能点开文件的路径」有两套认法，两套都在 01-md-core.js 里定义
// （`DT_FILE_RE` 给纯文本节点、`FILE_PATH_RE` 给正文/行内码）—— 规则刻意不同，
// 理由写在那边的注释里。这里只负责把文本节点里的路径换成 `.dt-file` 元素。

/** 把一段消息里的文件路径变成可点元素。 */
function dtLinkify(root, ws) {
  if (!root) return;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const node of nodes) {
    const s = node.nodeValue || "";
    if (s.length < 5) continue;
    const parent = node.parentNode;
    if (!parent || parent.tagName === "A"
        || (parent.classList && parent.classList.contains("dt-file"))) continue;
    DT_FILE_RE.lastIndex = 0;
    let frag = null, last = 0, m;
    while ((m = DT_FILE_RE.exec(s))) {
      const prev = m.index > 0 ? s[m.index - 1] : "";
      // 跳过 URL 尾巴（http://x/a.md）和已经带盘符的重复匹配
      if (prev === ":" || prev === "/" || prev === "\\") continue;
      if (!frag) frag = document.createDocumentFragment();
      if (m.index > last) frag.appendChild(document.createTextNode(s.slice(last, m.index)));
      // 必须在这里把路径存成常量：`m` 是循环变量，循环一结束它就被
      // 重新赋值成 null（exec 返回 null），闭包里再读就是
      // "Cannot read properties of null (reading '0')"。
      const hit = m[0];
      const a = document.createElement("span");
      a.className = "dt-file";
      a.textContent = hit;
      a.title = "在主窗口编辑器打开";
      a.addEventListener("click", (ev) => {
        ev.stopPropagation();
        dtOpenInMain(hit, ws);
      });
      frag.appendChild(a);
      last = m.index + m[0].length;
    }
    if (frag) {
      if (last < s.length) frag.appendChild(document.createTextNode(s.slice(last)));
      parent.replaceChild(frag, node);
    }
  }
}

//: 发起过的「打开文件」请求：id -> 超时定时器。等主窗口回执用。
const DT_OPEN_WAITS = new Map();
let _dtOpenSeq = 0;

//: 发起过的「在文件树里定位」请求：id -> 回调。和上面那份分开 ——
//: 一个等的是 open-file-ack，一个等的是 reveal-tree-ack，混在一起会把
//: 别人的回执当成自己的。
const DT_REVEAL_WAITS = new Map();
let _dtRevealSeq = 0;

/**
 * 在**主窗口**的编辑器里打开一个文件。
 *
 * 任务台窗口里编辑器是藏着的（CSS 隐藏），在这儿调 openInEditor 只会打开在
 * 一个看不见的容器里。所以走广播让主窗口去开 —— 那才是用户看代码的地方。
 *
 * 两个要点：
 * 1. **先把主窗口提到前台**。任务台是主窗口 window.open 出来的，`opener`
 *    就是它；从用户点击的手势里调 `opener.focus()` 是浏览器允许的，
 *    比让主窗口自己在广播回调里 focus 自己可靠得多。
 * 2. **等回执再报结果**。以前发完广播就无条件弹「已在主窗口打开」，
 *    主窗口其实没开 / 文件不存在时用户只能看到一句假的成功提示。
 */
function dtOpenInMain(path, ws) {
  // 先给一句反馈：点下去到底有没有触发，全靠这一句判断。
  // （没有它就只能看到"什么都没发生"，分不清是没点到还是主窗口没接住。）
  if (typeof toast === "function") toast("正在请主窗口打开 " + baseName(path) + " …");
  if (typeof rtLog === "function") rtLog("board.open", "请主窗口打开", { path: path, ws: ws });
  try {
    if (window.opener && !window.opener.closed) window.opener.focus();
  } catch (e) { /* 跨源/已关闭：忽略，广播照样能到 */ }

  if (typeof BOARD_CH === "undefined" || !BOARD_CH) {
    toast("主窗口没连上，打不开文件", true);
    return;
  }
  const id = "of" + (++_dtOpenSeq);
  const timer = setTimeout(() => {
    DT_OPEN_WAITS.delete(id);
    toast("主窗口没有响应 —— 它多半已经被关掉了", true);
  }, 1500);
  DT_OPEN_WAITS.set(id, timer);
  try {
    BOARD_CH.postMessage({
      type: "open-file", id, path,
      ws: ws || DT.chat.ws || S.workspace || "",
    });
  } catch (e) {
    clearTimeout(timer);
    DT_OPEN_WAITS.delete(id);
    toast("打不开：" + e.message, true);
  }
}

/** 右栏两块详情区二选一（会话 / 终端）。 */
function boardPane(kind) {
  const chat = $("bdChat"), term = $("bdTerm");
  if (chat) chat.classList.toggle("hidden", kind !== "chat");
  if (term) term.classList.toggle("hidden", kind !== "term");
}

//: 任务台窗口的引用。有它才能"已开着就只聚焦" —— 直接 window.open 同一个
//: name 会**重新加载**那个窗口，正在看的会话和刚加进去的附件全丢。
let BOARD_WIN = null;
//: 任务台窗口是否活着。主窗口一刷新 BOARD_WIN 就没了，光靠引用判断会以为
//: 没开过、又去 window.open 一次 —— 表现出来就是"按钮只有打开，点几次开几次"。
//: 所以再加一条心跳：任务台启动/应答时报 hello/pong，关掉时报 bye。
let BOARD_ALIVE = false;

function boardIsOpen() {
  return BOARD_ALIVE || !!(BOARD_WIN && !BOARD_WIN.closed);
}

/**
 * 问一声任务台还在不在（等 pong）。
 *
 * 为什么需要：bye 广播可能没送到（窗口被强杀、浏览器直接关掉上下文），
 * 那样按钮会一直亮着，点"关闭"发出去的 board-close 也没人接 —— 看起来就是
 * "按钮卡死了"。点击时先探一次，超时没回应就当它已经没了。
 *
 * 超时 2000ms（原 600ms）：任务台在跑任务时每秒重铺日志 + 每秒 /api/chat/live，
 * 事件循环被占住 600ms 以上是常态。600ms 会把「正忙」误判成「已关」，
 * 而迟到的 pong 又立刻把状态翻回来 —— 一次抖动应用两次 DOM，表现出来就是
 * 主界面会话栏「展开又马上隐藏」。（详见 md/任务台开着时会话栏闪烁.md）
 */
function boardPing(ms) {
  return new Promise((resolve) => {
    if (typeof BOARD_CH === "undefined" || !BOARD_CH) { resolve(false); return; }
    let done = false;
    const finish = (v) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      try { BOARD_CH.removeEventListener("message", onMsg); } catch (e) { /* 忽略 */ }
      resolve(v);
    };
    const timer = setTimeout(() => finish(false), ms || 2000);
    const onMsg = (e) => {
      const d = e.data || {};
      if (d.type === "board-pong") finish(true);
    };
    try {
      BOARD_CH.addEventListener("message", onMsg);
      BOARD_CH.postMessage({ type: "board-ping" });
    } catch (e) {
      finish(false);
    }
  });
}

/** 新开一个独立窗口跑任务台（已开着就复用并聚焦）。返回是否拿到了窗口。 */
function boardOpenDetached() {
  if (BOARD_WIN && !BOARD_WIN.closed) {
    try { BOARD_WIN.focus(); return true; } catch (e) { BOARD_WIN = null; }
  }
  if (BOARD_ALIVE) {
    // 窗口是"上次页面"开的：没有引用，让那边自己 focus
    if (BOARD_CH) { try { BOARD_CH.postMessage({ type: "board-focus" }); } catch (e) { /* 忽略 */ } }
    return true;
  }
  const url = location.pathname + "?detached=board";
  const w = window.open(url, "board-detached",
                        "width=1280,height=860,menubar=no,toolbar=no");
  if (!w) {
    toast("浏览器拦住了弹窗 —— 允许本站弹出窗口后再点一次", true);
    return false;
  }
  BOARD_WIN = w;
  BOARD_ALIVE = true;
  _boardDeadByPing = false;      // 新开的窗口，跟旧的判死结论无关
  try { w.focus(); } catch (e) { /* 跨窗口受限，忽略 */ }
  boardSyncButton(true);      // 顶栏按钮亮 + 会话栏立即让位（用户刚点的，别等去抖）
  return true;
}

/**
 * 状态同步的总入口：顶栏按钮亮不亮，以及**主界面会话栏显不显示**。
 *
 * 规则：任务台开着（`boardIsOpen()`）→ 主界面右侧会话面板整块让位
 * （`#chatPanel` + 拖动条 `#resizeChat`），关掉立即回来。内嵌态（`DT.on`，
 * 主界面会话区本身就是任务台）**同样按这条走**：内嵌的 `#board` 就在这一栏里，
 * 一起藏 —— 此时用户看的是独立任务台窗口，主界面这一栏留着只是重复一份。
 *
 * 判据每次点 TASKS 开关都重跑一遍（`boardSyncButton` 连点就调），
 * 不是只在启动首帧那次 `board-ping` 之后判一次。
 *
 * **会话栏的显隐默认去抖 600ms**：判活偶尔会抖一下（ping 超时 → 判死；
 * 紧接着迟到的 pong 到 → 又判活），抖一次就白藏白显一次，还要连带
 * boardAfterClose 整块重画会话。
 *
 * `now = true` 表示「确定结论」：bye 广播、窗口引用显示 closed、用户点按钮。
 * 这类信号不会抖，必须立即应用 —— 否则用户点关任务台，会话栏还要愣 600ms
 * 才回来。顶栏按钮本身永远不去抖，它闪一下不刺眼，点击要即时反馈。
 */
let _chatApplied = null;   // 会话栏上一次真正应用的显隐（null = 首帧还没应用过）
let _chatTimer = 0;        // 去抖定时器
//: 上一次「任务台没了」的结论是不是 ping 超时判出来的（而不是 bye / closed 这种确定信号）。
//: 只用来决定「复活」要不要去抖：ping 判死可能误判，迟到的 pong 立刻把会话栏
//: 藏回去就是用户看到的「会话栏展开马上又隐藏」。确定信号判死的才立即应用。
let _boardDeadByPing = false;

function applyChatHidden(on) {
  if (dtOn()) return;                 // 独立任务台窗口里没有主界面这套布局
  if (_chatApplied === on) return;    // 状态没变，别白改一次 DOM
  _chatApplied = on;
  const chat = $("chatPanel");
  const rz = $("resizeChat");
  if (chat) chat.classList.toggle("hidden", on);
  if (rz) rz.classList.toggle("hidden", on);
}

function boardSyncButton(now) {
  if (dtOn()) return;              // 任务台窗口里没有主界面那套布局
  const on = boardIsOpen();
  const b = $("boardBtn");
  if (b) {
    b.classList.toggle("on", on);
    b.title = on
      ? "关闭 TASKS（工作空间任务台）"
      : "打开 TASKS（工作空间任务台，新窗口）：所有工作区的会话和终端";
  }
  // 首帧 / 确定结论：立即应用（首帧不限的话启动时会话栏会先显再藏，白闪一下）
  if (_chatApplied === null || now) {
    if (_chatTimer) { clearTimeout(_chatTimer); _chatTimer = 0; }
    applyChatHidden(on);
    return;
  }
  // 已应用值没变 → 顺手取消挂起的定时器（抖动期间又回到原值）
  if (on === _chatApplied) {
    if (_chatTimer) { clearTimeout(_chatTimer); _chatTimer = 0; }
    return;
  }
  if (_chatTimer) return;          // 已经挂着了，等它到点
  _chatTimer = setTimeout(() => {
    _chatTimer = 0;
    applyChatHidden(boardIsOpen());   // 到点再取一次：这 600ms 内可能又变回去了
  }, 600);
}

//: 上一次已经「按任务台最后位置切过标签」的是哪个会话。
//: 关闭信号可能来两次（bye 广播 + 窗口引用 closed），只应用一次 ——
//: 否则用户关完任务台手动切走标签，迟到的那个信号又把他拽回去。
let _boardLastApplied = "";

/** 任务台关掉之后：主界面会话栏回来了，把那边聊出来的内容重新拉一遍。 */
async function boardAfterClose() {
  if (dtOn()) return;
  try {
    const r = await api("/api/workspace");
    S.sessions = (r && r.sessions) || S.sessions;
  } catch (e) { /* 拉不到就沿用旧的 */ }
  if (typeof loadCurrentSession === "function") {
    try { await loadCurrentSession(); } catch (e) { /* 忽略 */ }
  }
  // 关窗口那一刻就去问「后端还有谁在跑」：任务台里那一轮没了连接，但**还在跑**。
  // 不在这儿叫一次，主界面要等自己那 15 秒一轮的状态同步才发现，中间这段时间
  // 用户的观感就是"关掉任务台，任务没了"。叫醒之后 30-chat.js 的接续轮询
  // （liveMirrorTick）会把这个会话正在写的正文铺出来（见那边的注释）。
  if (typeof syncActiveSessions === "function") syncActiveSessions();
  // 任务台可能新建 / 删除了会话：标签栏的条数和标题都过期了。
  // 以前不重画，关掉任务台后标签还停在旧状态 —— 那边刚新建的会话要等下次
  // 切工作区才冒出来，看着像"我建的会话丢了"。
  if (typeof renderTabBar === "function") renderTabBar();
  // 回到任务台最后那个会话，但**只在同一个工作区里回**：
  // 任务台是跨工作区的，用户在 B 空间聊完关掉它，不该把主界面从 A 拽到 B。
  const last = (typeof boardLastGet === "function") ? boardLastGet() : null;
  if (!last || (last.ws || "") !== (S.workspace || "")) return;
  const meta = (S.sessions || []).find((s) => s.id === last.sid);
  if (!meta) return;              // 那个会话被删了 / 不属于这个空间：别硬开
  const marked = (last.ws || "") + "|" + last.sid;
  if (_boardLastApplied === marked) return;
  _boardLastApplied = marked;
  if (typeof ensureTab !== "function" || typeof switchTab !== "function") return;
  // 走 ensureTab 而不是重造面板：这个会话可能已经开着（比如上次就是在它上面
  // 关的任务台），那就只切过去，历史不重拉、正在跑的流也不断。
  const t = ensureTab(last.sid, meta.title ? (meta.title + " · " + meta.messages + " 条") : "", S.workspace);
  if (!t || t.hidden) return;
  // ensureTab 新建的标签默认 lazy（只显示一句「点右键加载」的占位）。
  // 不在这儿补一次，用户在任务台聊完关掉它，回到主界面看到的是一句提示，
  // 而不是刚才那些对话 —— "两个窗口一样"就落空了。
  if (!t.rendered && typeof loadHistoryNow === "function") loadHistoryNow(t);
  if (S.activeSid === t.key) return;
  // switchTab 见 prev === 目标 会直接 return，面板显示状态就不生效 —— 先清空
  S.activeSid = "";
  switchTab(t.key);
}

/**
 * 任务台点了消息里的文件路径：在主窗口编辑器里打开（见 dtOpenInMain）。
 *
 * 消息里给的多数是相对路径（`temp\md\x.md`），按会话所属工作区补全 —— 补全规则统一在
 * `absAgainst`（`80-editor.js`），它认得远程工作区的 `ssh://` origin 和 POSIX 远端的分隔符。
 * **别在这里自己拼**：早先这里用 `base + "\\"`，对 Linux 远端拼出来的
 * `/work/bsp/demo_p_v\md\x.md` 服务器上不存在；而且以 `/` 开头的服务器绝对路径被原样
 * 放行、丢了 origin，后端当成本机路径 → 「文件不存在」，表现是点了完全没反应。
 */
async function boardOpenFile(path, ws, id) {
  if (dtOn()) return;
  let ok = false;
  let err = "";
  let p = String(path || "").trim();
  try {
    if (!p) throw new Error("路径为空");
    if (typeof absAgainst === "function") {
      p = absAgainst(p, ws || S.workspace);
    } else if (!/^[A-Za-z]:[\\/]/.test(p) && p.charAt(0) !== "/") {
      // 兜底：80-editor.js 没加载到时（插件/独立窗口的加载顺序）退回旧逻辑，
      // 至少相对路径还能拼对。远程工作区在这种情况下仍然开不了，属已知退化。
      const base = String(ws || S.workspace || "").replace(/[\\/]+$/, "");
      if (base) p = base + "\\" + p.replace(/^[\\/]+/, "");
    }
    // 会话可能在**别的工作区**里 —— 任务台是跨工作区的。主窗口要是还停在
    // 另一个项目上，文件虽然能用绝对路径打开，但左侧树、.ai/ 上下文、插件
    // 面板全都是那个项目的，等于"开了个文件，环境还是错的"。
    // 所以先把这个工作区选中，再谈打开。
    if (ws && dtWsKey(ws) !== dtWsKey(S.workspace)
        && typeof applyWorkspace === "function") {
      try {
        // 切走前把编辑器状态写进**旧**工作区。不用额外等它：applyWorkspace
        // 里已经把这一条和 /api/workspace 并发发出去了（见 20-workspace.js），
        // 这里再 await 一次只会白等一趟往返。脏文件仍然要在这里存 ——
        // 那是"改到一半的内容",不能靠状态快照。
        for (let i = 0; i < EDITORS.length; i++) {
          if (!EDITORS[i].dirty) continue;
          switchEditor(i);
          await doSave();
        }
        await applyWorkspace(ws, { quiet: true });   // quiet：别弹"已切到 xxx"
      } catch (e) {
        // 切不过去也继续往下走：绝对路径照样能开，只是周边视图对不上
        if (typeof rtLog === "function") {
          rtLog("board.open", "切工作区失败", { ws: ws, err: String((e && e.message) || e) });
        }
      }
    }
    // 先把主窗口提到前台：任务台窗口通常盖在上面，不提上来用户会以为没反应。
    // 这里的 window.focus() 等于空操作（广播回调里没有用户手势），真正管用的
    // 是后端那条 Win32 路径（和「⌂」按钮同一条）。
    // 放在 openInEditor **之前**：大文件加载要好几秒，先切窗口别让用户对着
    // 任务台干等 —— 也避免 openInEditor 抛错时窗口没被提起来。
    try { window.focus(); } catch (e) { /* 浏览器可能不让 */ }
    try {
      const fr = await api("/api/app/focus", {});
      if (typeof rtLog === "function") rtLog("board.open", "focus", fr || {});
    } catch (e) {
      if (typeof rtLog === "function") {
        rtLog("board.open", "focus failed", { err: String((e && e.message) || e) });
      }
    }
    // 主窗口可能正停在 logcat 视图上 —— 编辑器面板那时是藏起来的，
    // 光 expandPanel 不够，得先切回文件视图
    if (typeof switchView === "function") {
      try { switchView("files"); } catch (e) { /* 视图切不过去也不该挡着开文件 */ }
    }
    if (typeof openInEditor !== "function") throw new Error("编辑器还没加载");
    // 留痕：这次排障卡在「只有 client.board.open、没有实际 open 入参」上 ——
    // 光看广播那条分不清是路径没补对，还是后端读不到。把最终入参原样记下来。
    await openInEditor(p, baseName(p));
    ok = true;
    if (typeof rtLog === "function") rtLog("open", "boardOpenFile ok", { path: p });
    // 打开过程本身会让 Chrome 重新分配焦点（渲染、跳行、滚动都会触发），
    // 抢在前面那一次激活经常被它盖掉。等它安静下来再补一次。
    setTimeout(() => {
      Promise.resolve(api("/api/app/focus", {})).catch(() => { /* 忽略 */ });
    }, 400);
  } catch (e) {
    err = (e && e.message) || String(e);
    if (typeof rtLog === "function") rtLog("open", "boardOpenFile failed", { path: p, error: err });
    // 主窗口的 toast 用户可能看不到（被任务台盖着），回执那边也会再提示一次
    toast("打开失败：" + err, true);
  }
  if (typeof BOARD_CH !== "undefined" && BOARD_CH && id) {
    try {
      BOARD_CH.postMessage({ type: "open-file-ack", id, ok, error: err, path: p });
    } catch (e) { /* 忽略 */ }
  }
}

/**
 * 任务台 → 主窗口：在**左侧文件树**里展开并选中一个路径（不打开文件）。
 *
 * 和 boardOpenFile 的区别只有一个：那个是"打开这个文件"，这个是"把树定位到
 * 这个目录"。`.ai/history` 要看的是"里面有哪些 md"，写成打开文件没有意义，
 * 而弹系统资源管理器又会把用户甩出应用（还得自己在别处找回来）。
 *
 * 四步顺序有讲究：
 *   ① 先切工作区 —— 树、`.ai` 都是跟着工作区走的，切晚一步就是在旧的树上找；
 *   ② 打开隐藏文件 —— `.ai` 这类点开头的项默认不在树里（见 toggleTreeHidden）；
 *   ③ 切回「文件」视图并展开左栏 —— 主窗口可能停在 logcat / SVN 上；
 *   ④ 才去展开到那一行。
 */
async function boardRevealInTree(path, ws, id) {
  if (dtOn()) return;
  let ok = false;
  let err = "";
  const p = String(path || "").trim();
  try {
    if (!p) throw new Error("路径为空");
    if (ws && dtWsKey(ws) !== dtWsKey(S.workspace)
        && typeof applyWorkspace === "function") {
      try {
        // 脏文件先落盘（内容优先）；状态快照由 applyWorkspace 内部与
        // /api/workspace 并发写出，这里不再多等一趟（见 20-workspace.js）。
        if (typeof prepareEditorSwitch === "function") {
          try { await prepareEditorSwitch(); } catch (e) { /* 存盘失败也继续切 */ }
        }
        await applyWorkspace(ws, { quiet: true });
      } catch (e) {
        // 切不过去也往下走：路径是绝对路径，树上的根还在就有机会定位到
        if (typeof rtLog === "function") {
          rtLog("board.reveal", "切工作区失败", { ws: ws, err: String((e && e.message) || e) });
        }
      }
    }
    // 提到前台：任务台通常盖在上面，不提上来用户会以为"点了没反应"。
    // 广播回调里 window.focus() 是空操作，真正管用的是后端那条 Win32 路径。
    try { window.focus(); } catch (e) { /* 浏览器可能不让 */ }
    try { await api("/api/app/focus", {}); } catch (e) { /* 提不上来也照样定位 */ }
    if (!S.showHidden) {
      S.showHidden = true;
      if (typeof paintTreeHidden === "function") paintTreeHidden();
      // 记住这个选择：不然下次刷新 `.ai` 又不见了，用户会以为定位坏了
      try { await api("/api/state", { showHidden: true }); } catch (e) { /* 记不住不算事 */ }
    }
    if (typeof switchView === "function") {
      try { switchView("files"); } catch (e) { /* 视图切不过去也不该挡着定位 */ }
    }
    if (typeof expandPanel === "function") expandPanel("files");
    if (typeof treeRevealFile !== "function") throw new Error("文件树还没加载");
    ok = await treeRevealFile(p, true);        // true = 目标是目录
    if (!ok) err = "树里找不到这个目录（不在工作区内，或已经被删了）";
  } catch (e) {
    err = (e && e.message) || String(e);
  }
  if (typeof BOARD_CH !== "undefined" && BOARD_CH && id) {
    try {
      BOARD_CH.postMessage({ type: "reveal-tree-ack", id, ok, error: err, path: p });
    } catch (e) { /* 忽略 */ }
  }
}

/**
 * 按钮的开关语义：开着就关，关着就开。
 *
 * 关之前先问一句，但**只拦终端命令**：任务台窗口一关，它里面正在跑的命令会
 * 随着连接断开被后端杀掉（`_client_gone`），这不是"最小化"—— 窗口没了就没
 * 人可以按 Ctrl+C。
 *
 * 聊天那一轮**不受影响**：连接断开不等于取消（见 web_agent.py 里
 * `should_cancel` 的注释 —— 断连只是不再往这条死连接写事件，后端照旧跑完
 * 并写进会话）。所以这里不再把两者合起来数、也不再说「会把它们中断」：
 * 那句话让用户以为关窗口会把聊天弄丢，实际上那一轮一直在跑，主界面接到
 * 状态之后会接着显示（`boardAfterClose` + 主界面的接续轮询
 * `liveMirrorTick`，见 30-chat.js）。
 *
 * 「开着但在后台」怎么办：点击仍然是关（用户明确要的语义），另有一条
 * `boardRaiseDetached()` 挂在右键 / 长按上，只把窗口提到前台不动状态。
 */
async function boardToggleDetached() {
  if (dtOn()) return;                     // 任务台窗口自己：按钮是隐藏的
  // 有心跳但没引用（主窗口刷新过）：先探一次，别把按钮卡在"已开"上
  if (BOARD_ALIVE && !(BOARD_WIN && !BOARD_WIN.closed)) {
    BOARD_ALIVE = await boardPing(2000);
    if (!BOARD_ALIVE) _boardDeadByPing = true;   // 这次是 ping 判的，复活时据此去抖
    boardSyncButton(true);      // 用户点的按钮：不管结论如何都立即反映
  }
  if (boardIsOpen()) {
    // 终端任务和聊天轮次**分开数**，因为它们的结局不一样：
    //   · 终端命令跑在这个窗口的连接上，断了就被杀 —— 必须拦一下；
    //   · 聊天那一轮后端会自己跑完并落盘（见函数注释），关窗口没有损失，
    //     拿它去弹确认框只会让人以为"关掉就白跑了"。
    let termBusy = 0;
    try {
      const j = await api("/api/term/jobs");
      termBusy = ((j && j.jobs) || []).filter((x) => x.running).length;
    } catch (e) { /* 查不到就当没有 */ }
    let chatBusy = 0;
    try {
      const a = await api("/api/chat/active");
      chatBusy = ((a && a.active) || []).length;
    } catch (e) { /* 同上 */ }
    if (termBusy && !confirm("还有 " + termBusy + " 个终端命令在跑，关闭任务台会把它们中断。确定关闭？")) {
      return;
    }
    // 只有聊天在跑：不拦，说清楚"关掉也不影响"就放行。
    // 为什么不再弹确认框：它拦的不是损失，而是一件本来就能随便做的事。
    if (!termBusy && chatBusy && typeof toast === "function") {
      toast("还有 " + chatBusy + " 个会话在后台生成，关掉不影响；主界面会接着显示");
    }
    // 有引用就自己关；刷新过没引用就让那边（收到 board-close）自己关
    if (BOARD_WIN && !BOARD_WIN.closed) {
      try { BOARD_WIN.close(); } catch (e) { /* 已经关了 */ }
    }
    if (BOARD_CH) { try { BOARD_CH.postMessage({ type: "board-close" }); } catch (e) { /* 忽略 */ } }
    BOARD_WIN = null;
    BOARD_ALIVE = false;
    _boardDeadByPing = false;   // 用户主动关的，是确定信号
    boardSyncButton(true);  // 主界面会话栏立刻回来（确定关闭，不去抖）
    boardAfterClose();      // 任务台里聊出来的内容拉一遍
    return;
  }
  boardOpenDetached();
  boardSyncButton(true);
}

/**
 * 只把任务台窗口提到前台，不改变开关状态（主界面顶栏按钮的右键 / 长按）。
 *
 * 为什么不直接用 BOARD_WIN.focus()：Chrome 会拒绝对"用户当前没在操作的
 * 窗口"抢前台 —— 调用成功、窗口纹丝不动，表现就是点了没反应。真正生效的
 * 是后端那条 Win32 路径（_activate_app_window(board=True)），它借前台窗口
 * 的输入队列资格去 SetForegroundWindow。
 *
 * 任务台没开着就什么都不做：这个入口的语义是"把已经在跑的拉到眼前"，
 * 不是"顺手开一个"（开窗口是左键点击的事）。
 */
async function boardRaiseDetached() {
  if (dtOn()) return;                  // 任务台窗口里没有这个按钮
  // 有心跳没引用（主窗口刷新过）：先探一次，别对着一扇已经关掉的窗较劲
  if (BOARD_ALIVE && !(BOARD_WIN && !BOARD_WIN.closed)) {
    BOARD_ALIVE = await boardPing(2000);
    if (!BOARD_ALIVE) _boardDeadByPing = true;   // 这次是 ping 判的，复活时据此去抖
    boardSyncButton(true);      // 用户点的按钮：不管结论如何都立即反映
  }
  if (!boardIsOpen()) {
    toast("任务台没开着 —— 左键点一下可以打开它");
    return;
  }
  // 先试同源那两条：任务台能自己 focus 的时候最快，也不会闪
  if (BOARD_WIN && !BOARD_WIN.closed) {
    try { BOARD_WIN.focus(); } catch (e) { /* 跨窗口受限，忽略 */ }
  }
  if (BOARD_CH) {
    try { BOARD_CH.postMessage({ type: "board-focus" }); } catch (e) { /* 忽略 */ }
  }
  // 兜底（通常也是唯一真正管用的）：后端 Win32 提窗口
  let ok = false;
  try {
    const r = await api("/api/app/focus", { board: true });
    ok = !!(r && r.ok);
  } catch (e) {
    ok = false;
  }
  if (!ok) toast("任务台在后台，请点一下任务栏", true);
}

/**
 * 顶栏按钮的三种点法。
 *
 * · 左键（点击）→ 开关：开着就关，关着就开（boardToggleDetached）
 * · 右键         → 只提到前台，不动状态
 * · 长按 550ms   → 同右键（触屏 / 触控板没有右键可用）
 *
 * 长按要在 550ms 内没抬手才算；抬起前先 cancel，避免"长按完又触发一次
 * click 顺手把窗口关了"——那是最难受的失败模式。
 */
function boardBindButton() {
  const b = $("boardBtn");
  if (!b || b.dataset.bound === "1") return;
  b.dataset.bound = "1";
  b.addEventListener("click", (e) => {
    // 长按后紧跟的那次 click 要吞掉（e.detail 判断不了，用标记位）
    if (b.dataset.longpressed === "1") {
      b.dataset.longpressed = "";
      return;
    }
    boardToggleDetached();
  });
  b.addEventListener("contextmenu", (e) => {
    e.preventDefault();
    boardRaiseDetached();
  });
  let timer = null;
  const cancel = () => {
    if (timer) { clearInterval(timer); timer = null; }
    b.dataset.longpressed = "";
  };
  b.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;        // 右键走 contextmenu
    cancel();
    const t0 = Date.now();
    timer = setInterval(() => {
      if (Date.now() - t0 >= 550) {
        cancel();
        b.dataset.longpressed = "1";   // 吃掉随后的 click
        boardRaiseDetached();
      }
    }, 60);
  });
  b.addEventListener("pointerup", cancel);
  b.addEventListener("pointerleave", cancel);
  b.addEventListener("pointercancel", cancel);
}

// 不能在这里直接调：本文件在 90-tools.js 之前加载，按钮的回调链会读到
// 那时还没初始化的 TERM_JOB（let 声明），加载期就是一个 TDZ ReferenceError。
// 挪到 DOM 就绪之后，那时 90-tools.js 已经执行完。
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boardBindButton, { once: true });
} else {
  // 页面已经就绪（只有脚本被动态注入时才走这里），挪一个宏任务，
  // 让排在后面的 90-tools.js 先执行完再绑。
  setTimeout(boardBindButton, 0);
}

// 主窗口这边兼听心跳：任务台启动 / 应答 ping 就认为它活着，关掉时报 bye。
// 这条通路不依赖窗口引用，所以主窗口刷新之后按钮状态照样是准的。
if (typeof BOARD_CH !== "undefined" && BOARD_CH && !dtOn()) {
  BOARD_CH.onmessage = (e) => {
    const d = e.data || {};
    if (d.type === "board-hello" || d.type === "board-pong") {
      // 从「ping 判死」翻回活着 = 复活，交给去抖：单次超时不代表真关了，
      // 立刻把会话栏藏回去就是用户看到的「展开马上隐藏」。
      // 其余情况（启动后的首个 hello/pong、重复 pong、bye 之后重开）都立即应用，
      // 否则刷新后会话栏会先显示、再等 600ms 才消失，也像闪一下。
      const revive = !BOARD_ALIVE && _boardDeadByPing;
      _boardDeadByPing = false;
      BOARD_ALIVE = true;
      boardSyncButton(!revive);
    } else if (d.type === "board-bye") {
      BOARD_ALIVE = false;
      BOARD_WIN = null;
      _boardDeadByPing = false;
      boardSyncButton(true);      // 会话栏跟着回来（确定关闭，不去抖）
      boardAfterClose();          // 任务台那边聊的新内容拉一遍
    } else if (d.type === "open-file") {
      // 任务台点了消息里的文件路径 → 在本窗口编辑器打开，并回执成败
      boardOpenFile(d.path, d.ws, d.id);
    } else if (d.type === "reveal-tree") {
      // 任务台点了「md 目录」→ 在本窗口文件树里定位那个目录（不打开文件）
      boardRevealInTree(d.path, d.ws, d.id);
    } else if (d.type === "model-changed") {
      // 任务台切了模型。模型是**全局**的，本窗口顶栏那个下拉还停在旧值上，
      // 用户会以为没生效。直接改内存状态重画，不重新请求（对面已经请求过了）。
      S.model = d.model || S.model;
      S.endpoint = d.endpoint || "";
      if (typeof renderModels === "function") renderModels();
      if (typeof dtRenderModel === "function") dtRenderModel();
    } else if (d.type === "compact-changed") {
      // 任务台切了档位。档位也是**全局**的，本窗口跟着拨过去（下拉在任务台里）。
      S.compactMode = d.compact_mode || "auto";
      if (typeof dtRenderCompact === "function") dtRenderCompact();
    }
  };
  // 主窗口可能是刷新后加载的：问一声任务台还在不在（在的话它回 pong，
  // boardSyncButton 会把会话栏让出去）
  try { BOARD_CH.postMessage({ type: "board-ping" }); } catch (e) { /* 忽略 */ }
  boardSyncButton();
}

// 兜底同步：用户直接点任务台的 ✕ / 按 Esc 关掉时，bye 广播可能晚到或没到。
// 有引用时看 closed；没引用（主窗口刷新过）就隔几拍 ping 一次，别让按钮和
// 会话栏一直停在"任务台还开着"的状态。
//
// 判死要**连续 2 次** ping 没回应：任务台在跑任务时每秒重铺日志 + 每秒
// /api/chat/live，单次超时很可能只是它正忙着，不是关了。间隔也从 6 秒放宽到
// 12 秒 —— 正常关闭有 bye 广播，ping 只兜"窗口被强杀、bye 没送到"这一种。
let _boardTick = 0;
let _boardMiss = 0;          // 连续 ping 失败次数
setInterval(() => {
  if (dtOn()) return;
  // 有引用且已经 closed：这是确定关闭（bye 可能没送到），不等去抖、不等 ping
  if (BOARD_WIN && BOARD_WIN.closed) {
    BOARD_WIN = null;
    BOARD_ALIVE = false;
    _boardMiss = 0;
    _boardDeadByPing = false;      // 确定信号，不是误判
    boardSyncButton(true);
    boardAfterClose();
  }
  _boardTick += 1;
  if (BOARD_ALIVE && !BOARD_WIN && _boardTick % 8 === 0) {
    boardPing(2000).then((alive) => {
      if (alive) { _boardMiss = 0; return; }
      _boardMiss += 1;
      if (_boardMiss < 2 || !BOARD_ALIVE) return;
      _boardMiss = 0;
      BOARD_ALIVE = false;
      _boardDeadByPing = true;     // 记下「这次是 ping 判的」，复活时据此去抖
      // 只翻转状态：会话栏的显隐交给 boardSyncButton 去抖 600ms，
      // 迟到 pong 能在去抖窗口内把状态翻回来，不会闪。
      // boardAfterClose() 也**不放这里** —— 误判时它会白重画一次会话
      // （用户看到的就是"会话栏展开"）。确定关闭的三条路径各自调它。
      boardSyncButton();
    });
  }
  boardSyncButton();
}, 1500);
window.addEventListener("focus", () => { if (!dtOn()) boardSyncButton(); });

/**
 * 主窗口的「加入对话」往哪儿走：独立任务台窗口开着就转过去，否则留在本地。
 *
 * 判据的顺序就是优先级，**boardIsOpen 必须排在 DT.on 前面**：
 * - 自己就在任务台窗口里（`dtOn()`）：正常加本地；
 * - 独立任务台窗口开着：用户正看着那个窗口，附件加进本窗口的 S.attachments
 *   他根本看不到（内嵌那份 chip 也画在本窗口里），所以必须转过去。
 *   内嵌态（`DT.on`）同样如此 —— 内嵌只说明主界面自带了一块任务台，
 *   不代表用户在看它；
 * - 都没开：走本地（内嵌态 chip 由 renderAttachments 画进 `#dtAttn`）。
 *
 * 返回 true = 已经转走，调用方（30-chat 的 add*Attachment）不要再本地加。
 */
function boardRouteAttach(item) {
  if (!item) return false;
  if (dtOn()) return false;          // 自己就在任务台窗口里：正常加本地
  // 独立任务台窗口开着 → 用户看的是那个窗口，附件必须转过去
  if (!boardIsOpen()) return false;
  boardSendAttach(item);             // 广播 + 队列兜底（见 00-core.js）
  const opened = boardOpenDetached();   // 已经开着会复用并聚焦
  const label = item.name || (item.path ? baseName(item.path) : "附件");
  // 窗口被拦时不额外报"已加入"：附件已经在队列里，下次开窗口会出现
  if (opened) toast("已加入任务台：" + label);
  return true;
}

/**
 * 一个路径属于哪个工作区（拿已打开会话的 ws 前缀去比，取最长命中的那个根）。
 *
 * 为什么要它：用户从 gu 的文件树右键「添加到对话框」，而任务台里正选着 jv 的
 * 会话 —— 附件确实加进去了，但发出去时模型拿到的是 **jv 的上下文**（工作区记忆、
 * .ai、相对路径的基准全是 jv 的），那些绝对路径对了、周边环境全错。
 * 所以顺着附件把对话切到它自己那个工作区（见 dtAddAttach）。
 */
function dtWsOfPath(path) {
  const p = dtWsKey(path);
  if (!p) return "";
  let best = "";
  for (const r of DT.items || []) {
    if (r.kind !== "chat" || !r.ws) continue;
    const k = dtWsKey(r.ws);
    if (!k) continue;
    if (p === k || p.indexOf(k + "\\") === 0) {
      if (k.length > dtWsKey(best).length) best = r.ws;
    }
  }
  return best;
}

/** 任务台收到附件：去重后塞进本窗口的 S.attachments 并刷新 chip。 */
function dtAddAttach(items) {
  const list = Array.isArray(items) ? items : [items];
  let added = false;
  for (const it of list) {
    if (!it) continue;
    const id = it._id || (it.kind + "|" + (it.path || it.name || ""));
    if (DT.seen.has(id)) continue;
    DT.seen.add(id);
    const copy = Object.assign({}, it);
    delete copy._id;
    S.attachments.push(copy);
    added = true;
  }
  if (!added) return;
  dtRenderAttn();

  // 附件来自别的工作区 → 先把对话切过去（见 dtWsOfPath 的注释）。
  // 优先切到那个工作区的**第一个会话**（列表顺序 = 最近活跃在前）。
  const firstPath = list.map((x) => (x && x.path) || "").find(Boolean) || "";
  const fromWs = dtWsOfPath(firstPath);
  const onChat = DT.key.startsWith("chat|");
  if (fromWs && dtWsKey(DT.chat.ws) !== dtWsKey(fromWs)) {
    const want = DT.items.find((r) => r.kind === "chat"
      && dtWsKey(r.ws) === dtWsKey(fromWs));
    if (want) {
      dtSelect(want).then(() => {
        const ip = $("dtInput");
        if (ip) ip.focus();
      }).catch(() => { /* 切不过去就当没切，附件还在 */ });
      if (typeof toast === "function") {
        toast("已切到「" + wsLabel(fromWs) + "」的会话："
              + (want.name || want.id));
      }
      return;
    }
  }

  // 没选中会话就自动选一个：附件加进来了总得有地方发
  if (!onChat) {
    const first = DT.items.find((r) => r.kind === "chat");
    if (first) dtSelect(first);
  } else {
    const ip = $("dtInput");
    if (ip) ip.focus();
  }
}

/** 把队列里攒着的（窗口没开时加的）一次性取走。 */
function dtTakeAttachAll() {
  const q = boardTakeAttach();
  if (q.length) dtAddAttach(q);
}

// ---- 智能体（模式）----
// 清单来自 /api/modes（见 10-login.js 的 loadAgents），这里只把它画成一个下拉。
// 选择存在 DT.chat.agent，发送时带给后端，后端负责写回会话文件。

// 模式查表（`{id,name,icon}`）已挪到 00-core.js 的 modeOf：主界面标签栏也要在
// 页签上显示模式图标，两边读的是同一份 S.agents，没有理由各查一遍。
function dtModeOf(id) { return modeOf(id); }

function dtRenderAgent() {
  const sel = $("dtAgent");
  if (!sel) return;
  const list = (typeof S !== "undefined" && S.agents) || [];
  if (!list.length) {
    // 没拿到清单就藏起来，别留一个空格子：发送时后端会用会话里的 / 默认模式
    sel.innerHTML = "";
    sel.classList.add("hidden");
    return;
  }
  sel.classList.remove("hidden");
  // 会话里存的优先；老会话（空串）落到默认模式
  const cur = DT.chat.agent
    || (typeof modeDefault === "function" ? modeDefault() : "");
  sel.innerHTML = "";
  for (const m of list) {
    const o = document.createElement("option");
    o.value = m.id;
    o.textContent = (m.icon ? m.icon + " " : "") + m.name;
    o.title = m.desc || "";
    o.selected = (m.id === cur);
    sel.appendChild(o);
  }
  DT.chat.agent = sel.value || cur;
}

// ---- 模型（含自定义网关）----
// 任务台窗口里没有顶栏（见 style.css 的 body.detached-board .topbar），主界面
// 那个 #modelSel 是看不见的，所以这里单独画一个。取值和主界面**完全一致**：
// `端点id::模型名`，默认网关是 `::模型名`（见 10-login.js 的 modelKey）。
// 模型是全局偏好（.ai/ui.json），不跟会话走 —— 两个下拉动的是同一个设置。
function dtRenderModel() {
  const sel = $("dtModel");
  if (!sel) return;
  const eps = (typeof S !== "undefined" && S.endpoints) || [];
  const models = (typeof S !== "undefined" && S.models) || [];
  const curModel = (typeof S !== "undefined" && S.model) || "";
  const curEp = (typeof S !== "undefined" && S.endpoint) || "";
  const cur = (typeof modelKey === "function")
    ? modelKey(curEp, curModel) : (curEp + "::" + curModel);

  sel.innerHTML = "";
  const addGroup = (label, items) => {
    if (!items.length) return;
    const g = document.createElement("optgroup");
    g.label = label;
    for (const it of items) {
      const o = document.createElement("option");
      o.value = it.key;
      o.textContent = it.model;
      if (it.key === cur) o.selected = true;
      g.appendChild(o);
    }
    sel.appendChild(g);
  };
  const std = models.length ? models : (curModel && !curEp ? [curModel] : []);
  addGroup("默认网关", std.map((m) => ({ key: "::" + m, model: m })));
  for (const ep of eps) {
    addGroup(ep.name || ep.id,
      (ep.models || []).map((m) => ({ key: ep.id + "::" + m, model: m })));
  }
  if (!sel.options.length) {
    // 一个都配不出来（配置里 models 空、也没端点）：藏起来，别留个空格子
    sel.classList.add("hidden");
    return;
  }
  sel.classList.remove("hidden");
  // 当前模型不在任何一组里（改过配置、模型被删）：补一个占位项，否则
  // select 会自动选第一项，界面显示的模型和实际在用的悄悄对不上。
  if (!Array.from(sel.options).some((o) => o.value === cur)) {
    const o = document.createElement("option");
    o.value = cur;
    o.textContent = (curModel || "（未配置）") + "（当前）";
    o.selected = true;
    sel.appendChild(o);
  }
}

// 档位下拉的 tooltip：全文只放这一份，选项文字是档位名（被百分比顶掉就分不清
// 选的是哪档，占用百分比改由旁边的压缩按钮显示）。
const DT_COMPACT_TIP = "历史怎么进上下文（全局生效：所有会话、两个窗口共用这一档）"
  + "。自动压缩=旧摘要；用户历史=只带用户说过的话；无历史=一条历史都不带；"
  + "精简=用户说过的话+问过用户的问答条+每轮收尾那条结论；结论历史=精简再加各步交棒的结论";

// 上下文档位（auto / user / none / lite / notes）：**全局**设置，和模型下拉同一个做法
// —— 选了就发请求（20-workspace.js 的 applyCompactMode），服务端只有一份值。
// 这里只负责把当前值画出来，不自己改 S。
function dtRenderCompact() {
  const sel = $("dtCompactMode");
  if (!sel) return;
  const cur = (typeof S !== "undefined" && S.compactMode) || "auto";
  // 认不出的值（手改坏的 ui.json）退回 auto，别让下拉空着
  sel.value = Array.from(sel.options).some((o) => o.value === cur) ? cur : "auto";
  sel.title = DT_COMPACT_TIP;
}

// 思考强度下拉的 tooltip（全文一份，理由同上）。
const DT_EFFORT_TIP = "模型想多久（全局生效：所有会话、两个窗口共用这一档，存 agent_config.json）"
  + "。max=最长（实测思考约 high 的两倍）；高=默认；中/低/最少=思考逐级变短"
  + "（实测高和中几乎一样长，低、最少才明显短）；"
  + "关=连 reasoning_effort 都不发，模型完全不思考（最快，也最容易漏细节）"
  + "。下拉里只显示档位名（格子窄），完整说明就是这一段";

// 思考强度（max / high / medium / low / minimal / off）：**全局**设置，和档位同一个做法
// —— 选了就发请求（20-workspace.js 的 applyEffort，走 /api/config），服务端只有
// 一份值。这里只负责把当前值画出来，不自己改 S。
function dtRenderEffort() {
  const sel = $("dtEffort");
  if (!sel) return;
  const cur = String((typeof S !== "undefined" && S.effort) || "high").toLowerCase();
  // 认不出的值（手改坏的 agent_config.json）退回 high，别让下拉空着
  sel.value = Array.from(sel.options).some((o) => o.value === cur) ? cur : "high";
  sel.title = DT_EFFORT_TIP;
}

// ---------------------------------------------------------------------------
// 任务台聊天输入框的高度：拖动 composer 顶边那条线调整，双击复位，记在
// save.json（dtInputH）。行为对齐终端高度那套（90-tools.js 的 applyTermHeight）。
// ---------------------------------------------------------------------------
let dtInputH = 0;      // 0 = 没拖过 / 复位过，用 CSS 默认（rows=2 的自然高度）
let dtInputBase = 0;   // 两行时的自然高度，当拖动的下限

/**
 * 应用输入框高度。
 * 上下限都夹住：低于两行会把字挤没，高于半个窗口则日志区别想看了
 * （主窗口的 .composer 是反过来压上面那个的，两处互不影响）。
 */
function dtApplyInputH(px) {
  const el = $("dtInput");
  if (!el) return 0;
  const lo = dtInputBase || 34;
  // 上半屏这个上限、以及 dtInputBase，都是**布局像素**（style.height 的域）。
  // innerHeight 是视口 CSS 像素，元素被 zoom 放大后视觉高 = 布局高 × zoom，
  // 所以要视觉上不超半屏，布局上限得除 uiScale()（见 md/拖动条与界面缩放.md）。
  const hi = Math.max(lo, Math.round(window.innerHeight * 0.5 / uiScale()));
  dtInputH = Math.max(lo, Math.min(Math.round(px) || 0, hi));
  el.style.height = dtInputH + "px";
  return dtInputH;
}

function dtBindInputResize() {
  const bar = $("dtInputResize");
  const el = $("dtInput");
  if (!bar || !el) return;
  let startY = 0, startH = 0, dragging = false, moved = false;

  bar.addEventListener("mousedown", (e) => {
    dragging = true;
    moved = false;
    startY = e.clientY;
    // rect 是视觉像素，dtApplyInputH 收的是布局像素 —— 除 uiScale() 才对得上
    startH = el.getBoundingClientRect().height / uiScale();
    bar.classList.add("dragging");
    document.body.style.cursor = "ns-resize";
    document.body.style.userSelect = "none";   // 一路划过去别把整屏文字选蓝
    e.preventDefault();
  });

  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const log = $("dtLog");
    // 贴底判定要在改高度**之前**取：输入框一高、日志区就矮，之后
    // scrollHeight - scrollTop - clientHeight 立刻变成「没贴底」，
    // 再判就永远不跟随了（同款坑见 md/选择题卡片重复绘制滚动.md）。
    const wasBottom = dtNearBottom(log);
    dtApplyInputH(startH + (startY - e.clientY) / uiScale());   // 往上拖 = 变高
    moved = true;
    if (wasBottom && log) {
      log.scrollTop = log.scrollHeight;
      if (typeof dtPaintDown === "function") dtPaintDown();
    }
  });

  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    bar.classList.remove("dragging");
    document.body.style.cursor = "";
    document.body.style.userSelect = "";
    // 点一下没拖：不落盘，免得把上次拖出来的存档顺手清成 0
    if (!moved) return;
    // 拖回两行高度等于「没改」，存 0 让语义和复位一致
    const val = dtInputH === dtInputBase ? 0 : dtInputH;
    api("/api/state", { dtInputH: val }).catch(() => {});
  });

  // 双击复位：去掉内联高度回到 CSS 默认，存档一起清掉
  // （只清内存不清存档的话，下次刷新又弹回拖过的高度，看着像"复位没生效"）
  bar.addEventListener("dblclick", () => {
    el.style.height = "";
    dtInputH = 0;
    api("/api/state", { dtInputH: 0 }).catch(() => {});
    const log = $("dtLog");
    if (log) {
      log.scrollTop = log.scrollHeight;
      if (typeof dtPaintDown === "function") dtPaintDown();
    }
  });
}

// ---------------------------------------------------------------------------
// 右栏骨架：只建一次
// ---------------------------------------------------------------------------
function dtBuild() {
  if (DT.built) return;
  const chat = $("bdChat");
  const term = $("bdTerm");
  if (!chat || !term) return;

  chat.innerHTML = ""
    // 待办清单：和主界面一样**常驻在最新面**（不在滚动容器 dtLog 里），
    // 模型一调 todo 就更新。独立窗口最想看的恰恰是"还剩什么没做"，
    // 塞进日志区跑几轮就滚没了。内容由 dtPaintTodo 画。
    // 待办带：选择题 / 人工作业 / 采集条统一画在这儿（26-pending.js）。
    // 关键是它在 dtLog **外面** —— 以前这些卡都往 dtLog 里插，而 dtLog
    // 是所有会话共用的一块，A 会话的「完成」按钮会落到 B 会话头上。
    // 它还是**浮层**（absolute, top:0）：不占位，直接盖在下面的待办清单 / 进度条
    // 上；默认折成一行，点标题才展开 —— 以前占文档流，把这三块一起往下顶。
    + '<div class="pend-dock hidden" id="dtPendDock"></div>'
    + '<div class="todo-dock hidden" id="dtTodo"></div>'
    // 流程进度条：任务台看不到主界面 SSE 的内部事件，只能靠轮询 /api/chat/live
 // 拿 stage/stages。放在日志区**上方**而不是塞进 dtLog：dtLog 每轮重铺
 // （reset 时 textContent=""），进度条跟着重铺会闪，而且滚走就看不见了。
 + '<div class="dt-stage hidden" id="dtStage"></div>'
 + '<div class="dt-log" id="dtLog"></div>'
    // 思考框的停靠位：思考期间那一块挪到这里，钉在输入框上方不跟日志滚；
    // 思考一结束就归位回这一轮（见 dtPaintChat / 主界面同款）。
 + '<div class="think-dock dt-think-dock hidden" id="dtThinkDock"></div>'
    // 往上翻之后新内容还在下面涨，得给一个明确的"回到底部"入口。
    // 行为对齐 Logcat 工具栏那个 ⇣：在底部时隐藏，翻上去就露出来。
    + '<button class="dt-down hidden" id="dtDown"'
    + ' title="跳到最新（恢复自动跟随）">↓</button>'
    + '<div class="dt-composer">'
    // 拖动条：压在这条 composer 的顶边上（跨满宽、8px 高），往上拖 = 输入框变高。
    // **没给 textarea 开原生 `resize: vertical`** —— 那个手柄画在右下角，正好被
    // 下面 .dt-tools 那行压住，等于看不见；而且终端高度（90-tools.js 的
    // applyTermHeight）也是「自绘条 + 双击复位」，两处行为对齐着用不容易记错。
    + '  <div class="dt-input-resize" id="dtInputResize"'
    + '       title="拖动调整输入框高度（双击复位）"></div>'
    + '  <div class="dt-attn hidden" id="dtAttn"></div>'
    + '  <div class="dt-queue hidden" id="dtQueue"></div>'
    + '  <div class="dt-inputrow">'
    // 左列（.dt-selcol）两行：第一行智能体吃满整列，第二行模型 2/3 | 思考强度 1/3；
    // 这一列再和输入框同一排，宽度与右列等宽（排法见 style.css 的 #bdChat .dt-selcol）。
    // 用下拉而不是胶囊 —— 这一列放不下三个胶囊（主界面用胶囊，见 .modebar）。
    + '    <div class="dt-selcol">'
    + '      <select id="dtAgent" class="dt-agentsel" title="智能体：决定提示词、可用工具和流程。对应文件 src/modes/*.json"></select>'
    // 模型下拉：任务台是独立窗口，`body.detached-board` 把 .topbar 整个藏掉了，
    // 主界面那个 #modelSel 在这里根本看不见 —— 所以这一排要自带一个。
    // 选项按网关分组（默认网关 + 每个自定义端点），value 是 `端点id::模型名`，
    // 切的时候连 base_url 一起换（见 20-workspace.js 的 applyModelKey）。
    + '      <select id="dtModel" class="dt-agentsel" title="模型：全局生效，主界面顶栏那个下拉和它是同一个设置"></select>'
    // 思考强度：和档位一样是**全局**设置，但存在 agent_config.json（配置页那个
    // 文本框改的就是它）：选一次之后所有会话、两个窗口都用这一档。
    // 「关」= 连 reasoning_effort 都不发 —— 实测只有不发才是 0 字思考，
    // 真发 off 上游直接 400（invalid_parameter_value）。
    // 位置：模型右侧、占该行 1/3（排法见 style.css 的 #bdChat .dt-selcol）。
    // 文案只留档位名：格子约 58px，带「思考 」前缀会被截；完整说明见 DT_EFFORT_TIP。
    + '      <select id="dtEffort" class="dt-agentsel" title="">'
    + '        <option value="max">max</option>'
    + '        <option value="high">高</option>'
    + '        <option value="medium">中</option>'
    + '        <option value="low">低</option>'
    + '        <option value="minimal">最少</option>'
    + '        <option value="off">关</option>'
    + '      </select>'
    + '    </div>'
    + '    <textarea id="dtInput" rows="2" placeholder="继续这个会话…（Enter 发送；AI 正在跑时 Enter＝排到这一轮结束后自动发。Shift+Enter 换行；可直接粘贴截图或拖文件进来）"></textarea>'
    + '    <div class="dt-sendcol">'
    + '      <div class="sendcol-top">'
    // 档位下拉（和左边的智能体 / 模型下拉同一个做法）管「这一轮历史怎么进上下文」，
    // 是**全局**设置（存 .ai/ui.json，和模型选择同一套）：选一次之后每个会话、
    // 两个窗口都用这一档。旁边那颗压缩按钮只看当前会话的占用：点=立刻压，
    // 右键=改窗口 / 输出上限。
    + '        <select id="dtCompactMode" class="dt-agentsel dt-compactsel" title="">'
    + '          <option value="auto">自动压缩</option>'
    + '          <option value="user">用户历史</option>'
    + '          <option value="none">无历史</option>'
    + '          <option value="lite">精简</option>'
    + '          <option value="notes">结论历史</option>'
    + '        </select>'
    + '        <button class="tbtn" id="dtCompact" title="">压缩 0%</button>'
    + '      </div>'
    + '      <button class="tbtn" id="dtSend">发送</button>'
    + '    </div>'
    + '  </div>'
    + '  <div class="dt-tools">'
    + '    <button class="dt-ico" id="dtFile" title="加入文件（上传到工作区后引用）">📎</button>'
    + '    <button class="dt-ico" id="dtDir" title="加入目录（只把路径给模型）">📁</button>'
    + '    <span class="dt-tip" id="dtTip">可粘贴截图 / 拖文件到这里</span>'
    + '  </div>'
    + "</div>";

  /* 终端输入是 <textarea rows=1>：粘贴多行时换行保得住（input 的 value 不含换行，
     浏览器会把几行命令压成一条超长单行）。高度交给 autoGrowBox，见 00-core.js。 */
  term.innerHTML = ""
    + '<pre class="dt-out" id="dtOut"></pre>'
    + '<div class="dt-composer">'
    + '  <div class="dt-inputrow">'
    + '    <textarea id="dtCmd" rows="1" spellcheck="false"'
    + '              placeholder="回车执行 · Shift+回车换行 · Tab 补全 · ↑↓ 历史"></textarea>'
    + '    <button class="tbtn" id="dtRun">执行</button>'
    + '  </div>'
    + "</div>";

  $("dtSend").addEventListener("click", () => dtSendChat());
  // 输出区滚动：只在这里算一次「用户是不是贴底」。
  // 每帧现读 out.scrollHeight 会强制同步重排 —— 20 万字符的 pre 一次几十毫秒，
  // 输出快的时候这个成本比画内容本身还高（见 dtTrackBottom / dtPaintPending）。
  $("dtOut").addEventListener("scroll", dtTrackBottom, { passive: true });
  $("dtInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      dtSendChat();
    }
  });
  // 智能体下拉：只改本窗口这一轮的选择，不发请求（下一轮发送时后端落盘）
  const dtAgentSel = $("dtAgent");
  if (dtAgentSel) {
    dtAgentSel.addEventListener("change", () => {
      // 只改本窗口这一轮的选择，不发请求（下一轮发送时后端落盘）
      DT.chat.agent = dtAgentSel.value;
    });
  }
  dtRenderAgent();
  // 模型下拉：切的是**全局**模型（和主界面顶栏同一个设置），所以这里要发请求，
  // 不能像智能体那样只改本窗口状态。实际请求统一走 applyModelKey（20-workspace.js），
  // 两个窗口的 toast / 跨窗口同步才一致。
  dtRenderModel();
  const dtModelSel = $("dtModel");
  if (dtModelSel) {
    dtModelSel.addEventListener("change", async () => {
      if (typeof applyModelKey === "function") await applyModelKey(dtModelSel.value);
    });
  }
  // 档位下拉：和模型一样切的是**全局**设置，所以也要发请求（applyCompactMode，
  // 20-workspace.js）。本窗口不自己改 S —— 请求成功回什么就以什么为准，失败时
  // applyCompactMode 会调 dtRenderCompact 把下拉拨回旧值。
  dtRenderCompact();
  const dtCompactSel = $("dtCompactMode");
  if (dtCompactSel) {
    dtCompactSel.addEventListener("change", async () => {
      if (typeof applyCompactMode === "function") await applyCompactMode(dtCompactSel.value);
    });
  }
  // 思考强度下拉：切的同样是全局设置（存 agent_config.json，走 /api/config）。
  // 失败时 applyEffort 会调 dtRenderEffort 把下拉拨回旧值。
  dtRenderEffort();
  const dtEffortSel = $("dtEffort");
  if (dtEffortSel) {
    dtEffortSel.addEventListener("change", async () => {
      if (typeof applyEffort === "function") await applyEffort(dtEffortSel.value);
    });
  }
  // 压缩按钮：点一下立刻压（不弹 confirm —— 它就贴在发送键上方，按错了看得见，
  // 多一次弹框只是白点一下）。必须带本窗口的 sid/ws，否则后端压的是全局 active
  // 会话，可能是主界面 / 另一个窗口正在跑的那条。右键改上下文窗口 / 输出上限。
  const dtCompactBtn = $("dtCompact");
  if (dtCompactBtn) {
    dtCompactBtn.addEventListener("click", () => {
      if (typeof doCompact === "function") {
        doCompact(DT.chat.sid, DT.chat.ws || S.workspace || "");
      }
    });
    dtCompactBtn.addEventListener("contextmenu", (ev) => {
      ev.preventDefault();
      openContextMenuPos(ev.clientX, ev.clientY);
    });
    // 新铺的按钮先是「压缩 0%」：有已知用量就立刻写回，别让用户看到假 0
    if (S.usage) refreshUsage(S.usage);
  }
  // 「跳到最新」：翻上去看历史时不再被自动拽回（dtPaintChat 的 stick 判断），
  // 这条按钮负责把人送回去并恢复跟随。
  const dtLogEl = $("dtLog");
  const dtDownBtn = $("dtDown");
  if (dtLogEl) dtLogEl.addEventListener("scroll", dtPaintDown);
  if (dtDownBtn) {
    dtDownBtn.addEventListener("click", () => {
      if (dtLogEl) dtLogEl.scrollTop = dtLogEl.scrollHeight;
      dtPaintDown();
      const ip = $("dtInput");
      if (ip) ip.focus();
    });
  }
  $("dtFile").addEventListener("click", () => dtPickFiles());
  // 目录没法用文件选择器（浏览器不给绝对路径），只能手输/粘
  $("dtDir").addEventListener("click", () => {
    const p = prompt("加入目录（只把路径给模型，让它自己按需读）：",
                     S.workspace || DT.chat.ws || "");
    if (!p || !p.trim()) return;
    const path = p.trim();
    if (typeof addDirAttachment === "function") {
      addDirAttachment(path, baseName(path));
      dtRenderAttn();
    }
  });
  // 粘贴截图：和主界面输入框同一套（剪贴板里的图没路径，只能 base64 内联）
  $("dtInput").addEventListener("paste", (e) => dtOnPaste(e));
  // 拖文件进来：上传一份到工作区，再按路径引用
  chat.addEventListener("dragover", (e) => { e.preventDefault(); });
  chat.addEventListener("drop", (e) => {
    e.preventDefault();
    const files = Array.from((e.dataTransfer && e.dataTransfer.files) || []);
    if (files.length) dtUploadFiles(files);
  });

  $("dtRun").addEventListener("click", () => dtRunCmd());
  const dtCmdEl = $("dtCmd");
  // 多行粘贴后跟着长高；不绑这个的话 textarea 停在 rows=1 的高度，几行命令
  // 挤在一条缝里，看得见换行却看不见后半截。
  if (dtCmdEl) dtCmdEl.addEventListener("input", () => autoGrowBox(dtCmdEl));
  dtCmdEl.addEventListener("keydown", (e) => {
    if (e.isComposing) return;                    // 输入法选词中，别抢 Enter
    // 回车执行、Shift+回车换行 —— 和聊天输入框反过来（那边 Enter 发送、
    // Shift+Enter 换行也是这个规矩），终端这边多一条：粘贴多行后要能逐行改。
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      dtRunCmd();
      return;
    }
    // Tab 补全：常驻 shell 没有 TTY，cmd.exe 自己的补全不会触发，只能前端补
    if (e.key === "Tab") { e.preventDefault(); dtComplete(); return; }
    if (e.key === "ArrowUp") { e.preventDefault(); dtHistStep(-1); return; }
    if (e.key === "ArrowDown") { e.preventDefault(); dtHistStep(1); return; }
    if ((e.ctrlKey || e.metaKey) && (e.key === "l" || e.key === "L")) {
      e.preventDefault();
      const out = $("dtOut");
      if (out) out.textContent = "";
      DT.term.sgr = null;
      DT.term.atBottom = true;         // 清屏之后又贴底了，别让旧状态挡住自动跟随
      return;
    }
    // Ctrl+C / Esc 单键直通（nano / vim / less 在前台时的唯一出路）。
    // 只在输入框**为空**时接管：有内容时 Ctrl+C/V 是用户自己的复制粘贴，
    // 有选中文字时更是，抢了就等于把剪贴板弄坏。Esc 同理（有半截命令时
    // 按 Esc 可能是想放弃这一行，先保留浏览器默认，别抢）。
    if (!e.composing) {
      if ((e.ctrlKey || e.metaKey) && !e.shiftKey && (e.key === "c" || e.key === "C")) {
        if (dtCmdEl.selectionStart !== dtCmdEl.selectionEnd) return;
        if (!dtCmdEl.value) {
          e.preventDefault();
          dtRawKey("\x03");
          return;
        }
      }
      if (e.key === "Escape" && !dtCmdEl.value) {
        e.preventDefault();
        dtRawKey("\x1b");
        return;
      }
    }
  });

  // 输入框高度：先量下两行的自然高度当拖动下限，再恢复上次拖出来的值。
  // 顺序不能反 —— dtApplyInputH 拿 dtInputBase 夹下限，先恢复会把下限当成 0；
  // 而 `#dtInput` 只有 dtBuild 跑过才存在，所以这个恢复点只能在这里，不能在
  // 10-login.js 读 save.json 的地方应用（那边只把值登记进 S.dtInputH）。
  // 下限也是布局像素：rect.height 是视觉像素，除回 uiScale() 才和
  // dtApplyInputH 的 style.height 同域（否则 zoom>1 时下限偏大，拖不到两行）。
  dtInputBase = $("dtInput").getBoundingClientRect().height / uiScale();
  const savedInputH = (typeof S !== "undefined" && S.dtInputH) || 0;
  if (savedInputH) dtApplyInputH(savedInputH);
  dtBindInputResize();

  // 「跳到最新」是浮在输入区上方的绝对定位按钮，bottom 以前写死 104px。
  // 输入区高度会变（拖高、附件 chip 行 / 排队行出现或消失），写死迟早压进
  // 输入框里 —— 用 ResizeObserver 把实测高度喂给 #bdChat 上的 CSS 变量
  // （style.css 的 `#bdChat > .dt-down { bottom: calc(var(--dt-cm-h) + 8px) }`）。
  // 选 ResizeObserver 是为了同时覆盖「拖动」和「附件行自己冒出来」两种来源，
  // 否则每个改变高度的调用点都得记着补一次。
  const cm = chat.querySelector(":scope > .dt-composer");
  if (cm && typeof ResizeObserver === "function") {
    const ro = new ResizeObserver(() => {
      chat.style.setProperty("--dt-cm-h", Math.round(cm.getBoundingClientRect().height) + "px");
    });
    ro.observe(cm);
  }

  DT.built = true;
}

// ---- 附件（与主界面共用 S.attachments，但这个窗口有自己的一份） ----
// 渲染本体在 00-core.js 的 paintAttachChips（主界面同理），这里只决定画到
// 哪个容器、移除之后重画哪个。两个窗口的 chip 长得一样，没有第二套样式。
function dtRenderAttn() {
  paintAttachChips($("dtAttn"), S.attachments, (i) => {
    S.attachments.splice(i, 1);
    dtRenderAttn();
  });
}

/** 任务台输入框 Ctrl+V：与主界面同一份粘贴逻辑，只是重画自己那份 chip。 */
function dtOnPaste(e) {
  return pasteImageFiles(e, (dataUrl, name) => addImageAttachment(dataUrl, name))
    .then((n) => { if (n) dtRenderAttn(); });
}

/** 选文件 → 上传到当前会话的工作区 → 按路径加入对话。 */
function dtPickFiles() {
  const inp = document.createElement("input");
  inp.type = "file";
  inp.multiple = true;
  inp.addEventListener("change", () => {
    if (inp.files && inp.files.length) dtUploadFiles(Array.from(inp.files));
  });
  inp.click();
}

/**
 * 选文件 → 上传 → 按路径加入对话。
 *
 * 落点、进度条与主界面是同一套（00-core.js 的 attachFilesToChat）：以前这里是
 * 裸 fetch 到工作区**根目录**，同一个文件在主界面拖进来落在 `.ai/uploads/…`、
 * 在任务台选进来却落在根目录，还看不到进度。
 */
async function dtUploadFiles(files) {
  await attachFilesToChat(files, {
    ws: DT.chat.ws || S.workspace,
    repaint: dtRenderAttn,
  });
}


// ---------------------------------------------------------------------------
// 左栏列表
// ---------------------------------------------------------------------------
/**
 * 任务台左列表要的数据一次拿全（`GET /api/board/state`）。
 *
 * 以前这里是 `1 (ssh/workspace) + 1 (chat/active) + N (每个工作区一个
 * sessions) + 1 (term/jobs)` 个请求：一秒一轮，而服务端是 HTTP/1.0、没有
 * keep-alive，**每轮十几个新 TCP**。跑几个会话之后本机 TIME_WAIT 堆到一千
 * 多（实测 1707 个 TimeWait），界面越用越涩 —— 这就是"任务台好卡"的主因，
 * 不是刷新丢了东西。合并成一个请求之后这层开销基本消失。
 *
 * 兜底：后端还没重启（页面先刷新了）时新路由不存在，这时退回逐个问 ——
 * 慢，但列表不会变成空的。
 */
async function dtFetchBoardState(trees) {
  try {
    const qs = trees.map((w) => "ws=" + encodeURIComponent(w)).join("&");
    const st = await api("/api/board/state" + (qs ? "?" + qs : ""));
    if (st && st.sessions) return st;
  } catch (e) { /* 老服务端：走下面的兜底 */ }

  const out = { workspaces: trees.slice(), remotes: [], sessions: {},
                active: [], asks: [], jobs: [], now: Date.now() };
  // 远程工作区（ssh://）：会话/记忆存在**本地** .ai/remote/ 下，命令跑在远端。
  // 它们不在文件树列表里，得单独问一次。
  try {
    const r = await api("/api/ssh/workspace");
    out.remotes = ((r && r.workspaces) || []).map((x) => x.ws);
  } catch (e) { /* 拿不到就当没有远程工作区 */ }
  const all = trees.concat(out.remotes.filter((w) => trees.indexOf(w) < 0));
  // 在途会话 / 待答选择题：后端给的是**全局**快照
  try {
    const a = await api("/api/chat/active");
    out.active = (a && a.active) || [];
    out.asks = (a && a.asks) || [];
  } catch (e) { /* 拿不到就当没有在跑的 */ }
  try {
    const j = await api("/api/term/jobs");
    out.jobs = (j && j.jobs) || [];
  } catch (e) { /* 同上 */ }
  const lists = await Promise.all(all.map((ws) =>
    api("/api/sessions", undefined, { ws })
      .then((r) => ({ ws, r }))
      .catch(() => ({ ws, r: null }))));
  for (const { ws, r } of lists) {
    if (!r) continue;
    out.sessions[ws] = r.sessions || [];
  }
  return out;
}

/**
 * 毫秒时间戳 → 「刚刚 / n 分钟前 / n 小时前 / n 天前 / n 个月前」。
 *
 * 只给行 title（悬停提示）用，不参与渲染，也就不需要每拍刷新；
 * 0（不知道什么时候）返回空串，调用方据此决定加不加这一行 —— 列表里
 * 有些行确实没有时间（老服务端不给 updated），别显示「56 年前」。
 */
function dtAgo(ms) {
  const t = Number(ms || 0);
  if (!t) return "";
  const d = Date.now() - t;
  if (d < 60000) return "刚刚";          // 含"时间戳在未来"（时钟回拨）
  const m = Math.floor(d / 60000);
  if (m < 60) return m + " 分钟前";
  const h = Math.floor(m / 60);
  if (h < 24) return h + " 小时前";
  const day = Math.floor(h / 24);
  if (day < 30) return day + " 天前";
  return Math.floor(day / 30) + " 个月前";
}

/**
 * 左列表的行序：**只有用户点过发送才会动**。
 *
 * 以前这里有两个额外的信号 —— 「正在跑的行置顶」和「按最后活动时间排」，
 * 结果就是用户什么都没做，列表自己在跳：模型回复结束、工具轮跑完（都会刷新
 * 后端的 updated）、终端跑一条命令，全都是一次重排。用户明确要的规则只有
 * 一条：**点发送那一刻记录时间，其它任何动作都不许改顺序**。
 *
 * 规则从强到弱：
 *   ① 会话在终端之前 —— 终端不是"对话"，完全不参与排序；
 *   ② 会话按「用户最后一次发送时刻」降序（数据见 dtLoadItems）；
 *   ③ 全等时按原下标兜底。现代引擎的 sort 本身是稳定的，这里显式写出来是
 *      为了"顺序确定"不依赖引擎实现 —— 这份数据每秒重排一次，等值行哪怕
 *      只偶尔换位，看上去也是列表在抖。
 * 组（工作区）之间的顺序另算，见 dtGroupScores（同一条规则）。
 */
function dtSortItems(items) {
  return items.map((r, i) => ({ r: r, i: i })).sort((a, b) => {
    const x = a.r, y = b.r;
    const kx = x.kind === "chat" ? 0 : 1, ky = y.kind === "chat" ? 0 : 1;
    if (kx !== ky) return kx - ky;
    const ux = Number(x.updated || 0), uy = Number(y.updated || 0);
    if (ux !== uy) return uy - ux;
    return a.i - b.i;
  }).map((x) => x.r);
}

async function dtLoadItems() {
  const trees = (S.trees && S.trees.length) ? S.trees.slice() : [S.workspace].filter(Boolean);
  const st = await dtFetchBoardState(trees);
  DT.remotes = (st.remotes || []).slice();
  // 工作区「最近用过」的基线（毫秒）：后端持久化在会话索引里，单调不减。
  // 没有它就只能用「组内会话 updated 的最大值」现算 —— 删掉一个会话整组就
  // 往下沉，看起来像"删会话把项目移到后面去了"。后端给的是秒，这里统一换毫秒。
  //
  // ★ 名字是 seenAt，不能叫 DT.seen：DT.seen 是**附件去重的 Set**
  //   （见 :118 / dtAddAttach）。上一版把基线也写成 DT.seen，这里一执行就
  //   把 Set 换成普通对象，之后往对话里加文件会抛 "DT.seen.has is not a function"。
  const seenSec = st.seen || {};
  DT.seenAt = {};
  for (const w in seenSec) DT.seenAt[w] = Math.round(Number(seenSec[w] || 0) * 1000);
  const all = trees.concat(DT.remotes.filter((w) => trees.indexOf(w) < 0));
  const items = [];
  // 被「关闭会话」关掉的：不进 items（列表里看不到），但留在 closedItems 里，
  // 给「历史会话」弹窗当第二张表。会话文件一个字节都没动。
  const closedMap = boardClosedGet();
  const closedItems = [];

  // 在途会话：按 (ws|sid) 索引，给列表标「运行中 + 耗时」
  // 待答的选择题：同样按 (ws|sid) 索引，给那一行标「!」
  // ★ 待答项必须是**全局**的（后端给的是全部会话的快照）。只问当前会话的话，
  //   用户坐在 gu 里就永远看不到 web 那边在等他答题 —— 那一轮只能等到超时。
  const active = {};
  const asks = {};
  for (const x of (st.active || [])) {
    active[dtWsKey(x.ws) + "|" + x.sid] = x;
  }
  for (const q of (st.asks || [])) {
    // ws 为空的老服务端 / 映射缺失：跳过，别把标记标到别的项目头上
    // （理由同 syncActiveSessions：sid 按工作区各自编号，猜不得）
    if (!q || !q.sid || !q.ws) continue;
    asks[dtWsKey(q.ws) + "|" + q.sid] = q;
  }

  for (const ws of all) {
    // 拿不到（老服务端没返回这个工作区 / 路径刚被删）就当这个工作区没会话，
    // 不影响别的组
    for (const s of (st.sessions[ws] || [])) {
      const k = dtWsKey(ws) + "|" + s.id;
      const act = active[k];
      // 名字与统计文案走公共判据（00-core.js sessMeta）：主界面标签栏、会话弹窗、
      // 这里三处同一份。任务台这份数据来自 `list_meta(lite=True)` —— 不算 tokens
      // （逐字符估算几十毫秒，每秒一次会跟生成线程抢 GIL），但 `cache_ratio` 是
      // 累计字段、lite 也照样带，所以这里的统计文案与主界面只差 tk 那一截
      const meta = sessMeta({
        id: s.id, title: s.title, messages: s.messages, cacheRatio: s.cache_ratio,
      });
      if (closedMap[(ws || "") + "|" + s.id]) {
        closedItems.push({
          kind: "chat", ws: ws || "", id: s.id,
          name: meta.name, note: meta.count,
          running: !!act, ask: !!asks[k],
          updated: Math.round(Number(s.sent || 0) * 1000),
        });
        continue;
      }
      items.push({
        kind: "chat", ws: ws || "", id: s.id,
        name: meta.name,
        note: meta.count,
        // 会话级的模式 id（空 = 默认模式）。后端 list_meta 给 lite 模式也带这个
        // 字段，所以任务台那一份数据里就有，不用另外问一次 /api/session。
        agent: s.agent || "",
        running: !!act,
        t0: act ? (Date.now() - Math.round((act.secs || 0) * 1000)) : 0,
        // 这一行里模型正在等我答题（可能是**别的**工作区的会话）
        ask: !!asks[k],
        // 排序时刻（毫秒）= **用户最后一次点发送**的时刻。后端 `list_meta`
        // 的 `sent` 只在 user 那条 append 时推进，模型回复 / 工具轮 / 会话被
        // 打开都不会动它 —— 这样列表就不会在用户没说话时自己换位置。
        // 从没发送过的空会话得 0，自然沉到组内最后。
        updated: Math.round(Number(s.sent || 0) * 1000),
      });
    }
  }

  for (const t of (st.jobs || [])) {
    // 常驻 shell 的进程一直活着（running 恒 true），要看 busy：此刻有没有
    // 命令在跑。**一次性命令反过来** —— 只认 running：老服务端的 busy 在
    // 命令结束后没复位，一律优先 busy 的话，列表里会永远挂着一个
    // 「运行中 xx 秒」、点停止也没反应。
    const busy = t.shell
      ? ((t.busy === undefined) ? !!t.running : !!t.busy)
      : !!t.running;
    items.push({
      kind: "term", ws: t.ws || "", id: t.id,
      // 常驻终端不是"一条命令"，别把内部名 shell 亮给用户
      name: t.shell ? "终端（常驻）" : (t.cmd || t.id),
      note: t.cwd ? baseName(t.cwd) : "",
      // 一次性命令的原文（右键「重新运行」直接重跑它）
      cmd: t.cmd || "",
      cwd: t.cwd || "",
      // 常驻终端最后跑过的那条命令（服务端记的），右键「重新运行」用
      shell: !!t.shell,
      lastCmd: t.last_cmd || "",
      running: busy,
      t0: busy ? t.t0 : 0,
      code: t.code,
      // 终端**不进排序**：显式给 0，dtSortItems / dtGroupScores 都把它当
      // "没有排序时刻"。跑命令、常驻终端的活动一律不许挪动列表 —— 用户定的
      // 规则是"只有点发送才更新排序"，终端不是发送。t0/t1 仍然照旧落盘，
      // 「运行中 xx 秒」照旧显示（那是行内的，不是排序）。
      updated: 0,
    });
  }

  DT.items = items;
  DT.closedItems = closedItems;
  //: 已知的全部工作区（本地 + 远程）。列表按 items 分组渲染，但**分组头不能
  //: 只由 items 推导** —— 一个工作区把会话全删光之后就一条 item 都没有，
  //: 组头跟着消失，右键都没地方点（见 dtPaintList 的 keys）。
  DT.workspaces = all;
  dtPaintList();
}

/**
 * 工作区分组的排序打分（越大越靠前）。
 *
 * 和行序同一条规则：**只有用户点发送才推进**。组的分数取组内会话里最大的
 * 「用户最后发送时刻」；「正在跑」不再给 Infinity —— 那会让回复开始/结束
 * 的瞬间整组跳到最前，用户手上的列表就换了位置。
 * 终端行一律不计分（updated 恒 0）：跑命令不是"用过这个项目说话"。
 * 空组（刚加的、会话被删光的）没有行可分，就纯用基线。
 *
 * 基线为什么必须是**单独一份、只增不减**的值：
 *   · seenAt  —— 后端持久化在会话索引里（SessionStore.seen，按 sent 推进），
 *               删会话不会让它变小，刷新 / 重启后仍然在；
 *   · wsSeen  —— 本页内存里见过的最大值，后端还没落盘时先顶住，顺带接住
 *               "把最新的会话删掉后组内最大值回退"那种情况。
 * 只靠组内最大值的话，删掉最新那个会话 = 整组往下沉，看起来就像"删会话
 * 把项目移到后面去了" —— 而用户删会话只是在收拾列表。
 *
 * 抽成纯函数是为了能测：dtPaintList 要 DOM，这段逻辑不该跟着 DOM 走。
 * `wsSeen` 会被就地更新（调用方传 DT.wsSeen）。
 */
function dtGroupScores(keys, groups, seen, wsSeen) {
  const score = new Map();
  for (const [ws, rs] of groups) {
    let s = 0;
    for (const r of rs) {
      // 只认会话的「用户最后发送时刻」；终端行（updated=0）直接跳过，
      // 也不看 running —— 跑不跑都不该让组挪位置。
      if (r.kind !== "chat") continue;
      const u = Number(r.updated || 0);
      if (u > s) s = u;
    }
    score.set(ws, s);
  }
  // wsSeen 只记非 0 的真实时刻：0 记进去等于"见过一个时间点 0"，
  // 后面和真正的时间取 max 没有影响，但会让空组看起来"有分数"。
  for (const ws of keys) {
    let s = score.has(ws) ? score.get(ws) : 0;
    const base = Math.max(Number(seen[ws] || 0), Number(wsSeen[ws] || 0));
    if (base > s) s = base;
    if (s > 0) wsSeen[ws] = s;
    score.set(ws, s);
  }
  return score;
}

function dtPaintList() {
  const box = $("bdList");
  if (!box) return;
  // 排序放在算签名**之前**：签名是按 rows 的顺序拼出来的，排完再拼，
  // 顺序一变签名就跟着变。反过来先算签名再排序的话，重排后签名相同
  // → 直接 return，列表根本不重画 —— 等于白改。
  const rows = dtSortItems(DT.items);

  const groups = new Map();
  for (const r of rows) {
    const ws = r.ws || "";
    if (!groups.has(ws)) groups.set(ws, []);
    groups.get(ws).push(r);
  }
  // 组的顺序：**最近用过的组在前**，打分规则见 dtGroupScores。空组
  // （刚加的、会话被删光的）靠基线留在原位，不会沉到最后。
  // 同分按路径排保证稳定；未归属（ws 为空串）永远最后 —— 它不是一个真实
  // 目录，排哪儿都像 bug。
  const keys = Array.from(new Set([
    ...groups.keys(),
    // 工作区即使**一条会话/终端都没有**也要出组头。否则把某个项目的会话
    // 删光之后，整组连同组头一起消失 —— 界面上就像"这个空间没了"，
    // 右键也找不到落脚点（只能重启才回来）。本地和远程一视同仁。
    ...(DT.workspaces || []),
    ...(DT.remotes || []),
  ]));
  DT.wsSeen = DT.wsSeen || {};
  const score = dtGroupScores(keys, groups, DT.seenAt || {}, DT.wsSeen);
  keys.sort((a, b) => {
    if (!a) return 1;
    if (!b) return -1;
    const sa = score.get(a) || 0, sb = score.get(b) || 0;
    // 分数都是有限的毫秒时刻（没有 Infinity 分支了，见 dtGroupScores）；
    // 同分按路径排，顺序才稳定。
    if (sa !== sb) return sb - sa;
    return a.localeCompare(b);
  });

  // 签名里**带上工作区清单**：空工作区（一条会话都没有）也要出组头，
  // 只按行算签名的话，新增一个空空间 / 删光最后一个会话时不会重画，
  // 组头就永远不出现（"这个空间没了"）。
  // 签名里带上 ask 位：待答题状态变了（问了 / 答了 / 超时）也要重画，
  // 否则「!」只能等下一次别的变化撞上来才出现。
  // 签名里带上 agent：切了模式（emoji 变了）得跟着重画，不然图标停在上一个模式。
  // 模式值以会话文件为准，所以真正变化发生在"发送之后"的下一次轮询。
  // 签名里带上 keys：组的位置也是显示状态，rows 只反映组内顺序 ——
  // 空组挪位、两个组互换时 rows 一模一样，只看 rows 会漏掉这次重画。
  const sig = rows.map((r) => [r.kind, r.ws, r.id, r.name,
    r.running ? 1 : 0, r.ask ? 1 : 0, r.agent || ""].join("~")).join("|")
    + "#" + (DT.workspaces || []).join(",")
    + "#" + (DT.remotes || []).join(",")
    + "#" + keys.join(",");
  DT.nodes = DT.nodes || new Map();

  if (sig !== DT.sig) {
    DT.sig = sig;
    DT.nodes = new Map();
    box.textContent = "";

    if (!keys.length) {
      const e = document.createElement("div");
      e.className = "bd-empty";
      e.textContent = "还没有会话或终端任务。\n"
        + "在主窗口里开会话、跑命令，这里会自动出现。\n"
        + "也可以用上面的 ＋ 先加一个工作区（本地目录 / 远程 SSH）。";
      const btns = document.createElement("div");
      btns.className = "bd-empty-btns";
      const add = document.createElement("button");
      add.className = "tbtn mini";
      add.textContent = "＋ 添加工作区";
      add.addEventListener("click", (ev) => {
        ev.stopPropagation();
        dtAddMenu(ev.currentTarget);
      });
      btns.appendChild(add);
      e.appendChild(btns);
      box.appendChild(e);
    }

    for (const ws of keys) {
      const head = document.createElement("div");
      head.className = "bd-group-head";
      const nm = document.createElement("span");
      nm.className = "nm";
      nm.textContent = ws ? wsLabel(ws) : "未归属";
      nm.title = ws || "";
      head.appendChild(nm);
      box.appendChild(head);

      const rows = groups.get(ws) || [];
      if (!rows.length) {
        // 空工作区（多半是刚加的远程空间）：给一行入口，不然这儿什么都没有
        const add = document.createElement("div");
        add.className = "bd-item bd-item-add";
        add.textContent = "＋ 新建会话";
        add.title = "在 " + (ws || "当前工作区") + " 新建一个会话（右键可新建终端）";
        // 带上归属字段：右键菜单靠 dataset.ws 判断"对哪个工作区操作"，
        // 空组里只有这一行，没有它右键就只能落到当前活动根上。
        add.dataset.kind = "ws";
        add.dataset.id = "";
        add.dataset.ws = ws || "";
        add.addEventListener("click", () => dtNewSession(ws));
        box.appendChild(add);
        continue;
      }
      for (const r of rows) {
        const key = dtKey(r.kind, r.ws, r.id);
        const it = document.createElement("div");
        it.className = "bd-item" + (r.running ? " run" : "") + (key === DT.key ? " on" : "");
        it.title = (r.kind === "chat" ? "会话" : "终端") + (r.note ? "\n" + r.note : "");
        if (r.kind === "chat") {
          const mo = dtModeOf(r.agent);
          if (mo.name) it.title += "\n模式：" + mo.icon + " " + mo.name;
          // 悬停才显示：列表行里不放时间（会挤掉名字），但"为什么这行排在这"
          // 得能查 —— 排序依据是**用户最后发送时刻**，用户找不到时间就会以为
          // 排错了。
          const ago = dtAgo(r.updated);
          if (ago) it.title += "\n最后发送：" + ago;
        }
        // 右键菜单靠这三个字段判断"对谁操作"
        it.dataset.kind = r.kind;
        it.dataset.id = r.id;
        it.dataset.ws = r.ws || "";

        // 「!」= 这个会话里模型在等我答题。放在 💬 之前（行首），一眼就能看出
        // 该点哪一行 —— 用户可能正坐在**别的**会话里，不标出来他就只能干等到超时。
        if (r.ask) {
          const ask = document.createElement("span");
          ask.className = "bd-ask";
          ask.textContent = "!";
          ask.title = "模型在等你答题，点进这个会话去选";
          it.appendChild(ask);
        }

        const ico = document.createElement("span");
        ico.className = "bd-ico";
        if (r.kind === "chat") {
          // 会话行画**模式**图标（⚡自由 / 💬聊天 / 🧭标准 / 🎨设计 / ∞永久 …），
          // 一眼就能看出这个会话在什么模式下跑。终端行还是 🖥。
          const mo = dtModeOf(r.agent);
          ico.className = "bd-ico bd-mode";
          ico.textContent = mo.icon || "💬";
          ico.title = mo.name || "";
        } else {
          ico.textContent = "🖥";
        }
        it.appendChild(ico);

        const nmEl = document.createElement("span");
        nmEl.className = "bd-name";
        nmEl.textContent = r.name;
        it.appendChild(nmEl);

        const tm = document.createElement("span");
        tm.className = "bd-time";
        it.appendChild(tm);

        // 正在跑的任务：最右边给个停止键，不用先点进去再找标题栏那个
        if (r.running) {
          const st = document.createElement("button");
          st.className = "bd-stop";
          st.textContent = "■";
          st.title = "停止这个" + (r.kind === "chat" ? "会话的生成" : "命令");
          st.addEventListener("click", (ev) => {
            ev.stopPropagation();       // 别顺带把这一项选中
            dtStopItem(r);
          });
          it.appendChild(st);
        }

        it.addEventListener("click", () => dtSelect(r));
        box.appendChild(it);
        DT.nodes.set(key, { el: it, timeEl: tm });
      }
    }
  }

  for (const r of rows) {
    const n = DT.nodes.get(dtKey(r.kind, r.ws, r.id));
    if (!n) continue;
    const txt = r.running ? fmtDur(Date.now() - (r.t0 || Date.now())) : "";
    // 值没变就别写：给 textContent 赋值会换掉一个 CharacterData 子节点、
    // 让这一行布局失效。空闲时全列表都是空串，以前每秒对每一行都写一遍，
    // 等于每秒把整个左列表做一次无效的 DOM 改动。
    if (n.timeEl._last === txt) continue;
    n.timeEl._last = txt;
    n.timeEl.textContent = txt;
  }
}

function dtMark() {
  if (!DT.nodes) return;
  for (const [k, n] of DT.nodes) n.el.classList.toggle("on", k === DT.key);
}

// ---------------------------------------------------------------------------
// 右键菜单：新增工作区 / 会话 / 终端
//
// 复用主界面那个 #ctx 浮层（样式、点外面关闭都是现成的）。hideCtx 来自
// 40-tree.js，比本文件后加载，但只在点击时才调用，那时早就就绪了。
// ---------------------------------------------------------------------------
function dtMenu(x, y, items) {
  const menu = $("ctx");
  if (!menu) return;
  menu.innerHTML = "";
  for (const it of items) {
    if (it.sep) {
      menu.appendChild(Object.assign(document.createElement("div"), { className: "sep" }));
      continue;
    }
    // 标题行：主界面标签右键要有「这个菜单是谁的」，任务台按项右键则不需要。
    if (it.title) {
      const h = document.createElement("div");
      h.className = "title";
      h.textContent = it.title;
      menu.appendChild(h);
      continue;
    }
    const b = document.createElement("button");
    b.textContent = it.label;
    if (it.danger) b.style.color = "var(--danger)";
    b.addEventListener("click", (ev) => { ev.stopPropagation(); hideCtx(); it.fn(); });
    menu.appendChild(b);
  }
  menu.classList.remove("hidden");
  const r = menu.getBoundingClientRect();
  menu.style.left = Math.min(x, window.innerWidth - r.width - 8) + "px";
  menu.style.top = Math.min(y, window.innerHeight - r.height - 8) + "px";
}

/** 添加一个工作区（只加进列表，不切走当前这个）。 */
function dtAddWorkspace() {
  if (typeof pickDirectory !== "function") {
    toast("当前版本没有目录选择器", true);
    return;
  }
  pickDirectory({
    title: "添加工作区",
    hint: "加进来之后它的会话和终端任务就会出现在左边列表里。",
    label: "加进来",
    start: S.workspace || "",
    onPick: async (path) => {
      try {
        await api("/api/workspace/add", { path });
        const r = await api("/api/workspace");
        S.trees = (r && r.trees) || S.trees;
        S.labels = (r && r.labels) || S.labels || {};
        S.workspace = (r && r.workspace) || S.workspace;
      } catch (e) {
        toast("添加失败：" + e.message, true);
      }
      DT.sig = "";
      await dtLoadItems();
    },
  });
}

/** 在指定工作区新建会话并选中它。 */
async function dtNewSession(ws) {
  ws = ws || "";
  if (!ws) { toast("先右键某个工作区组头，再新建", true); return; }
  try {
    // ws 同时放 body 和 query：后端 /api/sessions/new 走 _resolver(query)，
    // 只认 query 里的 ws —— 只放 body 会被当成"没带"，建到活动根上去。
    const r = await api("/api/sessions/new", { ws }, { ws });
    DT.sig = "";
    await dtLoadItems();
    const gotWs = (r && r.ws) || ws;
    // 优先按 (ws, id) 找；路径写法不一致时退回只按 id 找，别让人以为没建出来
    let item = DT.items.find((x) => dtKey(x.kind, x.ws, x.id) === dtKey("chat", gotWs, r.id));
    if (!item) item = DT.items.find((x) => x.kind === "chat" && x.id === r.id);
    if (item) await dtSelect(item);
    else { DT.key = dtKey("chat", gotWs, r.id); dtMark(); boardPane("chat"); }
    // 后端真把它建到别处了就说清楚，别让人对着列表猜
    if (gotWs && ws && gotWs.toLowerCase() !== ws.toLowerCase()) {
      toast("会话建在 " + wsLabel(gotWs) + "（" + gotWs + "）", true);
    }
  } catch (e) {
    toast("新建会话失败：" + e.message, true);
  }
}

/**
 * 停止列表里某一项（会话的一轮生成 / 终端的一条命令）。
 *
 * 走的是后端那两条明路：/api/chat/stop 立停止标记（不看网络）、
 * /api/term/kill 停终端。后者分两种：一次性命令置停止位（run_command 的
 * stop_when 读到就杀进程树）；常驻 shell 则整棵树 taskkill（管道模式没法
 * 给它送 Ctrl+C），所以那条终端会消失、下一条命令自动开新的。
 * 都不依赖发起连接还活着，所以任务台这边点得动主窗口那边跑的东西。
 */
async function dtStopItem(item) {
  if (!item || !item.running) return;
  // 留痕：本机反复出现过「我没点停止却显示已停止」，事后查 runtime.log 只能
  // 看到 chat.stop 收到了，分不清是主界面按钮、队列「立即发送」还是这张卡片
  // 发的。src 固定写 board，对不上时间线时至少知道是哪条路。
  if (typeof rtLog === "function") {
    rtLog("board.stop.ask", "", { sid: item.id, kind: item.kind, ws: item.ws });
  }
  try {
    if (item.kind === "chat") {
      // ws 同时放 body 和 query：后端 _req_ws 读 body、_resolver 读 query，
      // 两条路对不上时它就会把请求认成"没说是哪个工作区"，进而按 sid 后缀
      // 去别的会话里兜底（停 A 停成 B）。与 dtNewSession 的写法保持一致。
      const r = await api("/api/chat/stop", { sid: item.id, ws: item.ws },
                          { ws: item.ws });
      // 后端会把「这一轮到底在不在跑」如实带回来（_INFLIGHT 里有没有这个
      // 会话）。以前不管 busy 真假都报「已请求停止」，用户点完界面毫无变化，
      // 分不清是"根本没找到那一轮"还是"正在中断、再等等"。
      if (r && r.busy === false) {
        toast("没找到正在跑的那一轮（可能已经结束）", true);
      } else {
        toast("已请求停止，正在中断当前工具…");
      }
    } else {
      const r = await api("/api/term/kill", { job: item.id });
      // 常驻终端是**整棵树被杀掉**（cmd.exe 里的命令没法单独中断），
      // 所以这条 terminal 本身没了 —— 本地状态要跟着清，否则下一条命令
      // 会被写进一条已经死掉的 shell（表现就是"点发送没反应"）。
      if (r && r.shell) {
        if (DT.term.job === item.id) {
          dtStopTail();             // 这条终端没了，常驻流也该断
          DT.term.job = "";
          DT.term.off = 0;
          DT.term.running = false;
          DT.term.prevCwd = "";
        }
        toast("已停止，终端已重启（cd / 环境变量会丢）");
      } else {
        toast("已请求停止");
      }
    }
  } catch (e) {
    toast("停止失败：" + e.message, true);
  }
  DT.sig = "";
  await dtLoadItems();
  dtHead();
}

/**
 * 把一条终端从列表里摘掉（右键「关闭终端 / 从列表移除」）。
 *
 * 常驻终端由后端连进程树一起 taskkill；一次性命令只置停止位后摘记录 ——
 * 直接杀进程会让 run_command 那边的退出码和收尾全错（见 _handle_term_drop）。
 */
async function dtDropTerm(item) {
  if (!item) return;
  try {
    const r = await api("/api/term/drop", { job: item.id });
    // 正开着的就是这一条：本地引用必须一起清，否则下一条命令会写进一个
    // 已经不在的 shell（表现就是"点发送没反应"）。
    if (DT.term.job === item.id) {
      dtStopTail();               // 这条终端没了，常驻流也该断
      DT.term.job = "";
      DT.term.off = 0;
      DT.term.running = false;
      DT.term.prevCwd = "";
      const out = $("dtOut");
      if (out) out.textContent = "";
      DT.term.sgr = null;
      DT.term.atBottom = true;
    }
    // 选中项没了：清掉 DT.key，dtHead 会退回「终端 · 新命令」那一屏，
    // 面板不切走 —— 用户多半是想在这儿接着敲下一条命令
    if (DT.key === dtKey("term", item.ws, item.id)) DT.key = "";
    DT.sig = "";
    await dtLoadItems();
    dtHead();
    toast(r && r.stopping ? "已停止并移除" : "已移除");
  } catch (e) {
    toast("移除失败：" + e.message, true);
  }
}

/**
 * 确保有一个常驻 shell 接着用。
 *
 * 任务台终端现在是**一个常驻 cmd.exe**：cd、set、环境变量、连续命令都留在
 * 同一个进程里（以前每条命令新起一个进程，cd 完下一条又回原地）。
 * 输出仍然走 /api/term/tail 轮询，和一次性命令共用同一套增量协议。
 */
async function dtEnsureShell(ws, cwd) {
  // 目标工作区以**当前工作区**为准，`DT.term.ws` 只能垫底 —— 它是上一条 shell
  // 建立时记下的值，切了工作区之后就是陈的；拿它跟自己比永远相等，等于永不重建。
  const targetWs = ws || S.workspace || DT.term.ws || "";
  // 旧 job 属于别的工作区时必须弃用：后端 `_shell_send` 只按 id 在 `_SHELLS` 里
  // 找 shell（web_agent.py:1328），请求上的 `ws` **不参与寻址**。复用旧 job 的
  // 后果是「在远程工作区的终端里敲 adb devices，跑的是本机那条 shell」—— 用户
  // 看到的是本机设备列表，而远程明明接着设备（见 md/独立窗口终端串工作区.md）。
  // 旧 shell **不 kill**：切回那个工作区还能接着用，后端有闲置回收。
  if (DT.term.job && (DT.term.ws || "") !== targetWs) {
    dtStopTail();
    DT.term.job = "";
    DT.term.off = 0;
    DT.term.running = false;
    DT.term.cwd = "";          // 旧 cwd 是别的工作区里的路径，不能带过去
    DT.term.prevCwd = "";
  }
  if (DT.term.job) return DT.term.job;
  const targetCwd = cwd || DT.term.cwd || targetWs;
  try {
    const r = await api("/api/term/shell", { ws: targetWs, cwd: targetCwd });
    DT.term.job = r.id;
    DT.term.ws = targetWs;
    DT.term.cwd = r.cwd || targetCwd;
    DT.term.off = 0;
    // 新 job 一定清掉 gone 那条留下的退避闸，否则「终端没了 → 用户敲下一条命令
    // 开了新 shell」之后，常驻流要干等 30s 不连，第一条命令的输出全看不见。
    DT.term.retryAt = 0;
    // 卡死计时从"刚开出来"算起，别把上一条终端的静默时长带过来。
    DT.term.lastRx = Date.now();
    DT.term.stuck = false;
    // 刚开出来的 shell 是**空闲**的（进程活着 ≠ 有命令在跑）。
    // 写成 true 的话，标题栏一开新终端就显示"运行中 0 秒"、停止键还亮着。
    DT.term.running = false;
    DT.ownJob = "";                 // 输出靠 tail，不走 SSE
    DT.key = dtKey("term", targetWs, r.id);
    await dtLoadItems();
    dtMark();
    dtHead();
    return r.id;
  } catch (e) {
    toast("开终端失败：" + e.message, true);
    return "";
  }
}

/**
 * 添加一个远程工作区（ssh://user@host:port/path）。
 *
 * 会话、记忆、save.json 全部落在**本地** `.ai/remote/<hash>`；远程只负责
 * 跑命令和读写文件 —— 它可能是只读的编译容器，状态散过去换个容器就全丢。
 */
/**
 * 「添加远程 SSH 工作区」对话框。
 *
 * `onAdded(r)` 是可选回调：任务台那边加完要刷新左边的会话/终端列表，
 * 主窗口那边加完要把它塞进顶部标签栏并切过去 —— 同一套表单，两种收尾。
 */
/**
 * 远程路径选择器（**悬浮树**，贴着「浏览…」按钮展开）。
 *
 * 之前是个全屏对话框、点一层进一层：看完子目录回不到兄弟目录，想比较两个
 * 分支就得关掉重开，而且它会把底下的 SSH 表单顶掉。
 *
 * 现在照 Windows 的"选文件夹"来：多层同时可见、点箭头展开、点行选中，
 * 表单还留在旁边。节点是**懒加载**的（展开哪层才请求哪层），所以打开很快。
 *
 * opts: {
 *   conn: {host, port, user, password, key},   // 表单里当前填的，没保存也能连
 *   mode: "dir" | "file",                      // file = 选文件（比如 rg 那个可执行）
 *   start: 起始路径（空 = 登录用户家目录；file 模式下是文件路径，取它所在目录）,
 *   anchor: 定位用的按钮元素,
 *   onPick: (remotePath) => void,
 * }
 */
function pickRemoteTree(opts) {
  const mode = opts.mode === "file" ? "file" : "dir";
  const conn = () => Object.assign({}, opts.conn || {});

  const panel = document.createElement("div");
  panel.className = "card";
  panel.style.cssText = "position:fixed;z-index:90;display:flex;flex-direction:column;"
    + "width:min(430px,92vw);max-height:min(72vh,560px);padding:10px;"
    + "border:1px solid var(--border);box-shadow:0 12px 36px rgba(0,0,0,.45)";

  // ---- 头部：标题 + 关闭 ----
  const head = document.createElement("div");
  head.style.cssText = "display:flex;align-items:center;gap:8px;margin-bottom:8px";
  const title = document.createElement("div");
  title.style.cssText = "flex:1;font-size:13px;font-weight:600";
  title.textContent = opts.title || (mode === "file" ? "选择远程文件" : "选择远程目录");
  const xBtn = document.createElement("button");
  xBtn.className = "tbtn mini";
  xBtn.textContent = "✕";
  xBtn.title = "关闭";
  head.appendChild(title);
  head.appendChild(xBtn);

  // ---- 路径行：可直接粘贴 ----
  const pathRow = document.createElement("div");
  pathRow.style.cssText = "display:flex;gap:6px;margin-bottom:8px";
  const crumb = document.createElement("input");
  crumb.type = "text";
  crumb.className = "crumb";
  crumb.spellcheck = false;
  crumb.autocomplete = "off";
  crumb.placeholder = "远程路径（可粘贴），回车跳过去";
  crumb.style.cssText = "flex:1;min-width:0;box-sizing:border-box;font-size:12px;"
    + "font-family:var(--mono);padding:4px 8px";
  const go = document.createElement("button");
  go.className = "tbtn mini";
  go.textContent = "去";
  pathRow.appendChild(crumb);
  pathRow.appendChild(go);

  // ---- 树 ----
  const tree = document.createElement("div");
  tree.style.cssText = "flex:1;min-height:120px;overflow:auto;"
    + "border:1px solid var(--border);border-radius:6px;padding:3px";

  // ---- 底部 ----
  const foot = document.createElement("div");
  foot.style.cssText = "display:flex;align-items:center;gap:8px;margin-top:8px";
  const pickedEl = document.createElement("span");
  pickedEl.style.cssText = "flex:1;min-width:0;font-size:12px;color:var(--muted);"
    + "overflow:hidden;text-overflow:ellipsis;white-space:nowrap";
  const okBtn = document.createElement("button");
  okBtn.className = "tbtn";
  okBtn.textContent = mode === "file" ? "用这个文件" : "用这个目录";
  foot.appendChild(pickedEl);
  foot.appendChild(okBtn);

  panel.appendChild(head);
  panel.appendChild(pathRow);
  panel.appendChild(tree);
  panel.appendChild(foot);

  // ---- 状态 ----
  const cache = new Map();       // path -> 接口返回（同一个目录只连一次）
  let picked = null;             // 当前选中项 {name, path, is_dir}
  let rootPath = "";             // 树根（当前浏览到的目录）

  const note = (text, color) => {
    const d = document.createElement("div");
    d.style.cssText = "font-size:12px;padding:6px 6px;white-space:pre-wrap"
      + (color ? ";color:" + color : ";color:var(--muted)");
    d.textContent = text;
    return d;
  };

  async function listOf(path) {
    const key = path || "";
    if (cache.has(key)) return cache.get(key);
    const r = await api("/api/ssh/browse",
      Object.assign(conn(), { path: key }), { timeout: 25000 });
    if (!r || r.ok === false) throw new Error((r && r.error) || "打不开");
    cache.set(key, r);
    return r;
  }

  function highlight(path) {
    for (const el of tree.querySelectorAll("[data-p]")) {
      el.style.background = el.getAttribute("data-p") === path
        ? "rgba(127,127,127,.18)" : "";
    }
  }

  function select(item) {
    picked = item;
    crumb.value = item.path;
    pickedEl.textContent = item.path;
    pickedEl.title = item.path;
    // 目录模式下根目录本身也能选（"就用这里"）；文件模式必须点中文件
    okBtn.disabled = item.is_dir && mode === "file";
    okBtn.style.opacity = okBtn.disabled ? "0.45" : "";
    highlight(item.path);
  }

  /** 往 parent 里加一行（目录带展开箭头，展开时懒加载子目录）。 */
  function addNode(parent, item, depth) {
    const row = document.createElement("div");
    row.className = "node";
    row.setAttribute("data-p", item.path);
    row.style.cssText = "display:flex;align-items:center;gap:6px;"
      + "padding:3px 6px 3px " + (6 + depth * 14) + "px;"
      + "cursor:pointer;border-radius:4px;font-size:12px";

    const arrow = document.createElement("span");
    arrow.style.cssText = "width:12px;flex:0 0 12px;text-align:center;"
      + "color:var(--muted)";
    arrow.textContent = item.is_dir ? "▸" : "";
    const ico = document.createElement("span");
    ico.textContent = item.is_dir ? "📁" : "📄";
    const nm = document.createElement("span");
    nm.textContent = item.name;
    nm.style.cssText = "flex:1;min-width:0;overflow:hidden;"
      + "text-overflow:ellipsis;white-space:nowrap";

    row.appendChild(arrow);
    row.appendChild(ico);
    row.appendChild(nm);
    parent.appendChild(row);

    const kids = document.createElement("div");
    kids.style.cssText = "display:none";
    parent.appendChild(kids);

    let open = false;
    let loaded = false;
    async function toggle() {
      if (!item.is_dir) return;
      open = !open;
      arrow.textContent = open ? "▾" : "▸";
      kids.style.display = open ? "block" : "none";
      if (!open || loaded) return;
      loaded = true;
      kids.textContent = "";
      kids.appendChild(note("读取中…"));
      try {
        const r = await listOf(item.path);
        kids.textContent = "";
        const list = (r.entries || []).filter(
          (e) => e.is_dir || mode === "file");
        if (!list.length) {
          kids.appendChild(note("（空）"));
          return;
        }
        for (const en of list) addNode(kids, en, depth + 1);
      } catch (e) {
        kids.textContent = "";
        kids.appendChild(note("打不开：" + (e.message || e),
                             "var(--danger)"));
        loaded = false;
      }
    }

    arrow.addEventListener("click", (ev) => { ev.stopPropagation(); toggle(); });
    row.addEventListener("click", () => {
      select(item);
      // 点目录顺手展开一层，省一次点击（再点箭头可以收起来）
      if (item.is_dir && !open) toggle();
    });
  }

  /** 重新从某个目录开始画树（根目录本身也算"可选"）。 */
  async function renderRoot(path) {
    tree.textContent = "";
    tree.appendChild(note("读取中…"));
    let r;
    try {
      r = await listOf(path || "");
    } catch (e) {
      tree.textContent = "";
      tree.appendChild(note("打不开：" + (e.message || e), "var(--danger)"));
      return;
    }
    rootPath = r.path || "";
    tree.textContent = "";

    if (r.parent) {
      const up = document.createElement("div");
      up.style.cssText = "font-size:12px;padding:3px 6px;cursor:pointer;"
        + "color:var(--muted)";
      up.textContent = "⬆ ..";
      up.addEventListener("click", () => renderRoot(r.parent));
      tree.appendChild(up);
    }
    const list = (r.entries || []).filter((e) => e.is_dir || mode === "file");
    if (!list.length) {
      tree.appendChild(note(mode === "file" ? "这里没有目录或文件" : "这里没有子目录"));
    } else {
      for (const en of list) addNode(tree, en, 0);
    }
    // 根目录默认选中：很多时候点进来就是为了"就用这里"
    select({ name: rootPath || "/", path: rootPath, is_dir: true });
    crumb.value = rootPath;
  }

  // ---- 交互 ----
  function close() {
    panel.remove();
    document.removeEventListener("click", onDoc, true);
    document.removeEventListener("keydown", onKey, true);
    window.removeEventListener("resize", close);
  }
  function onDoc(ev) {
    if (panel.contains(ev.target)) return;
    if (opts.anchor && opts.anchor.contains(ev.target)) return;
    close();
  }
  function onKey(ev) {
    if (ev.key !== "Escape") return;
    // 全局 Esc 会 closeModal()，那会把底下的 SSH 设置窗一起关掉
    ev.stopPropagation();
    close();
  }
  xBtn.addEventListener("click", close);
  go.addEventListener("click", () => renderRoot(cleanPath(crumb.value)));
  crumb.addEventListener("keydown", (ev) => {
    if (ev.key !== "Enter") return;
    ev.preventDefault();
    renderRoot(cleanPath(crumb.value));
  });
  okBtn.addEventListener("click", () => {
    if (!picked) return;
    close();
    if (typeof opts.onPick === "function") opts.onPick(picked.path);
  });

  // 点面板内部不要把点击冒泡到 document —— 有全局的"点空白关弹窗"逻辑，
  // 不拦的话在浮层里点一下就会把底下的 SSH 设置窗一起关掉
  panel.addEventListener("click", (ev) => ev.stopPropagation());

  document.body.appendChild(panel);

  // 定位：贴在按钮右下角；右边/下边放不下就翻到另一侧
  const a = opts.anchor ? opts.anchor.getBoundingClientRect() : null;
  const pr = panel.getBoundingClientRect();
  let left = a ? (a.right - pr.width) : (window.innerWidth - pr.width) / 2;
  let top = a ? (a.bottom + 6) : 100;
  left = Math.max(8, Math.min(left, window.innerWidth - pr.width - 8));
  if (top + pr.height > window.innerHeight - 8) {
    top = a ? Math.max(8, a.top - pr.height - 6) : Math.max(8, window.innerHeight - pr.height - 8);
  }
  panel.style.left = left + "px";
  panel.style.top = top + "px";

  // 延时挂监听：打开它的那次点击还在冒泡，立刻挂会当场把自己关掉
  setTimeout(() => document.addEventListener("click", onDoc, true), 0);
  document.addEventListener("keydown", onKey, true);
  window.addEventListener("resize", close);

  // 起始位置：file 模式下 start 多半是"文件"，取它所在目录当根
  let startPath = String(opts.start || "").trim();
  if (mode === "file" && startPath) {
    startPath = startPath.replace(/\/[^/]*$/, "") || "/";
  }
  renderRoot(startPath);
}

/**
 * 按工作区标识打开远程选择器：连接参数从 /api/ssh/workspace 现查。
 *
 * 右键菜单那条路手上只有 `ssh://…`，没有表单。密码不用带 —— 后端
 * /api/ssh/browse 在密码为空时会回落到已登记的那份（见 _handle_ssh_browse）。
 */
async function pickRemoteTreeForWs(ws, opts) {
  let conn = (opts && opts.conn) || null;
  let o = opts || {};
  if (!conn) {
    try {
      const r = await api("/api/ssh/workspace");
      const hit = ((r && r.workspaces) || []).find((w) => w.ws === ws);
      if (!hit) { toast("找不到这个 SSH 工作区的连接信息", true); return; }
      conn = { host: hit.host, port: hit.port, user: hit.user,
               password: "", key: "" };
      // 起点落在现有 rg 旁边，改的时候不用从家目录一路点下去
      if (!o.start && hit.rg) o = Object.assign({}, o, { start: hit.rg });
    } catch (e) {
      toast("查连接信息失败：" + (e.message || e), true);
      return;
    }
  }
  pickRemoteTree(Object.assign({}, o, { conn }));
}


/**
 * 任务台「＋」→ 加一个**本地**工作区。
 *
 * 刻意不复用 20-workspace.js 的 `addTree`：那个在任务台窗口里还会
 * renderWorkspace / renderWsTabs / loadTree —— 这些 DOM 在独立窗口里被
 * `body.detached-board` 的 CSS 藏着（style.css 的 topbar/panel-*），白跑一遍
 * 还多一次 readdir。这边只要把路径交给 /api/workspace/add，再重画左栏。
 *
 * 也刻意**不**复用 `openWorkspacePicker`：那条的语义是"切换活动根"
 * （onPick 走 activateTree）。而任务是跨工作区总控台，没有"当前工作区"这个
 * 概念（见 dtLoadItems 上面那段注释）—— 在任务台点一下就把主窗口的活动根
 * 改掉，副作用太大。这一点与主工作台刻意不一致，详见
 * md/任务台添加工作区-与主工作台一致.md。
 */
async function dtAddLocal() {
  // 当前在远程工作区时不要把 ssh:// 当起始目录：那是远端路径，
  // 本地目录选择器打不开。退回到"空"，让用户自己粘或从盘符点。
  const start = /^ssh:\/\//i.test(String(S.workspace || "")) ? "" : (S.workspace || "");
  pickDirectory({
    title: "添加本地工作区",
    label: "加进列表",
    start,
    hint: "只加进左栏的工作区列表，**不会**切走主窗口的当前工作区。\n"
        + "路径可以直接粘进上面那个框。",
    onPick: async (p) => {
      try {
        const r = await api("/api/workspace/add", { path: p });
        if (r && r.trees) S.trees = r.trees;
        if (r && r.labels) S.labels = r.labels;
        // 列表签名变了才重铺；不置空的话 dtPaintList 会认为"没变化"而不画
        DT.sig = "";
        await dtLoadItems();
        toast(r && r.already ? "它已经在列表里了" : "已加入工作区：" + baseName(p));
      } catch (e) {
        toast("添加失败：" + (e.message || e), true);
      }
    },
  });
}

/**
 * 任务台「＋」菜单：和主工作台一样两项（本地目录 / 远程 SSH）。
 *
 * 借用文件树那套 `#ctx` 浮层（它在 detached 窗口里没被 CSS 藏掉）。
 * 点按钮时必须 stopPropagation —— document 上挂着 `click -> hideCtx`
 * （40-tree.js 的 `document.addEventListener("click", hideCtx)`），这次
 * 点击继续冒到 document 就会被立刻收起来，表现就是"点 ＋ 没反应"。
 */
function dtAddMenu(anchorEl) {
  const box = document.getElementById("ctx");
  // 老页面没有浮层（或不认识 #ctx）：退化成直接开本地目录那个，别点了没反应
  if (!box) { dtAddLocal(); return; }

  box.innerHTML = "";
  const item = (label, fn) => {
    const b = document.createElement("button");
    b.textContent = label;
    b.addEventListener("click", () => {
      if (typeof hideCtx === "function") hideCtx();
      fn();
    });
    box.appendChild(b);
  };
  item("打开本地目录…", () => dtAddLocal());
  item("添加远程 SSH 工作区…", () => {
    if (typeof dtAddRemoteDialog !== "function") {
      toast("当前版本没有远程工作区功能", true);
      return;
    }
    dtAddRemoteDialog();
  });

  box.classList.remove("hidden");
  const anchor = (anchorEl && anchorEl.getBoundingClientRect)
    ? anchorEl.getBoundingClientRect()
    : { left: 120, bottom: 120 };
  const r = box.getBoundingClientRect();
  box.style.left = Math.min(anchor.left, window.innerWidth - r.width - 8) + "px";
  box.style.top = Math.min(anchor.bottom + 4,
    window.innerHeight - r.height - 8) + "px";
}

async function dtAddRemoteDialog(onAdded, preset) {
  const editing = !!(preset && preset.ws);
  const pre = { host: "", port: 22, user: "", root: "", rg: "" };
  if (editing) {
    // 从标识里拆回来：ssh://user@host:port/path（密码不回显，留空即不改）
    const m = /^ssh:\/\/(?:([^@/]+)@)?([^:/]+)(?::(\d+))?(\/.*)?$/.exec(preset.ws || "");
    if (m) {
      pre.user = m[1] || "";
      pre.host = m[2] || "";
      pre.port = Number(m[3] || 22);
      pre.root = m[4] || "";
    }
    try {
      const r = await api("/api/ssh/workspace");
      const hit = ((r && r.workspaces) || []).find((w) => w.ws === preset.ws);
      if (hit) {
        pre.rg = hit.rg || "";
        pre.root = hit.root || pre.root;
      }
    } catch (e) { /* 老后端没有这个接口：用从标识里拆出来的值 */ }
  }

  const body = document.createElement("div");
  body.style.cssText = "display:flex;flex-direction:column;gap:9px;font-size:13px";

  const tip = document.createElement("div");
  tip.style.cssText = "color:var(--muted);font-size:12px;line-height:1.8;white-space:pre-wrap";
  tip.textContent = "会话和记忆存在本地 .ai/remote/ 下，远程不写任何状态。\n"
    + "命令、文件读写、搜索都通过 SSH 在远端执行。\n"
    + "远程目录留空 = 登录用户的家目录（进去之后再在文件树里往下走）。";
  body.appendChild(tip);

  // key -> <input>。必须自己存引用，不能在点「添加」时现查
  // `body.querySelectorAll("input")` —— 弹窗内容会被 openModal 搬进
  // #modalBody，那边一旦重绘，查出来就是空的，后端直接收到 {} 并回
  // 「缺少 host / user」，表单明明填好了却提交不上去。
  const inputs = {};

  const field = (label, key, value, type, ph, btn) => {
    const row = document.createElement("label");
    row.style.cssText = "display:flex;align-items:center;gap:8px";
    const sp = document.createElement("span");
    sp.textContent = label;
    sp.style.cssText = "flex:0 0 84px;color:var(--muted)";
    const inp = document.createElement("input");
    inp.dataset.key = key;
    inputs[key] = inp;
    inp.type = type || "text";
    inp.value = value == null ? "" : String(value);
    if (ph) inp.placeholder = ph;
    inp.style.cssText = "flex:1;min-width:0;background:var(--bg);"
      + "border:1px solid var(--border);border-radius:6px;padding:5px 8px;"
      + "color:var(--text);font-size:12px;outline:none";
    row.appendChild(sp);
    row.appendChild(inp);
    if (btn) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "tbtn mini";
      b.textContent = btn.label;
      if (btn.title) b.title = btn.title;
      // row 是 <label>：不拦的话点按钮会顺带聚焦输入框、还可能触发默认行为
      b.addEventListener("click", (ev) => { ev.preventDefault(); btn.onClick(ev); });
      row.appendChild(b);
    }
    body.appendChild(row);
    return inp;
  };

  /** 浏览用的连接参数：直接用表单当前填的，还没保存也能连 */
  const connNow = () => ({
    host: inputs.host.value.trim(),
    port: Number(inputs.port.value) || 22,
    user: inputs.user.value.trim(),
    password: inputs.password.value,
    key: "",
  });
  const needConn = () => {
    const c = connNow();
    if (!c.host || !c.user) { toast("先填主机和用户名，才能连上去浏览", true); return null; }
    return c;
  };

  field("主机", "host", pre.host, "text", "example.com");
  field("端口", "port", pre.port || 22, "number");
  field("用户名", "user", pre.user, "text");
  field("密码", "password", "", "password",
        editing ? "留空 = 不改密码" : "留空则用私钥 / 免密");
  field("远程目录", "root", pre.root, "text", "留空 = 家目录；也可点「浏览」挑",
        { label: "浏览…", title: "在服务器上展开树来选目录",
          onClick: (ev) => {
            const c = needConn();
            if (!c) return;
            pickRemoteTree({
              conn: c, mode: "dir", start: inputs.root.value.trim(),
              anchor: ev.currentTarget,
              title: "选择远程目录",
              onPick: (p) => { inputs.root.value = p; },
            });
          } });
  // 每台机器 rg 的位置不一定一样：这里填的是**服务器上**的绝对路径。
  // 留空就让工具自己按 PATH / 常见目录找（见 agent_actions 的 _rmt_find_files）。
  field("ripgrep 路径", "rg", pre.rg, "text",
        "留空自动找；也可点「浏览」挑",
        { label: "浏览…", title: "在服务器上展开树来选 rg 那个文件",
          onClick: (ev) => {
            const c = needConn();
            if (!c) return;
            pickRemoteTree({
              conn: c, mode: "file", start: inputs.rg.value.trim(),
              anchor: ev.currentTarget,
              title: "选择远程 ripgrep",
              onPick: (p) => { inputs.rg.value = p; },
            });
          } });

  const status = document.createElement("div");
  status.style.cssText = "color:var(--muted);font-size:12px;min-height:18px";
  body.appendChild(status);

  const foot = document.createElement("div");
  foot.style.cssText = "display:flex;gap:8px;align-items:center;width:100%";
  const spacer = document.createElement("span");
  spacer.style.cssText = "flex:1";
  const save = document.createElement("button");
  save.className = "tbtn";
  save.textContent = editing ? "保存" : "添加";
  save.addEventListener("click", async () => {
    const payload = {};
    for (const k in inputs) payload[k] = inputs[k].value;
    payload.port = Number(payload.port) || 22;
    // 编辑时把旧标识带上：改完目录 / 端口标识就变了，后端要拿它清掉旧条目，
    // 否则标签栏里会多出一格一模一样的机器。
    payload.old_ws = editing ? preset.ws : "";
    status.style.color = "var(--muted)";
    status.textContent = "连接中…";
    try {
      const r = await api("/api/ssh/workspace", payload, { timeout: 25000 });
      if (!r || r.ok === false) throw new Error((r && r.error) || "添加失败");
      closeModal();
      // r.rg_auto = 后端在「表单没填 ripgrep」时自动探测 / 上传的结果。
      // 只在真发生了事时多说一句，常态下不加噪音。
      const ra = r.rg_auto || {};
      let extra = "";
      if (ra.uploaded) extra = "，已上传内置 ripgrep";
      else if (ra.found) extra = "，已用远端已有的 ripgrep";
      else if (ra.reused) extra = "，复用已上传的 ripgrep";
      else if (ra.error) extra = "；ripgrep 未自动配置：" + ra.error;
      toast((editing ? "已保存 " : "已添加 ") + (r.name || r.ws) + extra,
            !!ra.error);
      if (typeof onAdded === "function") {
        await onAdded(r);
        return;
      }
      DT.sig = "";
      await dtLoadItems();
    } catch (e) {
      // 404 是最常见的一种：代码更新了但服务还是旧的
      const msg = /not found|404/i.test(e.message || "")
        ? "服务还是旧版本 —— 重启一次（start.bat）再试"
        : (e.message || "添加失败");
      status.textContent = "失败：" + msg;
      status.style.color = "var(--danger)";
    }
  });
  foot.appendChild(spacer);
  foot.appendChild(save);

  openModal(editing ? "SSH 设置" : "添加远程工作区（SSH）", body, foot);
}

/** 新建终端 = 开一个常驻 shell，接下来的命令都在这个进程里跑。 */
async function dtNewTerm(ws) {
  boardPane("term");
  dtStopTail();
  DT.term.job = "";
  DT.term.ws = ws || S.workspace || "";
  DT.term.off = 0;
  DT.term.running = false;
  DT.term.cwd = DT.term.ws;
  DT.term.prevCwd = "";
  DT.ownJob = "";
  DT.key = "";
  const out = $("dtOut");
  if (out) out.textContent = "";
  DT.term.sgr = null;
  DT.term.atBottom = true;           // 清屏后输出区又是空的，自动跟随重新生效
  dtMark();
  dtHead();
  await dtEnsureShell(DT.term.ws, DT.term.ws);
  const ip = $("dtCmd");
  if (ip) ip.focus();
}

$("bdList").addEventListener("contextmenu", (e) => {
  e.preventDefault();
  const wsCur = S.workspace || "";
  const itemEl = e.target.closest(".bd-item");
  const headEl = e.target.closest(".bd-group-head");

  // 先定位"右键落在谁身上"：项 → 它自己的工作区；组头 → 那个组；
  // 空白 → 用活动根当默认落脚点
  let ws = wsCur;
  let item = null;
  if (itemEl) {
    ws = itemEl.dataset.ws || "";
    const kind = itemEl.dataset.kind || "";
    const id = itemEl.dataset.id || "";
    item = DT.items.find((x) => x.kind === kind && x.id === id
      && (x.ws || "") === ws) || null;
  } else if (headEl) {
    const nm = headEl.querySelector(".nm");
    ws = (nm && nm.title) || wsCur;
  }

  dtMenu(e.clientX, e.clientY, boardMenuItems({ ws, item }));
});

/**
 * 右键菜单项的唯一构造：任务台左栏和主界面会话标签共用这一份。
 *
 * 两处菜单项必须同源：各写一份的结果是同一个应用里右键两次得到两套菜单。
 *
 * c.ws          「（哪个工作区）」显示什么
 * c.item        右键落在哪个列表项上（{kind,id,ws,...}）；空白 / 组头传 null
 * c.title       标题行（主界面标签右键要显示这个菜单是谁的）
 * c.allowTerm   传 false 就不给「新建终端」—— 主界面没有终端面板，
 *               给了只会得到一个看不见的作业，更像"点了没反应"
 * c.noClose     传 true 就不给「关闭会话」—— 主界面标签菜单自己有
 *               「关闭 / 关闭其他」（走 closeTab，会 abort 正在生成的流）
 * c.onNewSession 覆盖新建。主界面的新建必须走它自己那套：
 *               会话列表、标签栏、面板都要一起刷，不能只动任务台的 DT.items
 */
function boardMenuItems(c) {
  c = c || {};
  const ws = c.ws || "";
  const item = c.item || null;
  const where = ws ? wsLabel(ws) : "当前";
  const items = [];
  if (c.title) items.push({ title: c.title });
  // **不管右键在哪，新建会话 / 新建终端都给全** —— 以前项上只给对应的那一个，
  // 右键会话就看不到"新建终端"，看着像没有这个功能。
  items.push({
    label: "新建会话（" + where + "）",
    fn: c.onNewSession || (() => dtNewSession(ws)),
  });
  if (c.allowTerm !== false) {
    items.push({
      label: "新建终端（" + where + "）",
      fn: c.onNewTerm || (() => dtNewTerm(ws)),
    });
  }
  // 会话只提供「关闭」，**不提供删除**（用户要求）：删是不可逆的，而"不想再看
  // 到它了"用关闭就够了 —— 只是从列表里拿掉，会话文件一动不动，
  // 想找回来点左栏头上的 🕘（见 dtOpenHistory）。
  if (item && item.kind === "chat" && !c.noClose) {
    items.push({ sep: true });
    items.push({
      label: "关闭会话（历史里可找回）",
      fn: c.onCloseChat || (() => dtCloseChat(item)),
    });
  }
  if (item && item.kind === "term") {
    items.push({ sep: true });
    // 「重新运行」两种都支持，但取命令的方式不同：
    //   · 常驻终端 —— 服务端记着的"最后一条命令"（别的窗口跑过的也算）；
    //   · 一次性命令 —— 它自己那条 cmd，重新起一个作业跑一遍。
    const last = String(item.shell ? (item.lastCmd || "") : (item.cmd || "")).trim();
    const brief = last.length > 26 ? last.slice(0, 26) + "…" : last;
    items.push({
      label: !last ? "重新运行（这条没有命令记录）"
        : (item.shell ? "重新运行：" : "重新运行这条命令：") + brief,
      fn: () => (item.shell ? dtRerunLast(item) : dtRerunOnce(item)),
    });
    // 复制和重跑共用上面那个 last：**重跑的是什么就复制什么**。
    // 有个场景重跑顶不上：那条命令要加个参数、或者只是想贴到别处（对话、工单），
    // 以前只能自己从终端输出里重新划一遍。
    items.push({
      label: "复制这条命令",
      fn: () => dtCopyCmd(last),
    });
    // 终端以前只能「停止」，停完那条记录还挂在列表里（要等半小时才被清），
    // 右键也找不到删除 —— 现在按状态给对应的一项，动作都是把它摘掉。
    items.push({
      label: item.running ? "关闭终端" : "从列表移除",
      danger: true,
      fn: () => dtDropTerm(item),
    });
  }
  items.push({ sep: true });
  items.push({ label: "添加工作区…", fn: c.onAddWorkspace || (() => dtAddWorkspace()) });
  return items;
}

// ---------------------------------------------------------------------------
// 选中与详情
// ---------------------------------------------------------------------------
async function dtSelect(item) {
  if (!item) return;
  // 先断开上一条终端的常驻流：切走之后它只会往隐藏的 #dtOut 里白写，
  // 还占着一条连接和一个服务端线程。真要再看那条终端时下面会重建。
  dtStopTail();
  DT.key = dtKey(item.kind, item.ws, item.id);
  dtMark();
  boardPane(item.kind === "chat" ? "chat" : "term");
  dtHead();
  // 带子的默认展开态跟着「当前会话」走，切完立刻重画，别等下一拍轮询。
  // 先清掉人手动点过的展开 / 折叠，否则上一处的选择会带到这个会话来。
  if (typeof pdForget === "function") pdForget();
  if (typeof pdKick === "function") pdKick();

  if (item.kind === "chat") {
    // 切走前把上一个会话的运行态（正在写的正文、是否在跑、seq）收进 bg。
    // 不收的话它还在后台生成，回调却继续往 live 里追加 —— 切到的那个会话
    // 窗口里就会蹦出别人的正文。
    const prevKey = dtCurKey();
    const nextKey = dtSessKey(item.ws, item.id);
    if (DT.chat.sid && prevKey !== nextKey) {
      DT.chat.bg[prevKey] = {
        live: DT.chat.live,
        reasoning: DT.chat.reasoning,
        trace: DT.chat.trace,
        segs: DT.chat.segs,
        running: DT.chat.running,
        seq: DT.chat.seq,
        // 账本跟着走：切回来时镜像是原样恢复的，号也得到同一版，否则下一拍
        // 后端判"追不上"回落全量（不算错，但每切一次白传一次上百 KB）
        sn: DT.chat.sn, off: DT.chat.off, tx: DT.chat.tx,
        rlen: DT.chat.rlen, rx: DT.chat.rx,
      };
    }
    const b = (prevKey === nextKey) ? null : DT.chat.bg[nextKey];
    DT.chat.ws = item.ws;
    DT.chat.sid = item.id;
    // 记下"任务台最后停在哪个会话"：主界面在任务台关掉时读它回到同一个会话。
    // 写在这里而不是关窗时 —— 窗口被强杀 / 浏览器直接结束进程时卸载钩子根本
    // 不执行，而切会话是一定会执行的。
    if (typeof boardLastSet === "function") boardLastSet({ ws: item.ws, sid: item.id });
    DT.chat.seq = b ? b.seq : -1;
    DT.chat.live = b ? (b.live || "") : "";
    DT.chat.reasoning = b ? (b.reasoning || "") : "";
    // 时间窗不跨会话：切过来先按「没在长」算，下一拍真有新 reasoning 再打点。
    DT.chat.rAt = 0;
    DT.chat.trace = b ? (b.trace || "") : "";
    // 流程轨迹快照跟着会话走：切到别的会话还挂着上一会话的"流程已完成"，
    // 会让人以为那是当前会话走过的步骤。
    if (prevKey !== nextKey) {
      DT.chat.stageKeep = null;
      DT.chat.stageSig = "";
      const sb = $("dtStage");
      if (sb) { sb.classList.add("hidden"); sb.innerHTML = ""; }
    }
    DT.chat.segs = b ? (b.segs || []) : [];
    // 镜像恢复到哪一版，账本就得到哪一版（没存过就是没同步过 → 下一拍取全量）
    if (b && b.sn >= 0) {
      DT.chat.sn = b.sn;
      DT.chat.off = b.off;
      DT.chat.tx = b.tx;
      DT.chat.rlen = b.rlen;
      DT.chat.rx = b.rx;
    } else {
      dtLiveReset();
    }
    DT.chat.running = b ? !!b.running : false;
    // 切过来的这一下必须看到最新那条：置位后 dtLoadHistory 只拉最新一页，
    // dtPaintChat 强制贴底，铺完自己清掉（见 DT.chat.forceBottom 注释）。
    DT.chat.forceBottom = true;
    DT.chat.sending = DT.chat.sendingSet.has(nextKey);
    // 档位是全局的，切会话不用动它 —— 只跟着服务端当前值重画一次
    dtRenderCompact();
    dtRenderAttn();
    dtQueueRender();                      // 队列也按会话显示，别留着上一个的

    await dtLoadHistory(item.id, item.ws);
    // 拉历史的这段时间里可能又点开了别的会话，别把它刚铺好的内容冲掉
    if (dtCurKey() === nextKey) dtPaintChat(true);
  } else {
    DT.term.job = item.id;
    DT.term.ws = item.ws || "";
    DT.term.off = 0;
    DT.term.running = !!item.running;
    // 刚切过来的这条：卡死计时从现在算（它之前的输出我们没收到过，拿旧值比
    // 毫无意义）。真卡着的话 5 分钟没输出就会自己变成「⟳ 重开终端」。
    DT.term.lastRx = Date.now();
    DT.term.stuck = false;
    // 接着这条任务的目录往下敲，而不是永远退回工作区根
    DT.term.cwd = item.cwd || DT.term.ws;
    DT.term.prevCwd = "";
    const out = $("dtOut");
    if (out) out.textContent = "";
    DT.term.sgr = null;               // 换了一条 job，输出区整个重来
    DT.term.atBottom = true;
    dtHead();
    // 输出走常驻流（dtEnsureTail）：连上之后它自己推，tick 不再每拍拉增量。
    // 这里不 await —— 首块数据 50ms 内就到，等它反而把「切过去」的手感拖住。
    dtEnsureTail();
  }
}

/**
 * 打开这条会话的 md 归档目录（`<ai_dir>/history`）。
 *
 * 里面是按「时间-会话 id.md」存的 markdown —— 压缩时被摘要掉的那些原文都
 * 留在那儿（见 `agent_llm._archive_history`）。界面上只显示最近 200 条，
 * 想翻更早的、想看完整原文，都得来这个目录。
 *
 * 路径不自己拼：`.ai` 不一定在工作区目录下（远程工作区落在
 * `.ai/remote/<hash>`，自定义 ai_dir 也可能在别处），所以问后端要
 * `/api/ai/traces` 里那条历史项 —— 它给的就是这个会话真实的目录。
 */
const DT_MD_DIRS = new Map();          // ws → { dir, ai }（路径稳定，存在性现查）

/**
 * 请主窗口在它的文件树里定位 path（只展开 + 选中，不打开文件）。
 *
 * 返回："ok" 定位到了 / "fail" 主窗口回了话但树里没有 / "no-main" 没连上或
 * 没响应。超时给 8 秒：treeRevealFile 内部逐层 loadTree，深目录一两秒很正常；
 * 主窗口还可能要先存盘再切工作区。
 */
async function dtRevealTreeInMain(path, ws) {
  if (typeof BOARD_CH === "undefined" || !BOARD_CH) return "no-main";
  // 先提主窗口：任务台通常盖在上面，不提上来就是"点了没反应"
  try { if (window.opener && !window.opener.closed) window.opener.focus(); } catch (e) { /* 忽略 */ }
  const id = "rt" + (++_dtRevealSeq);
  return await new Promise((resolve) => {
    const timer = setTimeout(() => {
      DT_REVEAL_WAITS.delete(id);
      resolve("no-main");
    }, 8000);
    DT_REVEAL_WAITS.set(id, (status) => {
      clearTimeout(timer);
      DT_REVEAL_WAITS.delete(id);
      resolve(status);
    });
    try {
      BOARD_CH.postMessage({ type: "reveal-tree", id, path, ws });
    } catch (e) {
      clearTimeout(timer);
      DT_REVEAL_WAITS.delete(id);
      resolve("no-main");
    }
  });
}

async function dtOpenMdDir(ws) {
  if (!ws) return;
  const canReveal = typeof revealInExplorer === "function";
  let info = DT_MD_DIRS.get(ws);
  if (!info) {
    try {
      // 不带 ws 的 api() 会用**主窗口**的活动根，这里必须点名这条会话的 ws
      const r = await api("/api/ai/traces", undefined, { ws });
      const it = ((r && r.items) || []).find((x) => x.key === "history");
      info = {
        dir: (it && it.path) || "",
        exists: !!(it && it.exists),
        ai: (r && r.ai_dir) || "",
      };
    } catch (e) {
      if (typeof toast === "function") toast("找不到这个工作区的 .ai：" + e.message, true);
      return;
    }
    // 只缓存"确实存在"的结果：还没压缩过的会话，下次点还得重新问，
    // 否则刚压完一次，按钮还是"目录不存在"。
    if (info.exists) DT_MD_DIRS.set(ws, { dir: info.dir, ai: info.ai });
  }
  if (info.exists && info.dir) {
    // 首选：让主窗口在它的文件树里展开到这一行（不跳出应用、不打开编辑器）。
    // 主窗口没开 / 没响应 / 树里定位不到时，才退化成系统资源管理器 ——
    // 这条退路要留着：任务台可以单独开着，主窗口关掉是常见用法。
    if (typeof toast === "function") toast("正在主窗口文件树里定位 …");
    const r = await dtRevealTreeInMain(info.dir, ws);
    if (r === "ok") return;
    if (canReveal) {
      if (typeof toast === "function") {
        toast(r === "fail"
          ? "主窗口的树里没找到这个目录，改用资源管理器打开"
          : "主窗口没响应，改用资源管理器打开");
      }
      revealInExplorer(info.dir);
    } else if (typeof toast === "function") {
      toast(r === "fail" ? "树里没找到这个目录" : "主窗口没开，打不开这个目录", true);
    }
    return;
  }
  // 没压缩过 → 目录都还没建。退一步打开 .ai，并说清为什么是空的
  if (info.ai) {
    if (typeof toast === "function") {
      toast("这条会话还没压缩过，暂时没有 md 归档（先打开 .ai）");
    }
    if (canReveal) revealInExplorer(info.ai);
    return;
  }
  if (typeof toast === "function") toast("这个工作区还没有 .ai 目录", true);
}

function dtHead() {
  const title = $("bdTitle"), status = $("bdStatus"), stop = $("bdStop");
  const item = DT.items.find((r) => dtKey(r.kind, r.ws, r.id) === DT.key);
  // 「md 目录」按钮：打开这条会话的归档目录（`<ai_dir>/history`，见
  // dtOpenMdDir）。ws 记在 dataset 上而不是闭包变量：dtHead 每次状态变化都会
  // 重跑，闭包里拿到的会是上一轮那条会话的路径。
  // 终端没有会话历史，不显示；远程工作区的 .ai 也在本地，照样能用。
  const reveal = $("bdReveal");
  if (reveal) {
    const ws = (item && item.kind === "chat") ? String(item.ws || "") : "";
    reveal.classList.toggle("hidden", !ws);
    reveal.dataset.ws = ws;
    reveal.title = ws
      ? "在主窗口的文件树里定位这条会话的 md 归档目录（.ai/history）" : "";
  }

  // 命令行提示里带上当前目录：`cd` 之后能立刻看出跑在哪儿，
  // 而不是只看到一句「退出码 0」，不知道到底切没切过去。
  const cp = $("dtCmd");
  if (cp && (!item || item.kind === "term")) {
    const dir = DT.term.cwd || (item && item.cwd) || DT.term.ws || S.workspace || "";
    cp.placeholder = (dir ? "回车执行（" + dir + "）" : "回车执行")
      + " · Tab 补全 · ↑↓ 历史 · Ctrl+L 清屏";
    cp.title = dir ? "当前目录：" + dir : "";
  }

  if (!item) {
    // 没选中已存在的任务时：如果刚点了「新建终端」，标题照样得说明在哪儿跑
    if (title) {
      title.textContent = DT.term.ws
        ? "终端 · 新命令（" + wsLabel(DT.term.ws) + "）" : "—";
      // `.bd-title` 是 ellipsis + nowrap（窄窗口下「终端 · 修…」就没了），
      // 全文只能靠 title 兜底 —— 见 md/终端头部被截断-悬浮看全文.md
      title.title = title.textContent;
    }
    DT.term.stuck = false;
    if (status) {
      status.textContent = "";
      status.title = "";
      status.style.cursor = "";
      status.classList.remove("run", "bad");
    }
    if (stop) stop.classList.add("hidden");
    return;
  }
  if (title) {
    title.textContent = (item.kind === "chat" ? "会话 · " : "终端 · ") + item.name
      + (item.ws ? "　（" + wsLabel(item.ws) + "）" : "");
    title.title = title.textContent;
  }
  const running = item.kind === "chat" ? item.running : DT.term.running;
  // 卡死判定（只对常驻终端）：挂着「运行中」，却已经 DT_STUCK_MS 没有一行输出。
  // 远端 PTY 半死时后端的 busy 永远不会复位（见 md/远程终端卡在运行中.md），
  // 状态行会一直停在"运行中 12s"，命令也发不进去 —— 用户需要的是一条**不依赖
  // 后端自己反应过来**的出路，所以这里把它变成一个可点的「⟳ 重开终端」。
  const quiet = (running && item.kind === "term" && DT.term.lastRx)
    ? Date.now() - DT.term.lastRx : 0;
  DT.term.stuck = quiet > DT_STUCK_MS;
  if (status) {
    if (DT.term.stuck) {
      status.textContent = "⟳ 重开终端（" + fmtDur(quiet) + " 无输出）";
    } else {
      status.textContent = running
        ? "运行中 " + fmtDur(Date.now() - (item.t0 || Date.now()))
        : "空闲";
    }
    // 口径跟主窗口的 updateTermStatus 一致：title 兜底，截断也能看全文
    status.title = DT.term.stuck
      ? "这条终端已经 " + fmtDur(quiet) + " 一行输出都没有，多半连接已断。"
        + "点一下重开一条（旧的会被关掉，cd / 环境变量会丢）"
      : status.textContent;
    status.classList.toggle("run", running && !DT.term.stuck);
    status.classList.toggle("bad", DT.term.stuck);
    status.style.cursor = DT.term.stuck ? "pointer" : "";
  }
  if (stop) stop.classList.toggle("hidden", !running);
}

// ai
// 待办清单：任务台窗口自己那一份。数据是 /api/chat/live 的 `todo` 字段
// （见 dtPollChat），切会话时由 dtLoadHistory 再兜一次。
//
// 渲染**直接复用**主界面的 renderTodo（30-chat.js），不复制一份 DOM 拼装：
// 样式、折叠、进度条、点「清空」回写磁盘全跟着主界面走，两处不会慢慢走偏。
// 它只认 {todoEl, todoItems, todoOpen} 三个字段，所以 DT.todo 就按这个形状建；
// sid / ws 是 clearTodo 回写 `.ai/todo/<会话>.json` 用的。
//
// 为什么要自己判等：renderTodo **每次调用都重建 DOM** —— 主界面靠 SSE 事件驱动，
// 一拍才一次；这里是每秒一次的轮询。不判等就会每秒重建一遍清单，打断正在点的
// 那一下，还把列表的滚动位置弹回顶部。
function dtPaintTodo(items, sid, ws) {
  const t = DT.todo;
  if (!t) return;
  if (!t.todoEl) t.todoEl = $("dtTodo");     // 惰性取：dtBuild 先跑后跑都不怕
  if (!t.todoEl) return;                     // 不在任务台窗口里（主界面没有这个 id）
  if (sid !== undefined) t.sid = String(sid || "");
  if (ws !== undefined) t.ws = String(ws || "");
  const list = (items || []).filter((i) => i && String(i.text || "").trim());
  const sig = JSON.stringify(list.map((i) => [String(i.text || ""), i.status || ""]));
  if (sig === t.sig) return;                 // 没变：连 DOM 都不要碰
  if (typeof renderTodo !== "function") return;
  t.sig = sig;
  // 空数组也会走到这里：renderTodo 内部把面板 hidden 起来并清空，
  // 正好就是「这个会话没有清单」该有的样子。
  renderTodo(t, list);
}

// ---- 会话 ----
/**
 * 拉会话历史。
 *
 * 必须带上目标 sid 并在回来时核对：请求在飞的时候用户可能已经切到别的会话
 * （会话4 在生成、历史大、响应慢，切到会话6 之后它才回来）。老代码直接写
 * `DT.chat.history`，于是标题是会话6、正文却是会话4 的 —— 典型的"会话串了"。
 */
async function dtLoadHistory(sid, ws) {
  const target = sid || DT.chat.sid;
  if (!target) return;
  // 会话键带上工作区：两个工作区都有 s1，只比 sid 会把 p60 的 s1 的历史
  // 铺到 gp 的 s1 上（"任务台里串会话"就是这个）。
  const targetWs = (ws === undefined) ? DT.chat.ws : ws;
  const targetKey = dtSessKey(targetWs, target);
  // 换会话了：先把上一个会话的清单摘掉 —— 否则会话6 的窗口里会挂着会话4 的
  // 待办（后端每拍都带，但切过来那一拍还没回）。新的一份等 /api/session 回来再铺。
  if (dtSessKey(DT.todo.ws, DT.todo.sid) !== targetKey) {
    dtPaintTodo([], target, targetWs);
  }
  // 同一会话重拉（每轮结束都会走一次）时按**已加载的页数**要，别把用户刚翻出来
  // 的老记录又收回去；切会话才回到一页。targetKey 上面已经算好，直接比。
  // 切换过来的（forceBottom）一律只要最新一页：用户要的是"最新那条"，
  // 不是把上次翻出来的老记录重新铺一遍（那是「加载旧的」）。
  const sameSess = (DT.chat.paintedSid === targetKey) && (DT.chat.pages > 1)
    && !DT.chat.forceBottom;
  const pages = sameSess ? DT.chat.pages : 1;
  // 请求与归属校验走公共那份（00-core.js loadSessionHistory），主界面同一个函数。
  // strict 是任务台的口径：后端必须报 ws，**空 ws 也算对不上** —— 老写法
  // `if (r && r.ws && …)` 把「后端没说是谁的」当成放行，于是别的会话的历史
  // 被铺进当前标签（实测的"串会话"正是这条）。主界面那边历史数据宽松，不传。
  // stale：期间切走了，这份结果作废。
  const got = await loadSessionHistory({
    sid: target, ws: targetWs, tail: DT_PAGE * pages, strict: true,
    stale: () => dtCurKey() !== targetKey,
  });
  if (!got.ok) {
    if (got.reason === "stale") return;     // 已经铺了别的会话，别动它
    if (dtCurKey() === targetKey) {
      DT.chat.history = [];
      dtResetPage();
      if (got.reason === "nows") toast("会话没有工作区归属，已取消显示", true);
      else if (got.reason === "notfound") toast("这个会话不在当前工作区（可能已被删除）", true);
      else if (got.reason === "ws") {
        toast("会话工作区对不上（" + got.r.ws + " ≠ " + targetWs + "），已取消显示", true);
      }
    }
    return;
  }
  const r = got.r || null;
  DT.chat.history = (r && r.history) || [];
  // ai
  // 待办清单：/api/session 也带着这个会话的 todo（和主界面同一个来源），
  // 这里铺一次兜底 —— 刚切过来时 live 那一拍可能还没回。r 为空（后端报错）
  // 时不铺：留着上一次的比把一个空清单画上去强。
  if (r && r.todo) dtPaintTodo(r.todo, target, targetWs);
  // 只铺一页：首屏给最近 DT_PAGE 条，更早的由「加载更早」往回翻。
  // `ui.start` 是后端给的**绝对**下标（正好是下一条的 before），`ui.total`
  // 是总条数。用相对下标翻页不行：翻的过程中会话还在往后追加，位置整体 +1，
  // 翻第二次就会跳条。
  const ui = (r && r.ui) || {};
  DT.chat.more = !!(r && r.history && r.history.length && ui.has_more);
  DT.chat.start = (typeof ui.start === "number") ? ui.start : 0;
  DT.chat.total = (typeof ui.total === "number") ? ui.total : DT.chat.history.length;
  DT.chat.anchorH = 0;
  DT.chat.pages = pages;
  if (r && r.usage) refreshUsage(r.usage);   // 压缩按钮上的百分比
  // 会话级智能体以服务端为准（可能是主窗口 / 别的窗口切过的）。
  // 空串 = 老会话，保留当前选择 —— 刚新建、还没发过消息的会话就是这种。
  if (r && r.agent) DT.chat.agent = r.agent;
  // 上下文档位是**全局**的（r.compact_mode 就是服务端当前那份），跟着画一次即可。
  if (r && r.compact_mode) S.compactMode = r.compact_mode;
  dtRenderCompact();
  // 思考强度也是全局的，但它不在 /api/session 的返回里（存在 agent_config.json）：
  // 登录时从 /api/config 取过一次，这里再画一次，防那次请求失败留下空下拉。
  dtRenderEffort();
  dtRenderAgent();
}

// ---- 工具轨迹 ----
// 历史里存的是纯文本轨迹（agent_llm._make_trace），主窗口的 parseTrace /
// makeTraceRow 就在同一个页面里，直接复用 —— 否则两边工具行的样式和展开
// 行为会慢慢走偏。
function dtParseTrace(text) {
  if (!text) return [];
  try {
    return (typeof parseTrace === "function") ? parseTrace(text) : [];
  } catch (e) { return []; }
}

function dtTraceRow(t) {
  try {
    if (typeof makeTraceRow === "function") return makeTraceRow(t);
  } catch (e) { /* 落到下面的兜底 */ }
  const d = document.createElement("div");
  d.className = "tool-row";
  d.textContent = t.name + (t.args ? "(" + t.args + ")" : "")
    + (t.result ? " \u2192 " + t.result : "");
  return d;
}

/**
 * 段渲染的公共差异项：面板级（`dtPainter`）和行级（`dtRowPainter`）共用一个函数。
 *
 * 以前「任务台长什么样」散在 `dtPaintSegs` 和 `dtPainter` 两处，改一处忘一处；
 * 收进这里之后，引擎换实现时两边一起动。
 */
function dtSegOpts(st, getLog) {
  return {
    st: st,
    getLog: getLog,
    maxTools: DT_MAX_TOOLS,
    makeTraceRow: (t) => dtTraceRow(t),
    makeStageLine: (s) => stageDetails(s),
    parseTrace: (s) => dtParseTrace(s),
    mdInto: (n, raw) => dtMdInto(n, raw),
    bodyClass: "bubble dt-body",
    bodySel: ".dt-body",
    liveClass: "live",
    moreClass: "dt-more",
    stageLabel: (s) => dtStageLabel(s),
  };
}

/**
 * 一条历史行的行级引擎：段直接铺在 `.dt-msg` 上，和主界面 `chatSt(h)` 走同一条路。
 *
 * 以前这里另写了 `dtPaintSegs` / `dtFillTools`（自己建 `.tools` 容器、自己数
 * 折叠量、自己插「还有 N 条」按钮）。折叠口径虽然和引擎是同一套，但两份代码
 * 各自维护必然漂，so 段 → DOM 现在只有引擎一份，任务台只提供差异项
 * （`dtSegOpts`）。
 *
 * 行内没有滚动容器：nearBottom 恒真，pin / restore 全空转。
 */
function dtRowPainter(row) {
  if (row._painter) return row._painter;
  row._st = {
    history: [], histKeys: [], histEls: [], histSid: "", histMore: null,
    live: "", segs: [], trace: "", busy: "", running: false,
    liveEl: null, segKeys: [], segEls: [], segMoreEl: null,
    toolRows: [], toolCap: 0, traceSig: "", anchorH: 0,
    paintedSid: "", forceBottom: false,
  };
  const o = dtSegOpts(row._st, () => row);
  o.curKey = () => "";                 // 行不进 reset 分支，key 只占位
  o.msgKey = (m) => dtMsgKey(m);
  o.msgShift = 0;
  o.makeRow = () => document.createElement("div");
  o.makeMore = () => null;
  o.makeLiveRow = () => row;
  o.nearBottom = () => true;
  o.pinHook = () => {};
  o.pinBottom = () => {};
  o.restoreView = () => {};
  row._painter = segsPainter(o);
  return row._painter;
}

/** 把一条历史消息的段铺进已经建好的 `.dt-msg` 行。 */
function dtPaintRowSegs(row, segs) {
  const p = dtRowPainter(row);
  row._st.segs = segs || [];
  row._st.running = false;
  p.paint(false);
}

/**
 * 阶段行的标题（实时重绘时也要用同一份措辞）。
 *
 * 口径在 30-chat.js 的 `stageInfo` —— 主界面 `buildStageDone` 用同一份。
 * 以前这里另写一段拼字符串，漂过一次：漏了「（自动摘录）」标记。
 */
function dtStageLabel(s) {
  return stageInfo(s).label;
}

// 阶段行（details）的构造统一在 30-chat.js 的 `stageDetails`，主界面
// `buildStageDone` 用的是同一份；任务台只在 dtSegOpts 里把它当一段塞进去。
// 展开账本、markdown 渲染、空结论占位都在那边，两边只差外壳。

/**
 * 「思考过程」块：放到这一行的最上面（历史回放和实时都走它）。
 * 只给界面看 —— 后端的 reasoning 不进 content / 历史。
 */
function dtThinkBlock(row, text) {
  const t = String(text || "");
  if (!row || !t) return null;
  const d = document.createElement("div");
  d.className = "think";          // 默认折叠，和主界面一致
  d.innerHTML = '<div class="think-h"></div><pre class="think-body"></pre>';
  d.querySelector(".think-body").textContent = t;
  // 滚轮 / 拖动条由块自己接管，别再冒泡给 #dtLog：会话一被滚走，
  // dtNearBottom 就判「没贴底」，日志不再跟随，看着像块自己塌了。
  thinkBindScroll(d);
  d.querySelector(".think-h").addEventListener("click", () => {
    d.classList.toggle("open");
    // 展开即贴到最新（和主界面 thinkBlock 同一套规矩）：用户点开就是想看
    // 现在写到哪了，停在第 1 行等于让他自己往下拖。折叠时先停跟随，
    // 下次展开重新贴底；展开后他一滚，thinkBindScroll 把 _follow 置 false。
    if (d.classList.contains("open")) thinkScrollEnd(d);
    else d._follow = false;
    dtThinkHead(d, t, false);
  });
  dtThinkHead(d, t, false);
  row.insertBefore(d, row.firstChild);
  return d;
}

/**
 * 思考块标题 + 折叠态。默认折叠：reasoning 动辄几千字，展开就把答案挤出屏幕。
 *
 * thinking 为真（reasoning 最近还在长，见 dtThinking）时写「思考中…」，
 * 给用户一个"它还活着"的信号 —— 折叠着只看那一行，不占地方。
 */
function dtThinkHead(d, text, thinking) {
  const head = d.querySelector(".think-h");
  const open = d.classList.contains("open");
  // 措辞在 30-chat.js 的 thinkHeadText（主界面思考块同一份）
  head.textContent = thinkHeadText(fmtNum((text || "").length), !!thinking, open);
  head.classList.toggle("live", !!thinking);
}

/**
 * 这一轮还在思考吗：还在跑，且思考过程**最近还在长**。
 *
 * 以前判的是「正文和工具都还没开始」（!live && !trace && !segs）—— 分阶段流程
 * 里第二阶段一开始就带着上一阶段留下的 segs（finish_stage 那行工具），条件恒假：
 * 思考块既不进输入框上方的停靠位、标题也永远是「思考过程（N 字）」，看起来就是
 * "思考过程没画出来"。只有第一阶段先无正文无工具，才碰巧正确。
 *
 * 现在改成时间窗：`rAt` 是 reasoning 最近一次真的变长的时刻（三处维护 ——
 * dtLivePatch 的增量、轮询的全量分支、换会话/换轮时清零）。工具空跑超过窗口
 * 就自动归位折叠，和以前的观感一致。
 */
const DT_THINK_WINDOW = 5000;      // reasoning 停了多久算「思考结束」
function dtThinking() {
  if (!DT.chat.running || !String(DT.chat.reasoning || "").length) return false;
  return Date.now() - (DT.chat.rAt || 0) < DT_THINK_WINDOW;
}

/**
 * 一条消息的外壳。
 *
 * 形状和主界面 .row 里那套「inner 列 + bubble」一致（纵向排：工具行 →
 * 正文气泡 → 统计行），所以样式直接借 .bubble / .tool-row / .stat-row，
 * 不必在这边再维护一份"简化版排版" —— 两份迟早走偏，看起来就像两个产品。
 */
function dtMsgRow(kind) {
  const row = document.createElement("div");
  row.className = "dt-msg " + kind;   // kind: "user" | "bot"
  return row;
}

/** 一段正文气泡。Markdown 和主界面走同一个 mdToHtml。 */
function dtBubble(row, text) {
  const b = document.createElement("div");
  b.className = "bubble dt-body";
  b.innerHTML = dtMd(text || "");
  row.appendChild(b);
  return b;
}

/**
 * 用户气泡：正文和主界面走同一套（paintUserBubble），附件块默认折叠成一行，
 * 另外这里多一步「路径变可点」。历史里的 content 是后端拼好的、带附件全文的，
 * 原样展开会把任务台刷成一整屏日志。
 */
function dtUserBubble(row, text) {
  const b = dtBubble(row, "");
  const link = (el) => dtLinkify(el, DT.chat.ws);
  if (typeof paintUserBubble === "function") return paintUserBubble(b, text || "", link);
  b.innerHTML = dtMd(text || "");
  dtLinkify(b, DT.chat.ws);
  return b;
}

/**
 * 人工作业回执：一行灰字。内容说「人把哪件活做完了」，不是用户说的话 ——
 * 后端用 `kind: "handoff"` 标出来（见 Session.append）。
 *
 * 名字里必须带 Note：`dtHandoffRow` 已经被下面「挂起卡片补画」那个函数占了，
 * 同名函数后定义的会静默覆盖前者 —— 回执在任务台里因此渲染成空白（查到过一次）。
 */
function dtHandoffNoteRow(m) {
  const row = dtMsgRow("bot");
  const d = document.createElement("div");
  d.className = "notice";
  d.textContent = m.content || "";
  row.appendChild(d);
  return row;
}

/**
 * 一轮结束后的统计行（⏱ 耗时 · tokens · 缓存命中 · 工具次数…）。
 *
 * 直接借主界面的 addStatRow：文案必须和原版一模一样，各写一份迟早对不上。
 * 它只往 h.inner 里 append 一次，末尾那次 scrollToBottom() 在没有活动标签时
 * 会自己返回 —— 所以在独立窗口里借用是安全的。
 */
function dtStatRow(stats) {
  if (!stats || typeof stats !== "object") return null;
  if (!stats.elapsed_ms && !stats.total_tokens) return null;
  const box = document.createElement("div");
  if (typeof addStatRow === "function") {
    try {
      addStatRow({ inner: box, stat: null }, stats);
      const row = box.firstElementChild;
      if (row) return row;
    } catch (e) { /* 落到下面的兜底 */ }
  }
  const row = document.createElement("div");
  row.className = "stat-row";
  row.textContent = "⏱ " + fmtMs(stats.elapsed_ms) + "  ·  "
    + fmtNum(stats.total_tokens) + " tokens";
  return row;
}

/**
 * ask_user 的选项卡：任务台自己发起的会话里，模型要用户拍板的话，选项必须
 * 在这边也能点 —— 否则那一轮会一直卡到超时，用户只看到"生成中"不动。
 *
 * 卡片本身借主界面的 renderAsk（样式 / 提交逻辑只有一份），这里只给它一个
 * 能 append 的壳：`inner` 指一条新的 bot 行，`bubble`/`tools` 给 null
 * （renderAsk 只用它们做分段判断，null 是安全的）。
 */
function dtAskRow(ask) {
  const log = $("dtLog");
  if (!log || typeof renderAsk !== "function") return;
  // 【AI改】待办统一画在固定带子 #dtPendDock 上（26-pending.js），选择题在这里
  // 已经没有挂载点了。直接走开：每秒建一个空行再回收虽然看不见，但没必要。
  // 判据带 pdKick —— 老页面（没这个 js）才退回到下面这套补画逻辑。
  if (typeof pdKick === "function" && $("dtPendDock")) return;
  // 去重必须在**建行之前**：以前是先 dtMsgRow + append，再交给 renderAsk —— 而
  // renderAsk 按 ask.id 去重后直接 return，于是第二次起每秒往 #dtLog 里塞一个
  // 空行，`.dt-msg{margin-bottom:12px}` 照样占位。等 180 秒就是 180 个空行
  // （≈2000px 纯空白），卡片被一路顶走、滚动条自己往下爬，用户根本点不中。
  //
  // 这一问已经收尾过（答过 / 失效），折叠成的一行记录还在日志里 —— 直接走开。
  // 与 renderAsk 里那道判据同源（askFoldedIn），放这儿是为了连"建个空行再回收"
  // 都不做：轮询每秒来一次，append + remove 虽然在同一帧里看不见，但没必要。
  if (typeof askFoldedIn === "function" && askFoldedIn(log, ask && ask.id)) return;
  const prev = (ask && ask.id) ? askNodes[ask.id] : null;
  if (prev) {
    // 卡片还在文档里 → 这一秒什么都没变，一个节点都别动
    if (prev.isConnected) return;
    // 卡片被重铺清掉了（dtPaintChat(true) 会 log.textContent = ""）：删掉失效
    // 记录让它重画一次，否则这张卡片从此永远消失
    delete askNodes[ask.id];
  }
  // 贴不贴底要在 append 之前判 —— 先 append 已经把 scrollHeight 撑大了，之后
  // 再判永远"没贴底"。不贴底就一个字都别碰滚动位置：用户正往上翻，别每秒
  // 把他拽回底部（这才是"啥都没选却一直在滚"的直接来源）。
  const stick = dtNearBottom(log);
  const row = dtMsgRow("bot");
  log.appendChild(row);
  const ok = renderAsk({ inner: row, bubble: null, tools: null, text: "" }, ask);
  // renderAsk 明确回 false（没建出卡片）就把空壳收回来，别在流里留 12px 空行。
  // 判据用返回值、DOM 只做兜底：老页面（renderAsk 还没有返回值）仍走 firstChild。
  if (ok === false || !row.firstChild) { row.remove(); return; }
  if (stick) {
    log.scrollTop = log.scrollHeight;
    if (typeof dtPaintDown === "function") dtPaintDown();
  }
}

/**
 * 人工作业卡片（handoff）在任务台里的补画。
 *
 * 和 ask 一样：那张卡是 SSE 推的，独立窗口只轮询 `/api/chat/live`，收不到。
 * 借着 renderHandoff（样式和提交逻辑只有一份），这里只给它一个能 append 的壳。
 *
 * 它比 ask 更需要补画：ask 卡过了那一轮就作废，这张卡可能在人做完之前一直
 * 挂着 —— 补不回来，用户就没地方点「完成」，AI 也就永远不会接着跑。
 */
function dtHandoffRow(ho) {
  const log = $("dtLog");
  if (!log || typeof renderHandoff !== "function") return;
  // 【AI改】同上：人工作业也在固定带子上，日志区不再补画卡片。
  if (typeof pdKick === "function" && $("dtPendDock")) return;
  const prev = (ho && ho.id) ? handoffNodes[ho.id] : null;
  if (prev) {
    if (prev.isConnected) {
      // 节点还在时一般什么都不用动，但 status 从 pending 变成 done/cancelled
      // 必须收起来 —— 这张卡很可能是在**另一个窗口**里点掉的，那边收不到
      // 这里的 SSE。这个接口每秒打一次，就是跨窗收敛的保底路径。
      if (String(ho.status || "pending") !== "pending") {
        collapseHandoffById(ho.id, ho.status, ho.title, "dt-poll");
      }
      return;
    }
    delete handoffNodes[ho.id];        // 被 dtPaintChat(true) 重铺清了，重画一次
  }
  const stick = dtNearBottom(log);
  const row = dtMsgRow("bot");
  log.appendChild(row);
  renderHandoff({
    inner: row, bubble: null, tools: null, text: "",
    tab: { ws: DT.chat.ws, sid: DT.chat.sid },
  }, ho);
  if (!row.firstChild) { row.remove(); return; }   // 没建出卡片就别留空行
  if (stick) log.scrollTop = log.scrollHeight;
}

/** 消息区是不是还贴着底部（用户往上翻之后就别再把他拽回去）。 */
function dtNearBottom(log) {
  if (!log) return true;
  return log.scrollHeight - log.scrollTop - log.clientHeight < 80;
}

/** 用户一动鼠标 / 手指就停手，只挂一次。
 *  刚打开会话想往上翻，却被每帧拽回底部，比"没滚到底"更难受。
 *  顺手记一笔"用户什么时候自己动过"：重铺后的视口还原要靠它让路
 *  （见 dtRestoreView）。 */
function dtPinHook(log) {
  if (log._pinHooked) return;
  log._pinHooked = true;
  const stop = () => {
    log._userScrollAt = Date.now();
    log._pinGen = (log._pinGen || 0) + 1;   // 世代一推，正在跑的校正循环下一帧就退出
    log._pinQueued = false;                 // 不放开的话后面再也排不进来
    log.classList.remove("cv-hold");
  };
  log.addEventListener("wheel", stop, { passive: true });
  log.addEventListener("touchstart", stop, { passive: true });
  log.addEventListener("mousedown", stop);
  log.addEventListener("keydown", stop);
}

/**
 * 重铺之后的视口兜底还原。
 *
 * 为什么需要：`.dt-msg` 带 `content-visibility: auto` + `contain-intrinsic-size:
 * auto 120px`（style.css），屏外行的高度是先按 120px **估**着参与布局的。全量
 * 重铺或行高回填都会让 scrollHeight 在一帧内骤变，浏览器顺势把 scrollTop 夹小
 * —— 这次钳位**没有任何人赋值**，既没有 scroll 事件可握手、也不是用户拖动，
 * 只能事先记下位置、布局稳定后量一次，差得离谱就还原。
 * 主界面 30-chat.js 曾有一份同判据的 `snapViewport` / `restoreViewport`，
 * 2026-12-09 已删除（它会把视口写回快照位置，正是「自动往上滚」的来源）；
 * 任务台这份只在 drift 超过一屏时才动手，保留。
 *
 * 判据为什么是一屏：卡片插入、行高回填带来的合理位移都在一屏以内；超过一屏
 * 只可能是内容塌了导致的钳位。这期间用户真滚过就不还原 —— 他的操作优先。
 */
function dtRestoreView(log, snap) {
  if (!snap || !log || !log.clientHeight) return;
  if (log._userScrollAt && log._userScrollAt >= snap.at - 16) return;
  const drift = log.scrollTop - snap.top;
  if (Math.abs(drift) <= log.clientHeight) return;
  // 落点必须夹在合法范围内：裸写目标值会被浏览器再夹一次，白跳
  log.scrollTop = Math.min(snap.top, Math.max(0, log.scrollHeight - log.clientHeight));
}

const DT_PIN_WINDOW_MS = 300;

/**
 * 把日志区钉到底部（只服务任务台）。
 *
 * 为什么一句 `scrollTop = scrollHeight` 加一次 rAF 不够：`.dt-msg` 带
 * `content-visibility: auto`（style.css:1890），屏外行按
 * `contain-intrinsic-size: auto 120px` **估高**参与布局。首屏 DT_PAGE 条刚
 * append 上去时，视口内那几行还没被记住真实高度，scrollHeight 是按 120px
 * 估出来的；等它们真渲染出来，高度从 120px 变成实际值 —— scrollHeight 变大、
 * scrollTop 不动，人就停在离底部一截的地方。「打开会话没有自动滚到最新」
 * 就是这一步。
 *
 * **主界面不共用这一份**（2026-12-09 拆开）：主界面 `.sess-panel > .row` 已经关掉
 * 按需渲染、行高同步就绪，`scrollBoxToEnd` 改成一次写到位；这边的逐帧校正留着，
 * 因为 `.dt-msg` 仍是 `auto` + `auto 120px`，真需要它。
 *
 * 三件事：
 *   · **帧合并**（`_pinQueued`）：流式每个 delta 都调一次，不合并的话一帧能排
 *     十几个 rAF，每个都读 scrollHeight（强制同步布局），和用户正在做的滚动
 *     抢主线程，手感就是"划一下顿一下"。
 *   · **短窗口内每帧校正**，直到 scrollHeight 连续两帧不变；轻量档（`light`）
 *     只补两帧就收，够流式用，不会把帧排长。
 *   · **cv-hold**：完整档给 .dt-log 加这个 class，把这一层的 content-visibility
 *     关掉，这一瞬拿到真实高度。**只在换会话 / 首次打开用**；流式走轻量档
 *     —— 那会让所有屏外行每帧重新参与布局，滚动反而发涩。
 */
function dtPinBottom(log, light) {
  if (!log) return;
  // 写 scrollTop 用裸赋值：日志容器不走主界面那套 setBoxTop 夹位。
  const setTop = (v) => { log.scrollTop = v; };
  const useHold = !light && log.classList;
  const hold = (on) => {
    if (useHold) {
      if (on) log.classList.add("cv-hold");
      else log.classList.remove("cv-hold");
    }
    if (on) dtPinHook(log);
  };
  if (log._pinQueued) {
    // 同一帧只排一次 —— 轻量档之间本来就是重复调用，合并掉即可。
    if (light) return;
    // 完整档（换会话 / 首次打开）抢占：世代号一推，旧循环下一帧自己退出。
    // 旧循环被世代挡住时**不会**清 _pinQueued（它只在正常收尾时清），这里必须自己清，
    // 否则后面再也排不进来。
    log._pinGen = (log._pinGen || 0) + 1;
    log._pinQueued = false;
  }
  log._pinQueued = true;
  const gen = (log._pinGen = (log._pinGen || 0) + 1);
  const now = () => (typeof performance === "object" && performance.now
    ? performance.now() : Date.now());
  const until = now() + DT_PIN_WINDOW_MS;
  const finish = () => {
    log._pinQueued = false;
    hold(false);
  };
  if (typeof requestAnimationFrame !== "function") {
    finish();
    setTimeout(() => setTop(log.scrollHeight), 0);
    return;
  }
  // 完整档先**同步**贴一次：cv-hold 是刚加上的、还没参与过一次布局，只靠 rAF
  // 的话本帧绘制用的仍是按 120px 估出来的假底部，观感是贴到底又跳一下。
  if (!light) {
    hold(true);
    setTop(log.scrollHeight);
  }
  let last = -1, steady = 0, frames = 0;
  const step = () => {
    // 世代变了 = 被用户打断，或者又开了一轮钉底（它自己会接着贴），这里就别再动
    if (log._pinGen !== gen) return;
    setTop(log.scrollHeight);
    frames++;
    if (light) {
      if (frames >= 2) { finish(); return; }
      requestAnimationFrame(step);
      return;
    }
    const h = log.scrollHeight;
    if (h === last) steady++; else { steady = 0; last = h; }
    // 高度连续两帧不变 = 屏外行都渲染完了，不用再排帧
    if (steady >= 2 || now() >= until) { finish(); return; }
    requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

/** 刷新「跳到最新」按钮：贴着底部就藏起来，翻上去了才露出来。 */
function dtPaintDown() {
  const log = $("dtLog");
  const b = $("dtDown");
  if (!log || !b) return;
  b.classList.toggle("hidden", dtNearBottom(log));
}

/**
 * 任务台重铺之后，把这一会话里**已经收尾**的选择题按账本补回成一行记录。
 *
 * `dtPaintChat(true)` 是 `log.textContent = ""` 整块清空再照历史重建，而卡片不在
 * 历史里 —— 切个会话回来，用户刚点过的「✓ 已选择：X」就凭空消失，看着像没选。
 * 账本由 `collapseAsk` 写（`30-chat.js`），键是 ws|sid|ask_id，所以这里只要
 * 当前会话的这两项；取不到就一个字都不画（认不出归属就别往日志里塞东西）。
 *
 * 只补折叠态（一行文字）。还在等作答的那张由 `dtPollChat` 走 live 补画 ——
 * 那边有 id/options 能画出可点的活卡片，账本里没有。
 */
function askReplayBoard(log) {
  if (!log) return;
  if (typeof askDoneTail !== "function" || typeof askFlatCard !== "function") return;
  const ws = String(DT.chat.ws || "");
  const sid = String(DT.chat.sid || "");
  if (!ws || !sid) return;
  const list = askDoneTail(ws, sid);
  if (!list.length) return;
  // 和主界面一样攒成一批：去重一次查完，行先攒着再一次性 append。
  // 以前逐条 `askFoldedIn(log, e.id)` —— 每条都把 log 的全部子节点遍历一遍（N×M），
  // 而这是**重铺**路径（切会话、每秒轮询也可能走到），长会话里这笔开销很显眼。
  const have = (typeof foldedIdSet === "function") ? foldedIdSet(log) : null;
  const rows = [];
  for (const e of list) {
    const dup = have ? have.has(String(e.id))
                     : (typeof askFoldedIn === "function" && askFoldedIn(log, e.id));
    if (dup) continue;
    const card = askFlatCard(e);
    if (!card) continue;
    const row = dtMsgRow("bot");
    // 打标记：增量重铺时要把这批补画的行一起摘掉重排 —— 它们 append 在历史
    // 之后，不摘的话新追加的历史行会排到它们后面（顺序就乱了）。
    row.classList.add("dt-ask-replay");
    row.appendChild(card);
    rows.push(row);
  }
  if (!rows.length) return;
  for (const row of rows) log.appendChild(row);
  // 补画完统一刷一次「跳到最新」。askFlatCard 内部把 collapseAsk 的这次同步
  // 关掉了（noPaint），否则每补一条就 toggle 一次 classList。
  if (typeof dtPaintDown === "function") dtPaintDown();
}

/** 清掉分页游标（历史没了 / 换会话时用，别让「加载更早」留着一个假入口）。 */
function dtResetPage() {
  DT.chat.more = false;
  DT.chat.start = 0;
  DT.chat.total = 0;
  DT.chat.anchorH = 0;
  DT.chat.pages = 1;
}

/**
 * 日志区顶部的「加载更早」。
 *
 * 只在前面还有历史时出现（`DT.chat.more`）。首屏只铺最近 DT_PAGE 条，
 * 这条是往回翻的唯一入口 —— 没有它，超过一页的老记录就等于看不到了。
 * 必须在铺消息**之前** append，否则它会跑到最底下。
 *
 * `existing` 是上一次建的那颗（`DT.chat.histMore`）：增量重铺时不能每次新建，
 * 否则用户刚好把鼠标压在按钮上、或者正在等 `dtLoadEarlier` 的回包，节点就被
 * 换掉了。传进来就地改文案，返回同一个元素。
 * 返回 null 表示当前不该有这颗按钮（已经往回翻到最前面了）。
 */
function dtPaintMore(log, existing) {
  if (!log) return null;
  const left = Math.max(0, (DT.chat.total || 0) - (DT.chat.history || []).length);
  if (!DT.chat.more) {
    if (existing && existing.parentNode) existing.remove();
    return null;
  }
  const txt = left ? "\u2191 加载更早（还有 " + left + " 条）" : "\u2191 加载更早";
  let b = existing || null;
  if (!b) {
    b = document.createElement("button");
    b.className = "dt-more";
    b.type = "button";
    b.addEventListener("click", () => dtLoadEarlier(b));
    // 插到最前：追加到末尾就跑到最新消息下面去了
    if (log.firstChild) log.insertBefore(b, log.firstChild);
    else log.appendChild(b);
  }
  if (b.textContent !== txt) b.textContent = txt;
  return b;
}

/**
 * 一条历史消息的稳定身份。
 *
 * 只用来**判断"还是不是同一条"**，不做展示。口径：角色 + 正文长度 +
 * segs 条数 + 末段的身份 + 卡片 / 思考长度 + 有没有 stats。
 *
 * 为什么带上**长度**而不是整段内容：一轮结束后最后一条 assistant 消息是
 * 从"写到一半"变长的（content 涨了、segs 多几段、末尾多出统计行），长度一变
 * 就能判出"这条要重建"，不用把整段正文拿去拼字符串比较（一页 20 条、每条
 * 几万字，每秒拼一遍比 markdown 本身还贵）。
 *
 * **绝对不能带下标**：历史是"最近 DT_PAGE 条"的滑动窗口，每轮结束后端必多
 * 一条消息 → 整页整体前移一格。以前 key 以 `i` 打头，于是同一份内容在新位置
 * 上算出的 key 和旧的永远对不上（实测 same = 0/20），增量重铺一次都没生效过，
 * 交付那一刻照样全量重建 20 条 / 343 个工具段 / 6.7 万字 markdown。
 * 改成纯内容身份后，窗口滑动只表现为"头部多出来一条、尾巴追加一条"，
 * 由 dtPaintChat 的**后缀对齐**把头部那条摘掉即可（md/任务台交付卡顿.md）。
 */
function dtMsgKey(m) {
  if (!m) return ":";
  const segs = Array.isArray(m.segs) ? m.segs : [];
  const last = segs.length ? segKeyOf(segs[segs.length - 1], segs.length - 1) : "-";
  return String(m.role || "")
    + ":" + String(m.content || "").length
    + ":" + segs.length + ":" + last
    + ":" + String(m.card || "").length
    + ":" + String(m.reasoning || "").length
    + ":" + (m.stats ? "s" : "-");
}

/**
 * 一条历史消息 → 一个 `.dt-msg` 行。
 *
 * 整块重铺和增量重铺两处共用这一份：以前是写在 `dtPaintChat` 的循环体里，
 * 加增量路径时必然要复制一遍，而这段有八九个分支（卡片 / segs / 老 trace /
 * 统计行），复制出去两份迟早走偏。
 */
function dtHistRow(m) {
  // 算哪种行只认主界面那份 histKind（30-chat.js）：handoff / inbox 跳过 / user / bot
  // 的分支顺序以前这里另写了一份，inbox 那条就漏了 —— 同一句「中途补充」在主界面
  // 回放时跳过、在任务台却多冒一个气泡。
  const kind = histKind(m);
  if (kind === "skip") {
    // 引擎要求 makeRow 必须返回节点：给一个不占位、不可见的空行。
    // 不能返回 null（histEls 与 histKeys 会错位，增量对齐和摘除全乱），
    // 也不能把它从 history 里剔掉（ui 分页下标由后端给，前端不再重算）。
    const gap = document.createElement("div");
    gap.className = "dt-skip";
    gap.style.display = "none";
    return gap;
  }
  // 人工作业回执：框架事件，一行灰字，不占用户气泡。约定同主界面 addHandoffTo。
  if (kind === "handoff") return dtHandoffNoteRow(m);
  const row = dtMsgRow(kind === "user" ? "user" : "bot");
  if (kind === "user") {
    // 附件正文折叠成一行；正文里提到的文件路径变成可点（点一下在主窗口打开）
    dtUserBubble(row, m.content || "");
  } else {
    // 「一条历史消息该画哪些段」只认主界面那份 messageSegs（30-chat.js）；
    // 「段 → DOM」也交回引擎（dtRowPainter，和主界面 chatSt 同一条路）——
    // 任务台这边只提供样式差异项（dtSegOpts）。
    //
    // 以前两层都各写了一份（dtSegsPainted + 四个 if、dtPaintSegs + dtFillTools），
    // 很快走偏：任务台第 4 分支少半截条件（`!painted` 后直接 `m.content || ""`），
    // 内容为空的老消息会建出一个空气泡；工具折叠口径也要两边各改一次才不漂。
    dtPaintRowSegs(row, messageSegs(m));
    // 思考过程排在这一轮最上面（dtThinkBlock 用 insertBefore firstChild，
    // 铺完段再插也仍在最前）
    if (m.reasoning) dtThinkBlock(row, m.reasoning);
    // 这一轮的用量：后端把 stats 存进历史了，所以刷新 / 重开任务台
    // 之后统计行照样在（以前只有主界面流式那一刻能看到）
    const st = dtStatRow(m.stats);
    if (st) row.appendChild(st);
  }
  return row;
}

/**
 * 往回翻一页历史。
 *
 * 拼在头上再整段重铺（历史是连续的一串，插一条就重排一次 DOM 反而更麻烦），
 * 视野靠 `DT.chat.anchorH` 钉住：记下插入前的 scrollHeight，重铺后按高度差
 * 把 scrollTop 往下推同样的距离 —— 头部长了 N 像素、滚动也跟着 +N，
 * 用户看到的就是"位置没动，上面的内容补出来了"。
 */
async function dtLoadEarlier(btn) {
  if (!DT.chat.more) return;
  const key = dtCurKey();
  const before = DT.chat.start;
  if (!before) return;
  // 「加载更早」是用户主动往回看，不能顺手贴底：切换那一刻的 forceBottom 若还
  // 没来得及清（比如切过来之后就立刻点了加载更早），这里直接清掉。
  DT.chat.forceBottom = false;
  if (btn) { btn.disabled = true; btn.textContent = "加载中…"; }
  let r = null;
  try {
    r = await api("/api/session?sid=" + encodeURIComponent(DT.chat.sid || "")
                  + "&before=" + before + "&tail=" + DT_PAGE,
                  undefined, { ws: DT.chat.ws });
  } catch (e) { r = null; }
  // 期间用户可能已经切到别的会话：这份结果作废，别往新会话里拼
  if (dtCurKey() !== key) return;
  if (!r) { dtPaintChat(true); return; }        // 失败：按钮恢复成可点
  const older = r.history || [];
  // 后端保证这一页从 user 开始（ui_slice 会把半轮的 assistant 让掉），
  // 所以直接拼在头上不会出现"没有提问的回答"。
  DT.chat.history = older.concat(DT.chat.history || []);
  const ui = r.ui || {};
  DT.chat.start = (typeof ui.start === "number") ? ui.start : 0;
  DT.chat.total = (typeof ui.total === "number") ? ui.total : (DT.chat.total || 0);
  // 回空页还留着 more 会变成"点了没反应"的死按钮
  DT.chat.more = !!ui.has_more && older.length > 0;
  // 记下页数：这一轮结束重拉历史时会按它要多倍，不会把刚翻出来的收回去
  if (older.length) DT.chat.pages = (DT.chat.pages || 1) + 1;
  const log = $("dtLog");
  if (log) DT.chat.anchorH = log.scrollHeight || 1;
  dtPaintChat(true);
}

/**
 * 实时那一行画完之后的任务台专属部分：临时状态提示 / 思考块 / 生成光标。
 *
 * 段结构（正文段、工具折叠、阶段行）由 02-segs-paint.js 统一铺，这里只补
 * 任务台自己那几块东西 —— 主界面同一位置换成它的停靠位与提示条。
 */
function dtChatTail(el) {
  // 临时状态提示（「校验中…」）：交付前的核对是同步的（前端全量检查
  // 2.7~3.1 秒 + 扫版本库），那两三秒里这一轮一个事件都不来。不摆一行字，
  // 任务台上看起来就是「跑着跑着不动了」—— 其实它在核对，没卡。
  // 后端一有真事件就把它清掉（见 web_agent 的 _chat_live_reset），所以这行会自己消失。
  // notice（压缩上下文 / 附带文件）优先于 busy：busy 是每秒轮询来的兜底稿，
  // notice 是 SSE 里正在发生的事，更具体。正文一开始来就清掉（见 bump）。
  const busyTxt = DT.chat.notice || DT.chat.busy || "";
  let busyEl = el.querySelector(".dt-busy");
  if (busyTxt) {
    if (!busyEl) {
      busyEl = document.createElement("div");
      busyEl.className = "dt-busy";
      el.appendChild(busyEl);
    }
    if (busyEl.textContent !== busyTxt) busyEl.textContent = busyTxt;
  } else if (busyEl) {
    busyEl.remove();
  }
  // 思考过程：思考期间**挪到输入框上方的停靠位**，钉着不跟日志滚；
  // 思考一结束归位到这一轮最上面（和主界面同一套规矩）。
  const rsn = DT.chat.reasoning || "";
  if (rsn) {
    const dock = $("dtThinkDock");
    let t = (dock && dock.querySelector(".think")) || el.querySelector(".think");
    if (!t) {
      t = document.createElement("div");
      t.className = "think";      // 默认折叠，标题里给「思考中…」
      t.innerHTML = '<div class="think-h"></div><pre class="think-body"></pre>';
      // 同上：滚轮归块自己，别把日志区滚走
      thinkBindScroll(t);
      t.querySelector(".think-h").addEventListener("click", () => {
        t.classList.toggle("open");
        // 展开一律贴到最新 —— 以前只在「还在流」（dtThinking）时才贴，
        // 于是思考已经结束的块点开后停在第一行，用户报的就是这个。
        if (t.classList.contains("open")) thinkScrollEnd(t);
        else t._follow = false;
        dtThinkHead(t, DT.chat.reasoning || "", dtThinking());
      });
      el.insertBefore(t, el.firstChild);
    }
    // 还在想（reasoning 最近 5s 内还在长）—— 只有这时候标题才是「思考中…」，
    // 块也才钉在输入框上方的停靠位；工具空跑超过窗口就自动归位折叠。
    const live = dtThinking();
    const inDock = dock && t.parentNode === dock;
    const moved = (live && !inDock) || (!live && inDock);
    if (live && dock) {
      if (!inDock) dock.appendChild(t);
    } else if (inDock) {
      el.insertBefore(t, el.firstChild);
    }
    const tb = t.querySelector(".think-body");
    if (tb.textContent !== rsn) {
      // 跟随状态由用户动作决定（展开置 true，滚一下就置 false），不再用几何
      // 阈值猜：`textContent = rsn` 整体重写会把 scrollTop 打回 0，非跟随态
      // 从此永远判「没贴底」，内容再也不跟 —— 与主界面 paintThinking 同一套。
      // 非跟随：先记住位置，写完原样恢复；跟随：才贴到最新。
      const keep = t.classList.contains("open") && !t._follow ? tb.scrollTop : 0;
      tb.textContent = rsn;
      if (t.classList.contains("open")) {
        if (t._follow) thinkScrollEnd(t);
        // 裸写即可：落点是不是「到底」由 thinkBindScroll 的 scroll 监听按几何
        // 自己收敛（< 8px 就恢复跟随），不再需要 `_progTop` 打招呼。
        else tb.scrollTop = keep;
      }
    }
    // 刚搬进停靠位：重插会把内部滚动清零，跟随态的话再贴回最新一次
    if (moved && live && t.classList.contains("open") && t._follow) thinkScrollEnd(t);
    dtThinkHead(t, rsn, live);
    if (dock) dock.classList.toggle("hidden", !dock.children.length);
  }

  // 生成中的光标：只挂在**最后一段**正文末尾（和主界面 .bubble .cursor 同款）。
  //
  // 以前是「最后一段没有就补一个」，从头到尾没有 remove。而增量渲染
  // （下面 segs 那段，每来一段新正文就新建一个 .dt-body 气泡）会让段数一直涨：
  // 模型每调工具前写一句旁白就多一段 → 每多一段就多留一个 cursor，上一段的
  // 没人清 → 十几个 7×15 的蓝方块同时 blink，就是用户截图那一屏。
  //
  // 现在每帧**先清后补**：非最后一段里的 cursor 一律摘掉；这一轮已经结束时
  // 全清（以前收尾那一帧补的那个会一直留着，停下后还在闪）。
  const bodies = el.querySelectorAll(".dt-body");
  const lastBody = DT.chat.running ? bodies[bodies.length - 1] : null;
  for (const c of el.querySelectorAll(".dt-body .cursor")) {
    if (!lastBody || c.parentNode !== lastBody) c.remove();
  }
  if (lastBody && !lastBody.querySelector(".cursor")) {
    const c = document.createElement("span");
    c.className = "cursor";
    lastBody.appendChild(c);
  }
}

/**
 * 任务台的渲染差异项：节点构造和滚动策略都在本文件，引擎只管结构。
 *
 * 与行级引擎（`dtRowPainter`）共用的部分走 `dtSegOpts`，这里只补面板级才有的
 * 东西（滚动、行构造、粘底、补画）。以前这些差异项被抄了两份（`dtPaintSegs`
 * 一份、这里一份），改一处忘一处就是两边样式对不上。
 */
const dtPainter = segsPainter(Object.assign(dtSegOpts(DT.chat, () => $("dtLog")), {
  curKey: () => dtCurKey(),
  msgKey: (m) => dtMsgKey(m),
  msgShift: DT_MSG_SHIFT,
  makeRow: (m) => dtHistRow(m),
  makeMore: (log, old) => dtPaintMore(log, old),
  makeLiveRow: () => dtMsgRow("bot"),
  nearBottom: (log) => dtNearBottom(log),
  pinHook: (log) => dtPinHook(log),
  pinBottom: (log, light) => dtPinBottom(log, light),
  restoreView: (log, snap) => dtRestoreView(log, snap),
  clearDock: () => {
    const d = $("dtThinkDock");
    if (d) {
      d.textContent = "";
      d.classList.add("hidden");
    }
  },
  clearTransient: (log) => {
    for (const n of Array.from(log.querySelectorAll(".dt-ask-replay, .dt-inject"))) n.remove();
  },
  afterHistory: (log) => askReplayBoard(log),
  afterLive: (el) => dtChatTail(el),
  afterAll: () => dtPaintDown(),
}));

/** 把历史 + 「正在写的正文」铺进日志区。`reset` 为假时只追加/更新尾部。 */
function dtPaintChat(reset) {
  dtPainter.paint(reset);
}

/** 判定类型的中文名：老会话的 stages 里带 kind（code / doc / query / ask），
 *  新的一轮不再产生 —— 阶段流程自己就是判定，不需要模型先报一个。 */
const DT_KIND = { code: "代码", doc: "文档", query: "查询", ask: "询问" };

/** 画流程进度条：走过的点亮、当前的高亮、打回过的标出来。
 *
 *  `data.stages` 是**历史**（含每一段耗时和 back 次数），`data.stage` 是当前步。
 *
 *  这里以前是「固定 4 格 + 按 id 去重」：打回后 loop 会再出现一次，于是只看
 *  最后一次所在的格子，用户看到的轨迹永远是 评审 › 执行 › 校验 › 交付，
 *  "中间被驳回重来"整段消失 —— 实际发生的是 操作1 → 打回 → 操作1 → 操作2，
 *  界面上却显示成 操作1 → 操作2，看起来像漏了一步。
 *
 *  现在改成**按 stages 历史顺序平铺**：同一阶段出现几次就画几个格子，打回
 *  （id=back）是独立的一格，夹在两段执行之间。后端已经把 id=back 作为独立
 *  阶段推进账本了（见 _deliver 的打回分支），所以这里直接按顺序画即可。
 */
function dtPaintStage(data) {
  const box = $("dtStage");
  if (!box) return;
  const stages = (data && Array.isArray(data.stages)) ? data.stages : [];
  const cur = (data && data.stage) || {};
  const running = !!(data && data.running);
  // 跑完之后**不再收起**：它记录的是"这一轮走了哪些流程"，属于结果的一部分。
  // 以前这里 `!running` 就 hidden + 清空，于是任务台一交付，整条轨迹（含打回
  // 重来的那几格）瞬间消失，用户只看到最后一句结论，无从回溯到底做了什么。
  // 现在改成收尾形态：全格置为已完成，末尾补一个总耗时，并允许折叠。
  if (!stages.length) {
    // 这一轮已经收尾、后端账本清空了 stages —— 但用户要看的是"刚才走过哪些
    // 流程"，所以**固定显示上一轮的轨迹**，直到下一次任务开始才换掉。
    // 以前这里直接 hidden + 清空，交付一瞬整条轨迹消失，只剩一句结论。
    const old = DT.chat.stageKeep;
    if (old && old.length) {
      dtPaintStage({ stages: old, stage: {}, running: false, kept: true });
    } else {
      box.classList.add("hidden");
      box.innerHTML = "";
      DT.chat.stageSig = "";
    }
    return;
  }
  // 还在跑：把这轮的 stages 记成快照，等它结束后接着显示（上面的分支用）
  if (running) DT.chat.stageKeep = stages;
  const backs = stages.filter((s) => s.id === "back" || s.back).length;
  // kept：画的是"上一轮留下的快照"，不是正在跑的这一轮。进 sig 一起判等，
  // 否则同一份 stages 从 running 变 kept 时 sig 不变、画面不更新。
  const kept = !!(data && data.kept);
  const sig = stages.map((s) => s.id + "@" + (s.t || 0) + (s.back || 0)
    + (s.out || 0)).join(",")
    + "|" + (cur.id || "") + "|" + backs + "|" + (stages.length || 0)
    + "|" + (running ? "R" : "D") + "|" + (kept ? "K" : "");
  if (sig === DT.chat.stageSig) return;   // 一秒一次轮询，没变就别重画
  DT.chat.stageSig = sig;

  box.classList.remove("hidden");
  box.innerHTML = "";

  // 收尾后的标题行：让人知道这是一条"已完成"的轨迹，可以点开/收起。
  // 运行中不显示标题（进度条本身就是标题）。
  if (!running) {
    const head = document.createElement("div");
    head.className = "dt-stage-head";
    const total = stages.reduce((a, s) => a + (Number(s.out) || 0), 0);
    // kept 是"上一轮留下的快照"：标题点明是上一次任务，别让人误以为是当前这轮
    head.textContent = (kept ? "上一轮流程" : "流程已完成")
      + (backs ? "（打回 " + backs + " 次）" : "")
      + " · 共 " + Math.max(1, Math.round(total)) + "s"
      + (DT.chat.stageFold ? " ▸" : " ▾");
    head.title = "点一下折叠/展开这条流程轨迹";
    head.addEventListener("click", () => {
      DT.chat.stageFold = !DT.chat.stageFold;
      DT.chat.stageSig = "";       // 强制重画（折叠状态变了，sig 不变也得重来）
      dtPaintStage({ stages: stages, stage: cur, running: false, kept: kept });
    });
    box.appendChild(head);
    if (DT.chat.stageFold) return;   // 折叠：只留标题行
  }
  // 同一个 id 的第几次出现：用来给重复的「执行」加序号，读起来才分得清
  const seen = {};
  stages.forEach((s, idx) => {
    const id = s.id || "";
    seen[id] = (seen[id] || 0) + 1;
    // 收尾后没有"当前步"：running 为 false 时一律不标 now，
    // 否则最后一格会一直挂着「▸ 交付 0s」的跑动形态，看着像还没结束。
    const isCur = running && idx === stages.length - 1 && (cur.id || "") === id;
    const isBack = (id === "back");
    // 判定标签：后端在 recon / loop 上带 kind（code / doc / query / ask）。
    // 只标「评审」「执行」看不出这轮到底在改代码还是在查东西，尤其
    // ask → code 这种升级，用户需要看到"评审当时判的是 ask，执行按 code 跑"。
    const kind = s.kind ? (DT_KIND[s.kind] || s.kind) : "";
    const label = (s.label || id) + (kind ? "(" + kind + ")" : "");
    const chip = document.createElement("span");
    chip.className = "dt-stage-item";
    if (isBack) chip.classList.add("back");
    if (isCur) chip.classList.add(isBack ? "back-now" : "now");
    else chip.classList.add("done");
    // 重复出现（打回后重跑）标个 ×2 / ×3，否则连着两个「执行」看不出区别
    const dup = (seen[id] > 1 && !isBack) ? " ×" + seen[id] : "";
    // 耗时：当前步按"从进入到现在"算（后端给的是秒级浮点）；已完成
    // 的格子改用 out（进入→离开的时长），否则结束后每一格都显示 0s。
    let extra = "";
    if (isCur && cur.t) {
      extra = " " + Math.max(0, Math.round(Date.now() / 1000 - cur.t)) + "s";
    } else if (!isCur && Number(s.out) > 0) {
      extra = " " + Math.round(Number(s.out)) + "s";
    }
    chip.textContent = (isCur && !isBack ? "▸ " : "") + label + dup + extra;
    // 打回那格把原因挂在 title 上：进度条位置窄，正文塞不下，鼠标停一下能看到
    if (isBack && s.reason) chip.title = s.reason;
    box.appendChild(chip);
    if (idx < stages.length - 1) {
      const sep = document.createElement("span");
      sep.className = "dt-stage-sep";
      sep.textContent = "›";
      box.appendChild(sep);
    }
  });
  if (backs) {
    const b = document.createElement("span");
    b.className = "dt-stage-back";
    b.textContent = "已打回 " + backs + " 次";
    box.appendChild(b);
  }
}

/** 账本里的一个数：没同步过（负数）就发空串，后端当作"没带" → 回全量。 */
function dtLiveNum(v) {
  const n = Number(v);
  return n >= 0 ? String(n) : "";
}

/** 记下后端发回来的账本（下一拍原样带回去）。 */
function dtLiveBook(d) {
  DT.chat.sn = Number(d.sn) || 0;
  DT.chat.off = Number(d.off) || 0;
  DT.chat.tx = Number(d.tx) || 0;
  DT.chat.rlen = Number(d.rlen) || 0;
  DT.chat.rx = Number(d.rx) || 0;
}

/** 账本清零：换会话 / 新一轮 / 收尾都要清，否则下一拍会拿着上一轮的号去追。 */
function dtLiveReset() {
  DT.chat.sn = -1;
  DT.chat.off = -1;
  DT.chat.tx = -1;
  DT.chat.rlen = -1;
  DT.chat.rx = -1;
  // 思考时间窗跟着账本一起清：新一轮 / 换会话时留着上一轮的打点，会让刚开始
  // 的这一轮凭 5s 前的旧时间戳被判成「正在思考」。
  DT.chat.rAt = 0;
}

/**
 * 增量补丁 → 本地镜像（DT.chat.segs / live / reasoning）。
 *
 * 后端的短格式：seg 追加一段 / cat 末尾那段正文又长了 / set 覆盖某段字段
 * （工具行的 args、result、run 都是这么回填的）/ pop 末尾那段被撤掉。
 * 正文和思考过程走「尾巴」：textMore / reasoningMore 追加，textFull /
 * reasoningFull 整体替换（偏移作废时后端才发全文）。
 */
function dtLivePatch(d) {
  const segs = Array.isArray(DT.chat.segs) ? DT.chat.segs : (DT.chat.segs = []);
  for (const p of (d.p || [])) {
    if (!p) continue;
    if (p.op === "seg") {
      segs.push(p.s || {});
    } else if (p.op === "cat") {
      const s = segs[p.i];
      if (s) s.text = (s.text || "") + (p.t || "");
    } else if (p.op === "set") {
      const s = segs[p.i];
      if (s && p.f) Object.assign(s, p.f);
    } else if (p.op === "pop") {
      segs.pop();
    }
  }
  if (typeof d.textFull === "string") DT.chat.live = d.textFull;
  else if (typeof d.textMore === "string") {
    DT.chat.live = (DT.chat.live || "") + d.textMore;
  }
  // 打点只看「真的长出新字」：空的 More 不算一拍（后端在工具空跑期间照样发包），
  // 不挡住就会把思考块永远钉在停靠位上。
  if (typeof d.reasoningFull === "string") {
    if (d.reasoningFull !== DT.chat.reasoning) DT.chat.rAt = Date.now();
    DT.chat.reasoning = d.reasoningFull;
  } else if (typeof d.reasoningMore === "string" && d.reasoningMore) {
    DT.chat.reasoning = (DT.chat.reasoning || "") + d.reasoningMore;
    DT.chat.rAt = Date.now();
  }
  dtLiveBook(d);
}

async function dtPollChat() {
  const sid = DT.chat.sid;
  if (!sid) return;
  // 记下发起这次轮询时的**会话键**（工作区 + sid）：只比 sid 的话，切到另一个
  // 工作区的同名会话时这份结果会被当成"还在这个会话上"，把别人的正文铺进来。
  const myKey = dtCurKey();
  // 正文轮询分频：**正在生成**时才 1s（正文在长、耗时秒数要走），空闲 3s
  // 就够 —— 它只是用来发现"别处又开跑了"。dtTick 空闲时本来就是 3s，这里
  // 再挡一次是因为只要**别的**会话在跑，整轮就会回到 1s，而当前这个会话
  // 可能早就停了，没必要一秒拉一次它的全文（上限 120KB 的 text + 300 段）。
  // 切了会话就从"没拉过"算起，别让上一个会话的时间戳把首帧往后拖。
  if (DT.chat.pollKey !== myKey) {
    DT.chat.pollKey = myKey;
    DT.chat.pollAt = 0;
  }
  const gap = DT.chat.running ? 1000 : 3000;
  const nowMs = Date.now();
  if (DT.chat.pollAt && nowMs - DT.chat.pollAt < gap) { dtHead(); return; }
  DT.chat.pollAt = nowMs;
  let data = null;
  try {
    // 显式传 `DT.chat.ws || ""`：为空时是**空串**（不是 undefined），
    // api() 就不会把它回落成任务台窗口自己的活动根（= gu），后端
    // pending_asks 也按 fail-closed 返回空 —— 题不会串过来，正文照常刷新。
    // 以前这里传 undefined：空 ws 被悄悄补成 gu，再叠上后端「用发起方 ws
    // 兜底过滤」，正好合成一条链，把 web 的题画到了 gu 上。
    // 不在这儿早退（方案原本这么写）：真不发轮询，正文/轨迹也跟着停，
    // 看起来像会话死了 —— 让后端 fail-closed 挡住题，代价更小。
    // 带上当前已经画到哪一版（seq）：后端见 seq 没变且这一轮已结束，就只回
    // 「没变」，不重传上限 120KB 的正文和最多 300 段的 segs。`-1`（刚切会话）
    // 表示没同步过，后端按"没带"处理。
    data = await api("/api/chat/live?sid=" + encodeURIComponent(sid)
                     + "&seq=" + (Number(DT.chat.seq) >= 0 ? DT.chat.seq : "")
                     // 增量账本：后端上一拍自己发下来的号，原样带回去。一个都
                     // 不带（首次 / 刚切会话）→ 后端回全量快照，顺带把号发回来。
                     + "&sn=" + dtLiveNum(DT.chat.sn)
                     + "&off=" + dtLiveNum(DT.chat.off)
                     + "&tx=" + dtLiveNum(DT.chat.tx)
                     + "&rlen=" + dtLiveNum(DT.chat.rlen)
                     + "&rx=" + dtLiveNum(DT.chat.rx),
                     undefined, { ws: DT.chat.ws || "" });
  } catch (e) { return; }
  if (!data) return;
  // 请求在飞的这一秒里用户可能已经切到别的会话：这份是**上一个**会话的
  // 运行态和正文，写进来就把界面串了
  if (dtCurKey() !== myKey) return;
  const wasRunning = DT.chat.running;
  DT.chat.running = !!data.running;
  // 后端说「和你手上那一版一模一样」（unchanged）：响应里没有 text / stage /
  // segs，只剩 running=false 和待答项。这时候**一个都别拿去画** —— 尤其是
  // dtPaintStage，喂它一份没有 stages 的空对象会把进度条清掉。下面 asks 那段
  // 照跑：待答项本来就不随正文变，是每秒补画一次的。
  const unchanged = !!data.unchanged;
  // 流程进度条跟着每次轮询刷新：stage 变化时后端会 +1 seq，但"这一步跑了多久"
  // 是随时间涨的，所以**每轮都画**（内部按 sig 判等，没变就不动 DOM）。
  if (!unchanged) dtPaintStage(data);
  // 待办清单：模型调一次 todo 就变，和正文/进度条无关 —— 所以这里**不带
  // !unchanged 条件**（后端在 unchanged 那拍也把 todo 塞回来了）。判等交给
  // dtPaintTodo，没变就不动 DOM。
  // `[]` 和「读不到」必须分开：后端解析不出工作区时带的是 null（见 _live_extras
  // 的 todo 字段），这时**不能**拿一份空清单去覆盖已有内容 —— 那会表现为清单
  // 每隔一拍闪一下消失。只有明确的数组（哪怕空）才是"这个会话确实没有清单"。
  if (Array.isArray(data.todo)) dtPaintTodo(data.todo, DT.chat.sid, DT.chat.ws);
  // 模型正在等用户点选项：ask 事件是走 SSE 的，这个窗口只轮询，收不到 ——
  // 不在这里补画，用户看到的就是「生成中」一直不动，直到后端超时（以前
  // 就是这个表现，看着像卡死）。renderAsk 内部按 ask.id 去重，重复画安全。
  // 画之前再核一遍归属：后端已经按 ws/sid 过滤过了，这一层不能省 ——
  // 后端漏传 ws 时过滤会整体失效（以前就是这样，题库直接推给了所有窗口）。
  //
  // **缺 ws 就不画（fail-closed）**，不再是「字段缺失时照画」。这条是补画：
  // 它把后端所有待答项一次摊到当前会话上，判不出归属就可能往别人的会话塞卡。
  // 真属于这个会话的那张由 SSE 画（那条有确定的 myKey，见下面的 obj.ask 分支）。
  const askWs = dtWsKey(DT.chat.ws);
  const askSid = String(DT.chat.sid || "");
  // 这一圈以前是哑的：题没画出来，界面上只表现为「生成中」一直转，事后完全
  // 分不清是后端没给、还是被下面哪一条判据挡掉了。留一条汇总痕，带上是哪条
  // 判据挡的（skip），下次直接搜 `dt.ask`。
  const askList = (data.asks || []);
  let askDrawn = 0;
  const askWhy = [];
  for (const ask of askList) {
    if (!ask) { askWhy.push("null"); continue; }
    if (!ask.ws) { askWhy.push("no-ws"); continue; }
    if (dtWsKey(ask.ws) !== askWs) { askWhy.push("ws-mismatch"); continue; }
    if (ask.sid !== undefined && String(ask.sid) !== askSid) { askWhy.push("sid-mismatch"); continue; }
    dtAskRow(ask);
    askDrawn += 1;
  }
  // **必须限频**：dtTick 空闲 3s、有会话在跑时 1s 一拍，同一张画不出来的卡会
  // 连续几十拍重复命中。所以只在「确有代答项」且「本拍结论与上拍不同」时打
  // 一条汇总（不逐条打，也不在没题的空拍打）；题消失后把签名清掉，下次再来
  // 题能重新记一条。
  if (askList.length) {
    const askSig = askList.length + "|" + askDrawn + "|" + askWhy.join(",")
      + "|" + askWs + "|" + askSid;
    if (askSig !== DT.askLogSig) {
      DT.askLogSig = askSig;
      if (typeof rtLog === "function") {
        rtLog("dt.ask", "任务台补画", {
          dtWs: askWs, dtSid: askSid,
          asks: askList.length, drawn: askDrawn, skip: askWhy.join(","),
        });
      }
    }
  } else if (DT.askLogSig) {
    DT.askLogSig = "";
  }
  // 人工作业卡片：同样靠这里补画（SSE 这个窗口收不到）。
  // 归属判据和上面一问一模一样：ws 对不上就不画（fail-closed）。
  for (const ho of (data.handoffs || [])) {
    if (!ho || !ho.id || !ho.ws) continue;
    if (dtWsKey(ho.ws) !== askWs) continue;
    if (ho.sid !== undefined && String(ho.sid) !== askSid) continue;
    dtHandoffRow(ho);
  }
  // 到点提醒（"该接听了 / 该挂了"）：后端 tick 出来的，不经过模型
  if (typeof noticeHandoffDue === "function") {
    noticeHandoffDue(data.handoff_due || []);
  }
  // trace 和正文不一定同步变（工具调用期间没有 delta），所以分开比
  // trace / segs 都随 seq 一起推（后端每个工具事件也 +1），比一次就够了
  if (data.inc) {
    // 增量：后端只发了这一拍新长出来的那点东西（补丁 + 正文/思考的尾巴），
    // 直接补到本地镜像上 —— 不再 JSON.parse 上百 KB、不再重建几十个段对象。
    // 「还在跑才当成正在写的正文」这条规则照样成立：收尾那一拍把 live 清掉，
    // 下一拍的 wasRunning 分支会去拉历史。
    dtLivePatch(data);
    DT.chat.seq = data.seq;
    if (!DT.chat.running) {
      DT.chat.live = "";
      DT.chat.reasoning = "";
    }
    dtPaintChat(false);
  } else if (data.seq !== DT.chat.seq) {
    DT.chat.seq = data.seq;
    // 只在**还在跑**的时候才把后端缓冲当成"正在写的正文"。这一轮已经结束时，
    // 正文和轨迹都已经进历史了；再塞进 live，dtPaintChat 会在历史下面
    // **再画一条一模一样的回复** —— 用户看到的就是"同一句话回了两遍"。
    // （后端 /api/chat/live 结束后仍保留 text，方便迟到的窗口补看，
    //   所以这个判断留给前端做。）
    DT.chat.live = data.running ? (data.text || "") : "";
    const rFull = data.running ? (data.reasoning || "") : "";
    // 回落全量那一拍也要打点：否则刚接上（或账本是 -1）时 reasoning 一屏内容
    // 却被判成「思考已停」，块立刻归位折叠。
    if (rFull !== DT.chat.reasoning) DT.chat.rAt = Date.now();
    DT.chat.reasoning = rFull;
    DT.chat.trace = data.running ? (data.trace || "") : "";
    DT.chat.segs = (data.running && Array.isArray(data.segs)) ? data.segs : [];
    // 临时状态提示（「校验中…」）：交付前的核对是同步的，那两三秒里后端
    // 发不出任何真事件，任务台不接着一行就只剩"转圈不动"（见 dtPaintChat）
    DT.chat.busy = data.running ? (data.busy || "") : "";
    // 全量里也带着账本：记下来，下一拍就只剩增量了
    dtLiveBook(data);
    dtPaintChat(false);
  }
  if (wasRunning && !DT.chat.running) {
    // 这一轮写完了：把正文换成正式历史（带工具行之外的东西都在里面）
    DT.chat.live = "";
    DT.chat.trace = "";
    DT.chat.reasoning = "";
    DT.chat.segs = [];
    DT.chat.busy = "";
    // segs 都清空了，账本必须一起清：留着旧号会让下一拍带上一轮的 sn 去追，
    // 后端判"追不上"回落全量 —— 白传一次上百 KB
    dtLiveReset();
    await dtLoadHistory(sid, DT.chat.ws);
    if (dtCurKey() === myKey) dtPaintChat(true);
  }
  dtHead();
}

// ---------------------------------------------------------------------------
// 发送排队（和主界面 #sendQueue 同一套意思，见 30-chat.js 的「发送排队」）
// ---------------------------------------------------------------------------
// 以前这个窗口遇到「同一会话还在生成」只回一句提示就把消息丢了 —— 用户打的字
// 还在输入框里，但按回车毫无进展。主界面早就有排队，任务台却没有：聊天搬到这个
// 窗口之后，排队功能看起来就"消失"了。
// 队列挂在 sid 上（主界面挂在标签上，同一个道理）：切到别的会话看到的是那个
// 会话自己的队列，不会串。
let DT_Q_SEQ = 0;

function dtQueuePush(key, text, files) {
  if (!key) return null;
  const q = DT.chat.q[key] || (DT.chat.q[key] = []);
  const item = { id: "dq" + (++DT_Q_SEQ), text: text || "", files: (files || []).slice() };
  q.push(item);
  return item;      // 调用方要拿它标 urgent（打断重来那条）
}

/** 队列条：只画**当前会话**的队列。 */
function dtQueueRender() {
  const box = $("dtQueue");
  if (!box) return;
  const q = DT.chat.q[dtCurKey()] || [];
  if (!q.length) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.classList.remove("hidden");
  box.innerHTML = "";

  const head = document.createElement("div");
  head.className = "dt-q-head";
  head.textContent = "排队中 " + q.length + " 条（这轮结束后自动发送）";
  box.appendChild(head);

  q.forEach((it, idx) => {
    const row = document.createElement("div");
    row.className = "dt-q-row";
    const n = document.createElement("span");
    n.className = "dt-q-n";
    // 标了「立即发送」的那条用箭头代替序号：这一轮停完就发它，不是按序排的
    n.textContent = it.urgent ? "⏫" : (idx + 1) + ".";
    if (it.urgent) row.classList.add("urgent");
    const tx = document.createElement("span");
    tx.className = "dt-q-text";
    tx.textContent = (it.text || "").replace(/\s+/g, " ")
      || ("（" + (it.files || []).length + " 个附件）");
    tx.title = it.text || "";

    const acts = document.createElement("span");
    acts.className = "dt-q-acts";
    const mk = (label, cls, fn) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = label;
      if (cls) b.className = cls;
      b.addEventListener("click", fn);
      acts.appendChild(b);
    };
    mk("立即发送", "", () => dtQueueSendNow(it.id));
    // 「插入」和「立即发送」是两条不同的路：立即发送＝**停掉**这一轮重发，
    // 插入＝这一轮照跑，只在下一步之前把这句话告诉它（后端 /api/chat/say）。
    // 以前只有前者，用户想补充一句就只能打断重来。
    mk("插入", "", () => dtQueueInject(it.id));
    mk("编辑", "", () => dtQueueEdit(it.id));
    mk("取消", "danger", () => dtQueueDrop(it.id));

    row.appendChild(n);
    row.appendChild(tx);
    row.appendChild(acts);
    box.appendChild(row);
  });
}

function dtQueueDrop(id) {
  const q = DT.chat.q[dtCurKey()];
  if (!q) return;
  const i = q.findIndex((x) => x.id === id);
  if (i < 0) return;
  q.splice(i, 1);
  dtQueueRender();
  toast("已取消这条排队");
}

/** 编辑 = 拿回输入框改；输入框里已有草稿时把草稿压回队首，不覆盖。 */
function dtQueueEdit(id) {
  const q = DT.chat.q[dtCurKey()];
  if (!q) return;
  const i = q.findIndex((x) => x.id === id);
  if (i < 0) return;
  const ip = $("dtInput");
  const draft = ip ? ip.value.trim() : "";
  const item = q.splice(i, 1)[0];
  if (draft) {
    q.unshift({ id: "dq" + (++DT_Q_SEQ), text: draft, files: S.attachments.slice() });
    S.attachments = [];
    dtRenderAttn();
  }
  if (ip) {
    ip.value = item.text || "";
    ip.style.height = "auto";
    ip.focus();
  }
  if ((item.files || []).length) {
    S.attachments = item.files.slice();
    dtRenderAttn();
  }
  dtQueueRender();
}

/**
 * 把一条排队消息摆进输入框并发出去。
 *
 * 只在**还看着这个会话**、且输入框里没有草稿时才借用输入框（这样用户能看到
 * 自己刚被发的是什么）。切走了 / 有草稿时不再塞回队首干等 —— 那条路只会让
 * 队列卡死到用户下次切回来为止，现在改成直接发：条目自带 text/files，不碰
 * 输入框，草稿和别的会话都不受影响。
 */
function dtQueuePlay(key, item) {
  const ip = $("dtInput");
  const canUseInput = dtCurKey() === key && ip && !ip.value.trim();
  if (canUseInput) {
    ip.value = item.text || "";
    ip.style.height = "auto";
    if ((item.files || []).length) {
      S.attachments = item.files.slice();
      dtRenderAttn();
    }
    dtQueueRender();
    // 出队必须带 "dequeue"：不带的话，服务端那一下可能还报 running（刚收尾），
    // 会被当成"人按了回车"重新塞回队列，队列原地打转永远发不出去。
    dtSendChat("dequeue");
    return;
  }
  dtQueueSendDirect(key, item);
}

/**
 * 直接把队列条目发出去，不借输入框。
 *
 * 用于「用户正在看别的会话」或「输入框里已经有草稿」的场合：那种时候以前是把
 * 条目塞回队首干等，于是这一轮结束后队列完全不动 —— 用户报的「排队后上一轮
 * 结束没有自动发」就是这条。dtSendChat 只从输入框取文本，所以这里临时把输入框
 * 换成条目内容、发完再还回去（发送那一刻的读取在 dtSendChat 开头是同步的，
 * 不会被用户打字插进来）。
 */
function dtQueueSendDirect(key, item) {
  const ip = $("dtInput");
  if (!ip) return;
  const savedText = ip.value;
  const savedAttn = S.attachments.slice();
  const savedKey = dtCurKey();
  const savedWs = DT.chat.ws, savedSid = DT.chat.sid;
  // 立刻占住：不然下一拍泵还会对这个会话再出队一条，两条并发撞后端 busy。
  // 用独立的集合而不是 sendingSet —— 那个由 dtSendChat 自己按 myKey 管，
  // 混着用会在它的 finally 之后被这里再删一次，把后来者的锁也删掉。
  DT_Q_SENDING.add(key);
  // 这一轮的正文不许铺进窗口：用户此刻看的是别的会话。抑制标记会让 dtSendChat
  // 内部的 mine() 判成 false，正文走后台缓冲，切过去时由历史拉取补上。
  if (key !== savedKey) DT_Q_SUPPRESS.add(key);
  if (key !== savedKey) {
    const parts = String(key || "").split("|");
    DT.chat.ws = parts[0] || DT.chat.ws;
    DT.chat.sid = parts[1] || DT.chat.sid;
  }
  ip.value = item.text || "";
  S.attachments = (item.files || []).slice();
  dtQueueRender();
  Promise.resolve(dtSendChat("dequeue")).finally(() => {
    // 还原现场：草稿、附件、当前会话都放回去，用户看不到我们借用过
    if (dtCurKey() === savedKey) {
      ip.value = savedText;
      S.attachments = savedAttn;
      dtRenderAttn();
    }
    DT.chat.ws = savedWs;
    DT.chat.sid = savedSid;
    DT_Q_SENDING.delete(key);
    DT_Q_SUPPRESS.delete(key);
    dtQueueRender();          // 队列条按"现在真正在看哪个会话"重画
  });
}

//: dtQueueSendDirect 正在发的会话键（和 dtSendChat 自己的 sendingSet 分开）
const DT_Q_SENDING = new Set();
//: 这一段正文别铺进窗口（用户此刻看的是别的会话）
const DT_Q_SUPPRESS = new Set();

// ---------------------------------------------------------------------------
// 队列泵
// ---------------------------------------------------------------------------
// 上面几处 drain 都只在「这一轮刚收尾」这一下被调用。刷新过窗口、或者这一轮
// 是主界面 / 另一个窗口发起的，这个窗口根本没有 finally 可走，队列就一直躺着。
// 泵每拍检查一遍所有会话的队列，谁闲着谁发。
let DT_Q_PUMP = 0;
let DT_Q_BUSY = false;

function dtPumpQueues() {
  if (DT_Q_BUSY) return;
  DT_Q_BUSY = true;
  try {
    for (const key of Object.keys(DT.chat.q || {})) {
      const q = DT.chat.q[key];
      if (!q || !q.length) continue;
      if (DT.chat.sendingSet.has(key)) continue;
      if (DT_Q_SENDING.has(key)) continue;
      if (key === dtCurKey() && DT.chat.running) continue;
      const bg = DT.chat.bg[key];
      if (bg && bg.running) continue;
      // 挑哪一条和 dtQueueDrain 一致（urgent 优先）
      const i = q.findIndex((x) => x.urgent);
      dtQueuePlay(key, (i >= 0) ? q.splice(i, 1)[0] : q.shift());
    }
  } catch (e) { /* 泵不能把界面搞崩 */ }
  DT_Q_BUSY = false;
}

function dtQueueStartPump() {
  if (DT_Q_PUMP) return;
  DT_Q_PUMP = setInterval(dtPumpQueues, 1200);
}

dtQueueStartPump();

/**
 * 立即发送 = 先停掉正在跑的这一轮，收尾后优先发它。
 *
 * 为什么要先停：后端同一会话只允许一轮在跑（_claim_session），不停就发只会
 * 被判成 busy。停止标记立起来后后端在下一个步骤边界退出，SSE 自己收尾，
 * `finally` 里释放发送锁并调用 dtQueueDrain —— 所以这里**不自己发**：
 * 那一轮的 finally 还要 `dtPaintChat(true)` 重铺日志，抢在前面发会把刚贴上去
 * 的提问行擦掉。这里只负责"标记插队 + 立停止标记"。
 *
 * 任务台的 fetch 没挂 AbortController，所以也不用 abort 连接。
 */
async function dtQueueSendNow(id) {
  const key = dtCurKey();
  const q = DT.chat.q[key];
  if (!q) return;
  const item = q.find((x) => x.id === id);
  if (!item) return;
  const ip = $("dtInput");
  if (ip && ip.value.trim()) {
    toast("输入框里还有没发出去的草稿，先发它或清空再插队", true);
    return;
  }
  if (!DT.chat.sendingSet.has(key)) {   // 没在生成：直接发，不用停
    q.splice(q.indexOf(item), 1);
    dtQueuePlay(key, item);
    return;
  }
  const ws = DT.chat.ws || "";
  if (!ws) {
    // 没绑工作区就别发停止：后端认不出这是哪个工作区的会话，发出去只会
    // 误停别处同名的 sid（两个工作区都有 s1）——「停 A 停成了 B」。
    toast("这个会话没有绑定工作区，刷新页面后再插队", true);
    return;
  }
  for (const x of q) x.urgent = false;  // 只保留这一条插队标记
  item.urgent = true;
  dtQueueRender();
  toast("已插队：先停这一轮，收尾后立刻发它");
  try {
    await api("/api/chat/stop", { sid: DT.chat.sid, ws: ws });
  } catch (e) {
    // 停止请求没送达：撤掉标记，别让它一直占着"下一轮先发它"
    item.urgent = false;
    dtQueueRender();
    toast("插队失败：" + ((e && e.message) || e), true);
  }
}

/**
 * 把队列里的一条**插进**正在跑的那一轮（不停这一轮）。
 *
 * 成功就把它从队里摘掉；失败（这一轮刚好收尾 / 带附件）就原样留在队列里，
 * 等这轮结束后正常发出 —— 两条路都保住消息。
 */
async function dtQueueInject(id) {
  const key = dtCurKey();
  const q = DT.chat.q[key];
  if (!q) return;
  const item = q.find((x) => x.id === id);
  if (!item) return;
  if ((item.files || []).length) {
    toast("带附件的消息插不进当前轮，只能等它结束再发", true);
    return;
  }
  const sid = DT.chat.sid;
  const ws = DT.chat.ws || S.workspace || "";
  // 先确认后端真在跑：不在跑就说明这轮刚收尾，插进去没人读
  if (!(await dtChatRunningOnServer(sid, ws))
      || !(await dtTryInject(sid, ws, item.text))) {
    toast("这一轮刚好结束了，这条仍在队列里，等它发", true);
    return;
  }
  const i = q.findIndex((x) => x.id === id);
  if (i >= 0) q.splice(i, 1);
  dtQueueRender();
}

/**
 * 这个会话在**服务端**还在生成吗？
 *
 * `onFail` 是「问不到」时怎么答，两个调用方要的答案相反：
 *   · 判要不要解开本地发送锁 → true（别乱解锁，宁可让用户刷新）；
 *   · **发送主路径**判要不要走插入/排队 → false。这里答 true 的话，接口挂一次
 *     就变成"点了发送没有任何反应"，比重复发一条糟得多；答 false 最坏也只是
 *     撞上后端那句 busy 提示，用户看得懂。
 */
async function dtChatRunningOnServer(sid, ws, onFail) {
  const unsure = () => (onFail === undefined ? true : !!onFail);
  try {
    const useWs = ws || S.workspace || "";
    const r = await api("/api/chat/active?ws=" + encodeURIComponent(useWs));
    const list = (r && r.active) || [];
    // **必须带 ws 一起比**：`/api/chat/active` 回的是**全局**在途列表，而 sid
    // 是每个工作区各自编号的（s1/s2…）。只比 sid 就是「gu 的 s1 在跑 → gp 的
    // s1 也被判成在跑」，用户在另一个工作区的同号会话里发消息被送进插入/排队，
    // 现象是"我在会话 1 发消息，会话 2 也排队了"。主界面一直是 ws|sid 复合键
    // （30-chat.js 的 activeNorm(it.ws) + "|" + it.sid），任务台这里漏了。
    //
    // ws 判空就答"不确定"（fail-closed，照主界面 `if (!it.ws) continue` 的规矩）：
    // 认不出归属时不猜，否则又会把别人的在途状态认成自己的。
    const want = dtWsKey(useWs);
    if (!want) return unsure();
    return list.some((it) => {
      const o = (it && typeof it === "object") ? it : { sid: it, ws: "" };
      const ows = dtWsKey(o.ws);
      return !!ows && ows === want && String(o.sid) === String(sid);
    });
  } catch (e) {
    return unsure();
  }
}

/**
 * 任务台版「插入当前轮」：**不打断**正在跑的这一轮，把这句话塞进去。
 *
 * 和主界面 tryInject 同一件事（见 30-chat.js），但账本是任务台自己的，不能
 * 直接复用那边耦合 tab 的实现。后端 /api/chat/say 只把话放进信箱，正在跑的
 * 循环在「下一批工具结果回填完」那一刻取走它 —— 那时插 user 消息才安全，
 * 不会打断 assistant(tool_calls) → tool 的配对。所以已跑过的工具不白跑，
 * 说错的方向下一步就能纠回来。和「立即发送」正好相反：那条是停掉这一轮重来。
 *
 * 只发文本：带附件时返回 false 退回排队，别把图/文件默默丢掉（和主界面同规矩）。
 * 插不进去（刚好收尾 / 后端说不接受）也返回 false，调用方负责排队兜底。
 */
async function dtTryInject(sid, ws, text) {
  if (!sid || !text) return false;
  if (S.attachments && S.attachments.length) return false;
  try {
    const r = await api("/api/chat/say",
      { sid, ws: ws || "", message: text }, { timeout: 8000 });
    // 只看 ok：running=false 也可能是接住了（那一轮停在人工作业上，话已存进
    // 挂起点，人点完成的续跑一起交给 AI）。和主界面 tryInject 同一规矩。
    if (!r || !r.ok) return false;
    // 界面上得留痕：用户要看到自己这句话确实进去了。这一轮还在跑，live 容器
    // 继续往下写，所以这里**不碰** DT.chat.sendingSet / liveEl。
    const log = $("dtLog");
    if (log && dtCurKey() === dtSessKey(ws, sid)) {
      const u = dtMsgRow("user");
      // 打标记：一轮结束重铺历史时要把它摘掉（那时这句话已经在历史里了），
      // 见 dtPaintChat 里 .dt-inject 那段注释。
      u.classList.add("dt-inject");
      dtUserBubble(u, text);
      log.appendChild(u);
      log.scrollTop = log.scrollHeight;
    }
    toast(r.running ? "已插入当前轮，AI 下一步就能看到"
                  : "已记下：这一步恢复时会一起交给 AI");
    return true;
  } catch (e) {
    return false;      // 后端没接（没在跑 / 超时）：退回排队，消息不丢
  }
}

/**
 * 发一条消息。
 *
 * `mode` 只用来区分**谁在发**，不再有「跑中插话」的分支：
 *   · 不传（回车 / 发送键 / 那颗执行键）→ 人发的。跑中一律**排队**，等这一轮
 *     跑完再发 —— 默认动作不能改变正在跑的那一轮；
 *   · "dequeue"   → **队列自己出队**用（dtQueuePlay）。它必须和"人按回车"分开：
 *     出队时这一轮通常刚好收尾，服务端可能还报 running，若走排队的判断
 *     会把这条重新塞回队列，队列原地打转永远发不出去。
 * 没在跑的时候两者没有区别，都走正常发送。
 */
async function dtSendChat(mode) {
  const ip = $("dtInput");
  const text = (ip ? ip.value : "").trim();
  if (!ip) { toast("找不到输入框（界面没建好），刷新一下这个窗口", true); return; }
  // 空内容当误触直接返回。放在排队判断**之前**：否则空输入会被排进队列。
  if (!text && !S.attachments.length) {
    // 以前这里静默 return —— 用户点了发送"什么反应都没有"，无从排查。
    toast("输入框是空的（或者附件没带上）", true);
    if (ip) ip.focus();
    return;
  }
  // 绑定发起时的会话：这一轮生成可能要几分钟，中途用户完全可能切去别处。
  // 以前全程读 DT.chat.*，切走之后正文就写到新会话的窗口里了。
  const sid = DT.chat.sid;
  const ws = DT.chat.ws || S.workspace || "";
  if (!sid) { toast("先选一个会话", true); return; }
  // 这一轮的会话键：发送锁 / 排队 / 后台正文缓冲都按它存（见 dtSessKey）
  const myKey = dtSessKey(ws, sid);
  // 发送锁按会话算。以前是一个全局 sending：会话4 还在生成时切到会话6，
  // 这里直接 `return` —— 表现就是"点了发送，一点反应都没有"。
  // 「这一轮在跑吗」不能只看本窗口的发送锁：锁只活在**发起那一个窗口的内存里**，
  // 刷新过页面、或者这一轮是主界面 / 另一个窗口发起的，这把锁都是空的。以前
  // 只看锁，任务台就一头撞上后端 `_claim_session` 的 busy —— 用户收到的是一句
  // 「这个会话正在回答上一条，等它结束或点停止后再发」，插入这条路根本走不到。
  // 所以无条件问一次服务端（发送时多一个请求，本地几毫秒）。
  const lockHeld = DT.chat.sendingSet.has(myKey);
  if (await dtChatRunningOnServer(sid, ws, false)) {
    // 真在跑：一律排队，不动正在跑的这一轮。
    // 只有 dequeue 例外 —— 队列出队时服务端可能还报 running（刚收尾那一下），
    // 让它照常往下走，否则会被判成"再排一次"，队列原地打转。
    if (mode !== "dequeue") {
      dtQueueHere(myKey, text);
      if (ip) { ip.value = ""; ip.style.height = "auto"; }
      return;
    }
    // dequeue：往下走正常发送
  }
  // 服务端确实收尾了，但本窗口这把锁可能还挂着：SSE 在浏览器侧挂住（代理、
  // 休眠、网络闪断）时 `await readSSE` 永远不返回，`finally` 里的 delete 跑不到。
  // 不解开的话这个会话每次点发送都在锁上静默 return —— 表现就是"发不了消息了"，
  // 刷新页面才恢复。
  if (lockHeld) DT.chat.sendingSet.delete(myKey);

  DT.chat.sendingSet.add(myKey);
  DT.chat.sending = true;
  if (ip) ip.value = "";

  const files = S.attachments.slice();
  S.attachments = [];
  dtRenderAttn();
  // 拆分口径在 00-core.js（主界面 send() 用的是同一个函数）
  const { paths, dirs, snippets, images } = splitAttachments(files);

  //: 还在看这个会话吗？不是的话正文攒进 bg，切回来还能看到
  //: 队列代发（dtQueueSendDirect）期间一律按"不是眼前这个"处理 —— 它发的是
  //: 别的会话，正文必须走后端缓冲，不能铺进用户正在看的窗口。
  const mine = () => dtCurKey() === myKey && !DT_Q_SUPPRESS.has(myKey);
  const bump = (delta, replace) => {
    // 真正文到了：压缩 / 附件那行提示到此为止，别挂在答案上面装成还在忙
    DT.chat.notice = "";
    if (mine()) {
      if (replace !== undefined) DT.chat.live = replace;
      else DT.chat.live += delta;
      dtPaintChat(false);
      return;
    }
    const b = DT.chat.bg[myKey]
      || (DT.chat.bg[myKey] = { live: "", running: true, seq: -1 });
    if (replace !== undefined) b.live = replace;
    else b.live = (b.live || "") + delta;
  };

  const log = $("dtLog");
  if (log && mine()) {
    // 先把上一轮那个 live 容器丢掉：它是**上次**生成时插进日志里的节点，
    // 留着的话这一轮的正文会写进它、显示在这条提问**上面**（提问跑到下面去了，
    // 看着就是"这个框钉在底部"）。置空后 dtPaintChat 会在提问之后新建一个。
    DT.chat.liveEl = null;
    const u = dtMsgRow("user");
    const names = (typeof attachLabel === "function") ? files.map(attachLabel) : [];
    // 用户消息也走 Markdown + 气泡（和主界面 addUserTo 一样），
    // 否则这边是灰块、那边是强调色气泡，同一个会话换窗口看像两个人做的
    dtUserBubble(u, (names.length ? names.join("、") + (text ? "\n\n" : "") : "") + text);
    log.appendChild(u);
    // 刚发出去：这一下必须落到最新那条上（此时还没开始滚，别被 stick 判断挡掉）
    log.scrollTop = log.scrollHeight;
  }
  if (mine()) {
    DT.chat.running = true;
    DT.chat.live = "";
    DT.chat.notice = "";
    DT.chat.reasoning = "";
    DT.chat.trace = "";
    DT.chat.traceSig = "";
    DT.chat.segs = [];
    // 新一轮从头铺：上一轮的段元素还挂在**旧的** liveEl 上（那一条留着不删），
    // 账本必须一起清空，否则下面的创建循环会从旧长度接着跑，新段全落空。
    DT.chat.segKeys = [];
    DT.chat.segEls = [];
    DT.chat.segMoreEl = null;
    DT.chat.toolRows = [];
    DT.chat.seq = -1;
    // 新一轮从零开始：段列表已经清空，账本不清就会拿上一轮的号去追补丁
    dtLiveReset();
    dtPaintChat(false);
    dtHead();
  } else {
    const b = DT.chat.bg[myKey]
      || (DT.chat.bg[myKey] = { live: "", running: true, seq: -1 });
    b.running = true;
  }

  const body = {
    sid, ws, message: text, attachments: paths, dirs, snippets, images,
    // 智能体（会话级）：后端 _resolve_mode 会把它写回会话文件，并按这个
    // 模式决定提示词、工具表和「要不要写设计文档」（看流程有没有 doc 阶段）。
    // 空串 = 沿用会话里存的 / 默认模式。
    agent: DT.chat.agent || "",
  };
  try {
    const resp = await fetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Authorization": "Bearer " + S.token },
      body: JSON.stringify(body),
    });
    if (!resp.ok || !resp.body) throw new Error("HTTP " + resp.status);
    await readSSE(resp.body, (obj) => {
      if (obj.reasoning !== undefined) {
        // 思考过程：只给界面。切走了就攒进 bg，切回来还能看
        if (mine()) {
          DT.chat.reasoning = (DT.chat.reasoning || "") + obj.reasoning;
          // 这条才是主路径：任务台发消息走 SSE，思考增量只从这里来。
          // 不在这里打点，rAt 就一直是轮询侧上次写的那个时刻，5 秒窗口从不
          // 重置 —— 表现是「思考中…」闪两下就归位折叠。
          DT.chat.rAt = Date.now();
          dtPaintChat(false);
        } else {
          const bb = DT.chat.bg[myKey]
            || (DT.chat.bg[myKey] = { live: "", running: true, seq: -1 });
          bb.reasoning = (bb.reasoning || "") + obj.reasoning;
        }
      } else if (obj.delta !== undefined) bump(obj.delta);
      else if (obj.reset_text !== undefined) bump("", obj.reset_text || "");
      else if (obj.inbox && obj.inbox.text) {
        // 这一轮**已经吃下**用户中途插的那句话（后端在上一批工具结果全部回填完
        // 之后才取信箱，见 agent_llm 的 _drain_inbox）。这里必须留一行痕。
        //
        // 为什么这行痕是必须的：插完话模型要重新发一次上游请求，那十几秒到几十秒
        // 里一个 delta 都没有，界面上什么都不变 —— 用户只会判定「我一插话它就
        // 把这轮停了」。主界面早有这一行（30-chat.js 的 addNotice），任务台以前
        // 漏了这个分支，于是同一件事在两个窗口里表现完全不同。
        //
        // 打 .dt-inject：一轮结束重铺历史时摘掉（那时这句话已经作为 user 消息
        // 进了历史），留着就是同一句话显示两遍。
        if (mine()) {
          const lg = $("dtLog");
          if (lg) {
            const n = document.createElement("div");
            n.className = "notice dt-inject";
            n.textContent = "已插入当前轮：" + obj.inbox.text;
            lg.appendChild(n);
            lg.scrollTop = lg.scrollHeight;
          }
          // 临时状态行：下一次轮询（≤1 秒）会按后端的 busy 覆盖掉它，
          // 正好用来表示"这几十秒它在按插话调整，没有停"。
          DT.chat.busy = "已插入当前轮，AI 正在据此调整…";
          dtPaintChat(false);
        }
      }
      else if (obj.ask) {
        // 选择题：不画出来就永远等不到人点。
        //
        // 归属是确定的 —— SSE 只写到发起这条请求的那个连接，也就是 myKey 那个会话。
        // 但 emit 那侧可能漏带 ws（后端补字段的改动落盘了、进程没重启时就是这样），
        // 那样标题会退化成「未知空间询问」。既然来源已经确定，就用它补上：
        // 标错来源比不标更误导，而这里并没有在猜。
        const a = obj.ask;
        // `!a.ws` 而不是 `=== undefined`：后端送的是 `str(ws or "")`，ctx 里
        // 没有工作区时下发的是**空串**。空串漏过去的话，下面 dtAskRow 造的是个
        // 临时 host（没有 h.tab），renderAsk 只能把 dataset.askWs 记成空串
        // → finally 里 expireAsks 按 ws/sid 认领时「认不出归属的宁可不收」
        // → 这一轮的卡永远不折叠，留在流里还能点，点了只回「那一轮已结束」。
        if (!a.ws) {
          a.ws = (mine() && DT.chat.ws)
            ? DT.chat.ws
            : (String(myKey || "").split("|")[0] || "");
        }
        // **只在还看着这个会话时才画**。#dtLog 是这一个窗口唯一的一条日志，
        // 而上一轮的 SSE 在用户切走之后并不中断（fetch 没 abort）—— 它一推 ask
        // 就照画，会话 4 的题就冒到会话 2 的窗口里了（用户看到的是"我在会话 2，
        // 会话 4 的框弹出来了"）。切回来时 dtPollChat 的补画会按真实 ws/sid
        // （fail-closed）把它画回来，所以这里不画不等于丢。
        if (mine()) dtAskRow(a);
      }
      else if (obj.notice) {
        // 后端在真事件之前只发 notice：最常见的是「正在压缩上下文…」——
        // 会话攒到几十万 token 时，压缩要跑 7 块、几分钟，这几分钟里一个
        // delta 都不会来。主界面早就画了（30-chat.js 的 addNotice），任务台
        // **漏了这一条分支**，于是同样的等待在一个窗口里是"有提示"，在另一个
        // 窗口里是"发出去就没反应"。
        //
        // 不往 #dtLog 里追加：notice 每 3 秒来一条，追加就是刷屏。走 dtChatTail
        // 那行临时状态（.dt-busy），相同的文案不重画；正文一开始就由 bump 清掉。
        const nt = (typeof obj.notice === "string")
          ? obj.notice
          : String((obj.notice && obj.notice.text) || "");
        if (nt) {
          if (mine()) {
            DT.chat.notice = nt;
            dtPaintChat(false);
          }
          const b = DT.chat.bg[myKey];
          if (b) b.notice = nt;
        }
      }
      else if (obj.error) bump("\n\n[错误] " + obj.error);
    });
  } catch (e) {
    bump("\n\n[请求失败] " + (e.message || e));
  } finally {
    // 这一轮完了：这一轮没答过的选择卡片收起。**必须带上 ws/sid** —— 收尾是
    // 按会话认领的（expireAsks 的判据），不带就等于"判不出归属"，一张都不会收；
    // 以前它不带参数、又不分归属，反过来把别的会话还在等作答的卡也折了。
    if (typeof expireAsks === "function") expireAsks(null, ws, sid);
    DT.chat.sendingSet.delete(myKey);
    DT.chat.sending = DT.chat.sendingSet.has(dtCurKey());
    if (mine()) {
      DT.chat.running = false;
      DT.chat.live = "";
      // 这一轮结束了：压缩/附件那行提示不能留到下一轮（下一轮开头还会再置空一次，
      // 但重铺历史就在下面几步，留着会闪一下）
      DT.chat.notice = "";
      await dtLoadHistory(sid, ws);
      dtPaintChat(true);
      dtHead();
    } else {
      // 切走了：丢掉后台缓冲。切回来时 dtSelect 会重新拉历史，
      // 那时这一轮的正文已经落盘了，不需要也不该再单独拼一段。
      delete DT.chat.bg[myKey];
    }
    dtLoadItems();
    // 队列里还有就接着发下一条（必须在上面把发送锁 delete 掉之后）。
    // 由泵统一出手：这次收尾可能正是"用户切走了"的那一轮，就地 drain 会抢输入框。
    dtQueueKick();
  }
}

/** 立刻跑一次任务台队列泵，不用等下一拍。 */
function dtQueueKick() {
  setTimeout(dtPumpQueues, 0);
}

// ---- 终端输入：Tab 补全 / ↑↓ 历史 / Ctrl+L 清屏 ----
// 任务台的终端是**常驻 shell + 管道**，没有 TTY —— cmd.exe 自己的 Tab 补全在
// 这种模式下根本不会触发（它只在真控制台里工作），所以补全只能在前端做：
// 走 /api/complete（和主窗口终端那颗 Tab 是同一个接口、同一套补全规则）。
const DT_HIST_MAX = 300;
let dtHistIdx = -1;          // -1 = 正在编辑一条新命令
let dtHistDraft = "";

function dtHistLoad() {
  try {
    const raw = localStorage.getItem("termHistory");
    return raw ? (JSON.parse(raw) || []).filter((x) => typeof x === "string") : [];
  } catch (e) { return []; }
}

/** 记一条历史。和主窗口终端共用 localStorage 那一份，两边都能翻到。 */
function dtHistPush(cmd) {
  if (!cmd) return;
  const hist = dtHistLoad();
  if (hist[hist.length - 1] === cmd) return;      // 连着敲同一条不重复记
  hist.push(cmd);
  try {
    localStorage.setItem("termHistory", JSON.stringify(hist.slice(-DT_HIST_MAX)));
  } catch (e) { /* 隐私模式下写不进去，不影响这条命令本身 */ }
}

/** ↑(-1) / ↓(+1) 翻历史：回到"新命令"那一格时把打了一半的内容还回来。 */
function dtHistStep(delta) {
  const inp = $("dtCmd");
  if (!inp) return;
  const hist = dtHistLoad();
  if (!hist.length) return;
  if (dtHistIdx === -1) {
    if (delta > 0) return;                        // 已经是最新那格了
    dtHistDraft = inp.value;
    dtHistIdx = hist.length - 1;
  } else {
    dtHistIdx += delta;
    if (dtHistIdx >= hist.length) {               // 越过最新 → 回到草稿
      dtHistIdx = -1;
      inp.value = dtHistDraft;
      inp.setSelectionRange(inp.value.length, inp.value.length);
      return;
    }
    if (dtHistIdx < 0) dtHistIdx = 0;
  }
  inp.value = hist[dtHistIdx];
  inp.setSelectionRange(inp.value.length, inp.value.length);
}

/** 往输出区追加一段（会跟到底）。
 *
 * 文本可能带 ANSI 颜色，切段走和主终端**同一套** `termAnsiSeg`（90-tools.js）：
 * 两个窗口颜色口径必须一致，各写一份迟早会对不上。
 * 用 `lastChild` 判结尾而不是 `textContent` —— 后者会把整块几百 KB 拷一遍。
 */
function dtWriteOut(text) {
  const out = $("dtOut");
  if (!out || !text) return;
  const s = termClean(text);
  if (!s) return;
  const last = out.lastChild;
  const tail = last ? (last.textContent || "") : "";
  const body = (tail && !/\n$/.test(tail)) ? "\n" + s : s;
  const st = DT.term.sgr || (DT.term.sgr = termSgrNew());
  for (const seg of termAnsiSeg(body, st)) termAppendSeg(out, seg);
  DT.term.outChars += body.length;
  dtTrimOut();
  out.scrollTop = out.scrollHeight;
}

/** Tab 补全。规则和主窗口终端是**同一份**（00-core.js 的 termCompleteInBox），
 *  这里只把常驻终端的上下文喂过去：cwd 来自 `[工作目录]` 哨兵，远端时是服务器
 *  上的裸路径 —— 归一化成 `ssh://…` 由 termCompleteInBox 统一做，两套终端才一致。
 */
async function dtComplete() {
  const inp = $("dtCmd");
  if (!inp) return;
  await termCompleteInBox(inp, DT.term.cwd || "", DT.term.ws || "",
    (items) => dtWriteOut("候选：" + termCandidatesText(items) + "\n"),
    // 0 候选时把**实际补全用的目录**报出来。远程终端的 cwd 从前是不同步的，
    // 补全失败却一声不响，只能靠猜（见 md/远程终端目录不同步导致补全错.md）。
    // note 是后端给的「目录不存在」—— cwd 错了和真没这个前缀得能分开看。
    (used, note) => dtWriteOut("补全目录：" + used +
                               "（" + (note || "没有匹配") + "）\n"));
}

// ---- 终端 ----
// #dtOut 最多留多少字符 / 每次超限砍到多少。
// 后端 _TERM_MAX_CHARS 也是 200000，两边同口径；KEEP 比 MAX 小一截是故意的 ——
// 砍到刚好 200000 的话下一块 1KB 就再次超限，等于每一帧都整块重画，比不截断更卡。
const DT_OUT_MAX = 200000;
const DT_OUT_KEEP = 150000;
//: 一帧最多往 #dtOut 画多少字符（剩下的留到下一帧）。
//:
//: 为什么不是"攒多少画多少"：输出高峰时一个 rAF 里可能攒着 64KB（流式单块）甚至
//: 更多，其中大半带 SGR，切出来是上千个 <span>。一帧塞进去，浏览器要在那一次
//: 排版里做完全部节点的布局 —— 那一帧里页面什么都不响应，滚轮都跟手不上。
//: 32KB 大约是"一屏半"的日志量，分帧之后单帧排版量有上界，观感上只觉得刷得快，
//: 看不出是分两次画的（见 md/终端输出高峰整页卡顿.md）。
const DT_PAINT_MAX = 32768;

/** 输出区涨过上限就从头砍掉一批（整块重画一次）。
 *
 * 任务台原来完全没有这一步：`dtWriteOut` 和轮询都是纯 append，只有后端
 * `reset:true`（落后 20 万字符）才清一次。改成流式之后每秒能来几十块，
 * 一个 gradle build 跑下来 #dtOut 里能堆几十万字符的 span，滚动和重排都开始拖。
 * 主窗口那边早就有 termCompact 做同一件事（90-tools.js），这里补齐。
 */
function dtTrimOut() {
  const out = $("dtOut");
  if (!out) return;
  // ⚠️ 先看记账，别直接读 textContent：那是把整棵子树序列化一遍，几十万字符
  // 时就是一次全量拷贝。每块输出都读一次的话，流式省下的时间全吐回去了
  // （这正是主窗口 termCompact 只按 count 判断的原因）。
  if (DT.term.outChars <= DT_OUT_MAX) return;
  const text = out.textContent || "";
  if (text.length <= DT_OUT_MAX) { DT.term.outChars = text.length; return; }
  // 正贴底看最新：重画后继续贴底；往上翻着看历史：保持「离底部多远」
  const gap = out.scrollHeight - out.scrollTop - out.clientHeight;
  const atBottom = gap < 30;
  let cut = text.length - DT_OUT_KEEP;
  // 尽量切在行首，别把一行劈成两半（就近找换行，太远就算了）
  const nl = text.indexOf("\n", cut);
  if (nl >= 0 && nl - cut < 4096) cut = nl + 1;
  const kept = text.slice(cut);
  out.textContent = "";
  // 砍掉的头里可能正好是"设了颜色还没复位"，留下的尾巴就没有配对的 SGR。
  // 从干净状态重来，代价是开头那段没颜色 —— 好过整块串色。
  const st = DT.term.sgr = termSgrNew();
  for (const seg of termAnsiSeg(kept, st)) termAppendSeg(out, seg);
  DT.term.outChars = kept.length;
  if (atBottom) out.scrollTop = out.scrollHeight;
  else out.scrollTop = Math.max(0, out.scrollHeight - out.clientHeight - gap);
}

/** 从一段输出里找 `[工作目录] xxx` 更新 cwd。
 *
 * 常驻 shell 每条命令后的哨兵会带回当前目录（`cd` 之后就是新目录），输入框
 * 提示和 Tab 补全都靠它。**不能只在这一块里 match**：流式会把输出切块，
 * `[工作目录] /home/dev/project` 完全可能被劈成两块，那样一行都认不出来。
 * 所以留 4KB 尾巴跟下一块拼着找 —— 和后端 `_shell_track_cwd` 的做法一致。
 */
function dtTrackCwd(text) {
  const buf = (DT.term.cwdBuf + text).slice(-4096);
  DT.term.cwdBuf = buf;
  const all = buf.match(/\[工作目录\]\s*[^\n]+/g);
  if (!all) return;
  const m = all[all.length - 1].match(/\[工作目录\]\s*([^\n]+)/);
  if (!m) return;
  const dir = m[1].trim();
  // 最后一道闸：值里含 `@`（或「以 / 开头却含 :」）说明这是把提示符整段
  // 当成了路径 —— 老服务端、以及内存里已被污染的那条 shell 都会这么打。
  // 采纳它会让 Tab 补全去 listdir 一个不存在的目录，表现就是「按 Tab 没反应」。
  // 只挡这两种形态：本地 cmd 的 `C:\Users\…` 也含 `:`，不能一并杀掉。
  const bad = dir.includes("@") || (dir.startsWith("/") && dir.includes(":"));
  if (!dir || bad) return;
  if (dir === DT.term.cwd) return;
  DT.term.cwd = dir;
  dtHead();
}

/** 把攒下的 pending 一次性画进 #dtOut（由 rAF 驱动）。
 *
 * 流式一秒能来几十条，每条都动一次 DOM 就是几十次强制同步布局 —— 这正是
 * 主窗口终端当初加 termSchedulePaint 的原因（90-tools.js），这里照抄同一套。
 *
 * 两处额外的限制，都是为了"跑 build 的时候整个任务台不跟着卡"：
 *  · **单帧最多画 `DT_PAINT_MAX` 字符**，剩下的留到下一帧。一次画 64KB
 *    纯文本本身还好，但 build 的输出里大半带 SGR，切出来是上千个 <span>，
 *    一帧塞进去浏览器要排一次又长又贵的版，那一帧里别的什么都不响应。
 *    分帧之后每帧的排版量有上界，滚动条都跟得上手。
 *  · **判贴底不读 `scrollHeight`**：读它会强制把刚 append 的东西先排版一遍。
 *    改成读 scroll 事件维护好的 `atBottom` 缓存（见 dtTrackBottom）。
 */
function dtPaintPending() {
  DT.term.raf = 0;
  const out = $("dtOut");
  const all = DT.term.pending;
  DT.term.pending = "";
  if (!out || !all) return;
  // 这一帧画多少：留一截的话下一帧接着画，观感上就是"刷得快一点"，没人看得出来
  let buf = all;
  if (buf.length > DT_PAINT_MAX) {
    // 别切在多字节字符中间 —— 从末尾往前退到换行处；退太多就算了，直接切
    let cut = buf.lastIndexOf("\n", DT_PAINT_MAX);
    if (cut < DT_PAINT_MAX - 4096) cut = DT_PAINT_MAX;
    DT.term.pending = buf.slice(cut) + DT.term.pending;
    buf = buf.slice(0, cut);
  }
  const st = DT.term.sgr || (DT.term.sgr = termSgrNew());
  for (const seg of termAnsiSeg(termClean(buf), st)) termAppendSeg(out, seg);
  DT.term.outChars += buf.length;
  dtTrimOut();
  if (DT.term.atBottom) {
    out.scrollTop = out.scrollHeight;
    // 贴底跟随之后浏览器会再发一次 scroll 事件，那一次会把 atBottom 重新算成
    // true（值没变），所以这里不用手动维护它。
  }
  if (DT.term.pending && !DT.term.raf) {
    DT.term.raf = requestAnimationFrame(dtPaintPending);
  }
}

/** 维护 `DT.term.atBottom`：用户是不是正看着最底部。
 *
 * 为什么不每次现算：`out.scrollHeight` 是**强制同步布局** —— 浏览器必须先把
 * 刚 append 的内容整个排一遍才能回答。输出快的时候一帧算一次，等于每帧多
 * 一次全量排版（20 万字符的 pre 一次几十毫秒）。scroll 事件里算一次就够：
 * 内容长高不会触发 scroll，但那种情况下"用户原本贴底"这个判断仍然成立。
 */
function dtTrackBottom() {
  const out = $("dtOut");
  if (!out) return;
  DT.term.atBottom = out.scrollHeight - out.scrollTop - out.clientHeight < 30;
}


/** 收一条流式数据（字段与 /api/term/tail 完全一致）。 */
function dtOnTail(d) {
  // gone = 这条 job 在服务端已经不在了（进程退了 / 被回收）。这时立刻重连毫无
  // 意义：服务端只会再回一条 gone，`retryAt = 0` 就等于每秒撞一次空流。
  // 退避 30s 兜住；期间用户发新命令会走 dtEnsureShell 开新 job，那里会清这个闸。
  if (d.gone) { DT.term.retryAt = Date.now() + 30000; return; }
  const out = $("dtOut");
  // 常驻 shell 的 running 恒为 true（进程还活着），状态要看 busy：
  // 有没有命令在跑。一次性命令反之 —— 只认 running（老服务端的 busy 结束后
  // 没复位，会把"已结束"显示成"一直在跑"）。
  const busy = d.shell
    ? ((d.busy === undefined) ? !!d.running : !!d.busy)
    : !!d.running;
  const runningChanged = DT.term.running !== busy;
  DT.term.running = busy;
  if (d.reset && out) {
    // reset 意味着"前面那段已经被砍掉、你手上的全作废"：没画的也一起丢
    DT.term.pending = "";
    out.textContent = "";
    DT.term.outChars = 0;
    DT.term.sgr = null;               // 清屏就得重置颜色状态，否则接着上一段串色
    DT.term.cwdBuf = "";
    DT.term.atBottom = true;          // 已经清空了，自动跟随照旧
  }
  if (d.text) {
    dtTrackCwd(d.text);              // 目录解析用**原始**文本：染色不影响 `[`
    DT.term.pending += d.text;
    if (!DT.term.raf) DT.term.raf = requestAnimationFrame(dtPaintPending);
  }
  // 收到任何数据（含 reset 那种正文为空的）都算"它还活着"：卡死判定从这一拍
  // 重新计时。心跳帧不算 —— 那是这条流自己发的，跟远端有没有输出无关。
  if (d.text || d.reset) DT.term.lastRx = Date.now();
  // 不能用 `d.off || DT.term.off`：off 的合法值可以是 0（刚开出来、还没输出的
  // shell），用 || 会把 0 当成"服务端没给"而沿用旧值。旧值一旦大过服务端累计量，
  // `_term_job_tail` 里 `text[off - start:]` 取到空串，那边就不再有 text 可发，
  // 这条流从此只会空转心跳 —— 界面上就是"输出停在半途，后面永远不来"。
  // reset 也不能靠 ||：reset 那条 data 的 text 可能为空，`d.text` 为假照样要吃
  // reset（下面单独判断）。
  if (typeof d.off === "number") DT.term.off = d.off;
  if (runningChanged) dtHead();
}

/** 停掉当前的常驻流（切会话 / 切终端 / job 没了 / 断线重连）。
 *
 * `keepPending`：断线重连（同一条 job）传 true —— **已经从流里收到、但还没画到
 * 屏幕上的那一段必须留着**。`DT.term.off` 已经越过它了，服务端按累计偏移取增量，
 * 绝不会再发第二次；这里清掉就等于永久丢字。大输出时 pending 里随时压着几万
 * 字符（DT_PAINT_MAX 一帧只画 32KB），丢一次就正好是用户看到的
 * "刷到一半就没了，跑不到底"（见 md/任务台终端刷新没跑到底.md）。
 * 切终端 / 切会话才真的该清：那两处输出区本来就要整体重建。
 */
function dtStopTail(keepPending) {
  const cur = DT.term.stream;
  DT.term.stream = null;
  if (cur) { try { cur.abort.abort(); } catch (e) { /* 已经断了 */ } }
  if (!keepPending) {
    DT.term.pending = "";
    if (DT.term.raf) { cancelAnimationFrame(DT.term.raf); DT.term.raf = 0; }
  }
  // 保留 pending 时连 raf 一起留着：那一帧照常把尾巴画完，off 与屏幕才对得上
}

/**
 * 确保当前选中的终端有一条在跑的常驻流（没有就连一条）。
 *
 * 为什么改成常驻流：以前是每 1s 拉一次 `/api/term/tail`，节奏由 dtNextDelay()
 * 定。build 这类输出是一块一块跳出来的，命令结束后还要多等最多 3s 才看到尾巴，
 * 和主窗口那条 SSE 终端的观感差得远 —— 同一个界面上两套节奏，一眼就看出
 * "任务台不流畅"。
 *
 * 这条流自己会推进，所以 tick 每拍调它只是"确认"：已经在连就什么都不做。
 * 断开（服务端重启 / 网络抖动 / job 被回收）后，只要还看着这条终端就 1s 后
 * 自动重连；`retryAt` 是退避闸，别让 tick 每拍都去撞一个坏连接。
 */
function dtEnsureTail() {
  const job = DT.term.job;
  if (!job || job === DT.ownJob) return;
  const cur = DT.term.stream;
  if (cur && cur.job === job && !cur.abort.signal.aborted) return;
  // 同一条 job 走到这里 = 上一轮流自己结束了（断线 / 服务端重启 / 心跳超时）：
  // 这是"重连"，未画完的 pending 必须带过去（见 dtStopTail 的说明）。
  if (cur) dtStopTail(cur.job === job);
  if (DT.term.retryAt && Date.now() < DT.term.retryAt) return;
  DT.term.retryAt = 0;
  const abort = new AbortController();
  const mine = { job: job, abort: abort };
  DT.term.stream = mine;
  (async () => {
    try {
      const resp = await fetch(
        "/api/term/shell/stream?job=" + encodeURIComponent(job)
          + "&off=" + DT.term.off,
        { headers: { "Authorization": "Bearer " + S.token }, signal: abort.signal });
      if (!resp.ok || !resp.body) throw new Error("HTTP " + resp.status);
      await readSSE(resp.body, (d) => {
        // 中途切走了：这条流的数据一律丢弃（切回来会新起一条，off 从 0 起）
        if (DT.term.stream !== mine) return;
        dtOnTail(d);
      });
    } catch (e) {
      /* abort / 断网 / 404 都落这里，统一在下面决定要不要重连 */
    }
    if (DT.term.stream === mine) DT.term.stream = null;
    if (abort.signal.aborted) return;
    if (DT.term.job === job) DT.term.retryAt = Date.now() + 1000;
  })();
}

/**
 * 单键直通：把 `^C` / `ESC` **原样**送进远程 PTY（`raw: true`）。
 *
 * 为什么必须有这条路：远程终端是真 PTY，整行发送的 `dtRunCmd` 在 nano / vim /
 * less 占着前台时，只等于往它们的编辑缓冲区里打字 —— 用户实测 `git log -2`
 * 被写进了提交信息正文，标题变成 `Modified`。要打断这类程序只能发裸字节。
 *
 * 失败**不重建 shell**：raw 只是打断/回显，重建会把 cd 和环境变量一起丢掉，
 * 比"这次没发出去"糟得多。
 */
async function dtRawKey(data) {
  // 每次都过 dtEnsureShell：它负责判「这条 job 还属不属于当前工作区」，
  // 直接读 DT.term.job 会跳过这道关卡（见上面那段注释）。
  const id = await dtEnsureShell();
  if (!id) return false;
  try {
    await api("/api/term/shell/input", { id: id, text: data, raw: true });
    return true;
  } catch (e) {
    return false;
  }
}

/**
 * 敲一条命令：写进常驻 shell 的 stdin，输出由常驻流（dtEnsureTail）推回来。
 *
 * 不再走 /api/exec（那是"一条命令一个进程"），所以 `cd`、`set`、环境变量
 * 都留在同一个 cmd.exe 里 —— 下一条命令还在新目录。
 */
async function dtRunCmd() {
  const ip = $("dtCmd");
  const cmd = (ip ? ip.value : "").trim();
  // 空回车：`git diff .` / `less` / `pause` 这类程序停在分页器里等按键时，
  // 用户按 Enter 就是想喂一个空行进去。以前这里直接 return，一个字节都发不出去，
  // 界面上的观感就是"按了没反应"，只能点停止把整条 shell 杀掉。
  // 只在「这条终端有活干」时放行；空闲时空 Enter 仍然什么都不做
  // （否则每次都发一行空命令，还会多冒一个提示符）。
  const blank = !cmd;
  // 只认**当前工作区**那条 shell 的运行态：job 属于别的工作区时 `running` 是
  // 那边留下的，放行的话这个空行会投进上一台机器的 shell。
  const liveJob = DT.term.job && (DT.term.ws || "") === (S.workspace || "");
  if (blank && !(liveJob && DT.term.running)) return;
  if (ip) {
    ip.value = "";
    // 清空后要重新量高度：不然 textarea 停在"装了五行"的高度，留一大块空白
    if (typeof autoGrowBox === "function") autoGrowBox(ip);
  }
  if (!blank) {
    dtHistPush(cmd);        // 进历史（和主窗口终端共用同一份）
    dtHistIdx = -1;
  }

  // 不再从 `DT.term.job` 起手：那是**全局寻址**的 job id，切工作区后旧值
  // 仍指着上一个工作区的 shell，命令会跑错机器。交给 dtEnsureShell 判。
  // 仍然是 let：下面 catch 里"shell 没了 → 重建再发一次"要重新赋值。
  let id = await dtEnsureShell();
  if (!id) return;
  // 确认常驻流连着：刚开出来的 shell、或上一次连断了，都要在这一下发出去
  // 之前接上，否则第一批输出要等到下一拍 tick 才会连（观感是"命令跑了但没反应"）。
  dtEnsureTail();

  const out = $("dtOut");
  // 管道模式没有提示符，自己回显一行，不然看不出哪条命令对应哪段输出。
  // 多行粘贴时**每行都带 `>` 前缀**：后端是按行发的（_shell_send 拆 \n），
  // 回显也得按行，否则浏览器把整段折成视觉换行，分不清到底发出去几条。
  const lines = cmd.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  // 回显必须走 dtWriteOut：`#dtOut` 里现在全是 <span>（SGR 染色分段），
  // 直接 `textContent +=` 会把所有 span 拍平成纯文本 —— 之前跑出来的颜色全丢，
  // 而且整块几百 KB 重新序列化一遍，长输出下会卡。
  // 空回车**不回显**：那行 `> ` 后面直接换行，等于一条空消息，纯噪声。
  //   · 分页器（`git diff .` / `less` / `pause`）收到空行后自己会往下翻一屏，输出照常回来；
  //   · 发没发出去由 `dtHead()` 的「运行中」反馈，不靠这行字；
  //   · 主窗口终端的 Enter 分支（`90-tools.js:1759` 的 `if (!cmds.length) return`）
  //     本来就不回显，改完两个窗口口径一致。
  // 之前那版刻意回显 `"> \n"`，是怕用户看不出到底发出去没有 —— 实测下来只多冒一行空行。
  if (out && !blank) {
    dtWriteOut(lines.map((l) => "> " + l + "\n").join("") +
               (lines.length > 1 ? "[一次发送 " + lines.length + " 条]\n" : ""));
  }
  DT.term.running = true;
  dtHead();

  // 空回车必须送一个**真正的换行**（不是空串）：后端 _shell_send 靠它判断
  // "喂一个空行给 stdin"，空串会在入口被判成缺少参数。
  const send = async (target) =>
    api("/api/term/shell/input", { id: target, text: blank ? "\n" : cmd });

  try {
    const r = await send(id);
    if (r && r.ok === false) {
      // 后端预检拒发（引号/括号没闭合、行尾是续行符 ^）：**不是**终端没了。
      // 绝不能走下面那条「重建 shell 再发一次」—— 同一段坏命令会被再拒一次，
      // 用户看到的就是提示刷两遍。这里只把原因打出来，把运行态复位。
      DT.term.running = false;
      dtHead();
      if (out) dtWriteOut((r.error || "这一条没有执行") + "\n");
      dtLoadItems();
      return;
    }
  } catch (e) {
    // 进程被别的窗口关了 / 自己退了：重建一个再发一次
    DT.term.job = "";
    DT.term.off = 0;
    id = await dtEnsureShell();
    if (id) {
      try {
        await send(id);
      } catch (e2) {
        if (out) dtWriteOut("[发送失败] " + (e2.message || e2) + "\n");
      }
    } else if (out) {
      dtWriteOut("[发送失败] " + (e.message || e) + "\n");
    }
  }
  dtLoadItems();
}

/**
 * 关闭一个会话：只把它从任务台左栏拿掉，**会话文件一动不动**。
 *
 * 关闭记在浏览器里（00-core.js 的 boardClosedSet）而不是工作区：这只描述
 * "这个窗口现在想看哪些"，换台机器不该带着别人的列表偏好。想找回来点 🕘。
 *
 * 正在生成的会话也照关：后端那条流不归列表管，重新打开照样接着看。
 */
function dtCloseChat(item) {
  if (!item || !item.id) return;
  boardClosedSet(item.ws || "", item.id, true);
  // 关掉的正是眼前这个：面板得清空，否则左边没了、右边还挂着它的正文，
  // 而下一拍的 dtLoadItems 也找不到能点亮的那一行。
  if (DT.key === dtKey("chat", item.ws, item.id)) {
    DT.key = "";
    DT.chat.sid = "";
    DT.chat.ws = "";
    DT.chat.stageKeep = null;
    DT.chat.stageSig = "";
    const sb = $("dtStage");
    if (sb) { sb.classList.add("hidden"); sb.innerHTML = ""; }
    const log = $("dtLog");
    if (log) log.textContent = "";
    dtHead();
    boardPane("chat");
  }
  DT.sig = "";
  dtLoadItems();
  toast("已关闭，点左栏的 🕘 可以点回来");
}

/**
 * 「历史会话」：任务台左栏头上那个 🕘。
 *
 * 按工作区分组列**所有**工作区：组内先是左栏此刻列着的会话，再是被
 * 「关闭会话」拿掉的（图标 🕘）。关闭过的那行点一下就撤销那次关闭并打开它；
 * 会话内容一直在 `<工作区>/.ai/sessions/<sid>.json` 里，从来没被删过。
 *
 * 为什么必须分组出组头：15 个工作区的会话平铺成一条流时，用户看不出这个
 * 弹窗到底覆盖了哪些空间，会以为"只列了当前的"。所以连**一条会话都没有**
 * 的工作区也出一个组头并写「没有会话」—— 组清单与左栏 keys 用的是同一份
 * （DT.workspaces ∪ DT.remotes），组序也复用 dtGroupScores，不另立一套。
 */
function dtOpenHistory() {
  const body = document.createElement("div");
  const sec = (title) => {
    const d = document.createElement("div");
    d.className = "sess-sec-title";
    d.textContent = title;
    return d;
  };
  const empty = (text) => {
    const d = document.createElement("div");
    d.className = "sess-sec-empty";
    d.textContent = text;
    return d;
  };
  const row = (it, closed) => {
    const d = document.createElement("div");
    d.className = "node";
    d.innerHTML = '<span class="arrow"></span><span class="ico">'
      + (closed ? "🕘" : "💬") + '</span><span class="nm"></span>';
    let nm = it.name + (it.note ? "  （" + it.note + "）" : "");
    if (it.ask) nm += "  !";
    if (it.running) nm += "  · 运行中";
    d.querySelector(".nm").textContent = nm;
    d.title = (closed ? "已关闭，点击打开（回到左栏）" : "点击切换到它")
      + (it.ws ? "\n" + (typeof wsLabel === "function" ? wsLabel(it.ws) : it.ws) : "");
    d.addEventListener("click", async () => {
      if (closed) boardClosedSet(it.ws || "", it.id, false);
      closeModal();
      await dtLoadItems();
      dtSelect(it);
    });
    return d;
  };

  const live = DT.items.filter((x) => x.kind === "chat");
  const gone = DT.closedItems || [];
  const liveSet = new Set(live);

  // 先把两类会话按工作区归堆（ws 用原始串，与 boardClosedGet 的键同一份写法）
  const groups = new Map();
  for (const it of live.concat(gone)) {
    const k = it.ws || "";
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(it);
  }

  // 组清单与组序都照左栏 dtPaintList 来：keys = 有会话的 ∪ 全部已知工作区，
  // 空组靠 dtGroupScores 的基线留在原位，不会沉底。
  const keys = Array.from(new Set([
    ...groups.keys(),
    ...(DT.workspaces || []),
    ...(DT.remotes || []),
  ]));
  DT.wsSeen = DT.wsSeen || {};
  const score = dtGroupScores(keys, groups, DT.seenAt || {}, DT.wsSeen);
  keys.sort((a, b) => {
    if (!a) return 1;
    if (!b) return -1;
    const sa = score.get(a) || 0, sb = score.get(b) || 0;
    if (sa !== sb) return sb - sa;
    return a.localeCompare(b);
  });

  let shown = 0;
  for (const ws of keys) {
    // 组内顺序同左栏：按「用户最后发送时刻」降序，没发送过的沉到最后
    const rows = dtSortItems(groups.get(ws) || []);
    const ls = rows.filter((it) => liveSet.has(it));
    const gs = rows.filter((it) => !liveSet.has(it));
    shown += ls.length;
    // 组头只在有已关闭项时才带那一截，15 个空间全是「左栏 1 · 已关闭 0」太吵
    body.appendChild(sec(
      (ws ? (typeof wsLabel === "function" ? wsLabel(ws) : ws) : "未归属")
      + "（左栏 " + ls.length + (gs.length ? " · 已关闭 " + gs.length : "") + "）"));
    for (const it of ls) body.appendChild(row(it, false));
    for (const it of gs) body.appendChild(row(it, true));
    if (!rows.length) body.appendChild(empty("没有会话"));
  }

  // 一个都没关过时补一句怎么关，否则弹窗里「已关闭 0」看着像坏了
  if (!gone.length) {
    body.appendChild(empty("还没有关闭过的会话：右键一个会话 →「关闭会话」就会记在这儿，随时能点回来"));
  }

  openModal("历史会话 · " + keys.length + " 个工作区（左栏 " + shown
    + " · 已关闭 " + gone.length + "）", body, null);
}

/**
 * 复制一段文本到剪贴板（任务台自己用）。
 *
 * 内核没有全局的 copyText —— adb / svn 两个插件各带一份私有的（见
 * `plugins/adb_tools/web/logcat.js` 的 copyText、`plugins/svn_tools/web/svn.js`
 * 的 svnCopyText）。任务台在**内核**这一层，不该依赖某个插件是否启用，
 * 所以这里再写一份最小的：有 clipboard API 就走它，没有（老浏览器、
 * 非安全上下文）退回临时 textarea + execCommand，两种都失败就直说，
 * 别假装复制成功了。
 */
function dtCopyCmd(text) {
  const t = String(text == null ? "" : text).trim();
  if (!t) { toast("这条没有命令记录，没东西可复制", true); return; }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(t)
      .then(() => toast("已复制"))
      .catch(() => toast("复制失败，请手动选中复制", true));
    return;
  }
  const ta = document.createElement("textarea");
  ta.value = t;
  ta.style.cssText = "position:fixed;left:-9999px;top:0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
  ta.remove();
  toast(ok ? "已复制" : "复制失败，请手动选中复制", !ok);
}

/**
 * 重新运行这条常驻终端最后跑过的那条命令。
 *
 * 命令来自**服务端**（`_term_job_last_cmd` 在往 shell 写命令时记的），所以
 * 别的窗口、甚至上次刷新之前在这台终端里跑过的也能重跑 —— 只记在前端的话，
 * 换个窗口就不知道了。
 *
 * 执行复用 dtRunCmd 那条通道：回显、历史、shell 掉了自动重建，行为完全一致。
 */
async function dtRerunLast(item) {
  const cmd = String((item && item.lastCmd) || "").trim();
  if (!cmd) { toast("这条终端还没跑过命令"); return; }
  await dtSelect(item);            // 先切过去，DT.term.job 才指向这台终端
  const ip = $("dtCmd");
  if (ip) ip.value = cmd;
  await dtRunCmd();
}

/**
 * 重新运行一条**一次性命令**（列表里那种 `gradlew.bat …` 的记录）。
 *
 * **原地重跑**：复用这条记录自己的 job id。后端 `_term_job_begin` 会把账本里
 * 那一条重置（清空输出、t0、seq 归零），所以列表里还是那一行、输出从头再来 ——
 * 以前每次开新 id，右键三次就多出三行 `gradlew.bat …`，看着像点了三次构建。
 *
 * 走和主窗口终端同一个接口 `/api/exec`，输出照旧由 `/api/term/tail` 轮询。
 * 但响应流必须**读空**：不读的话后端往 SSE 写会被 TCP 背压卡住，命令看着像
 * 卡死不动。这里用 readSSE 空回调把流抽干，界面上一行都不画。
 */
async function dtRerunOnce(item) {
  const cmd = String((item && item.cmd) || "").trim();
  if (!cmd) { toast("这条命令已经不在记录里了"); return; }
  if (item.running) {
    // 复用同一个 job id 时不能和旧那轮重叠：旧进程的收尾会把新记录的
    // running/busy 复位、退出码写成旧的。要重跑先让它停。
    toast("这条还在跑，先停止再重跑", true);
    return;
  }
  const ws = (item && item.ws) || DT.term.ws || S.workspace || "";
  const cwd = (item && item.cwd) || ws;
  const job = item.id;              // 复用：原地刷新，不再新增一行
  try {
    const resp = await fetch("/api/exec", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + S.token,
      },
      body: JSON.stringify({ cmd, cwd, ws, job }),
    });
    if (!resp.ok || !resp.body) {
      const t = await resp.text().catch(() => "");
      toast("重新运行失败：" + (t || ("HTTP " + resp.status)), true);
      return;
    }
    readSSE(resp.body, () => {}).catch(() => {});
    DT.sig = "";
    await dtLoadItems();
    const fresh = DT.items.find((x) => x.kind === "term" && x.id === job);
    if (fresh) await dtSelect(fresh);
    else toast("已提交，刷新一下列表");
  } catch (e) {
    toast("重新运行失败：" + e.message, true);
  }
}

// ---------------------------------------------------------------------------
// 停止 / 关闭 / 启动
// ---------------------------------------------------------------------------
async function dtStop() {
  const item = DT.items.find((r) => dtKey(r.kind, r.ws, r.id) === DT.key);
  if (!item) return;
  // 标题栏那颗 ■ 和列表里那颗 ■ 走同一条路（会话 → 停生成；终端 → 停命令）。
  // 以前这里硬编码 /api/term/shell/kill，只会整壳杀，一次性命令反而停不掉。
  if (item.running) await dtStopItem(item);
  else dtHead();
}

/**
 * 重开终端：把这条多半已经断了的 shell 关掉，换一条新的。
 *
 * 为什么需要这条**自己这一侧**的出路：远端 PTY 半死时，后端的 busy 会一直是真的
 * （`_shell_pump_remote` 收不到 EOF，`_term_job_finish` 不执行），前端就只能一直
 * 显示"运行中"，命令也发不进去。修后端让它能识别死连接是主线（ssh keepalive +
 * 判活），但用户不该等着那一侧自己反应过来 —— 这里直接杀掉旧 job 再开一条：
 * 旧 job 一进 `_shell_kill`，chan / cli 就被关掉、账本也被摘掉，
 * 后端那条泵线程随之退出（见 web_agent 的 `_shell_pump_remote`）。
 *
 * 代价和后端停止键一样：cd / 环境变量随旧 shell 一起没了。
 */
async function dtRecoverTerm() {
  const job = DT.term.job;
  const ws = DT.term.ws || S.workspace || "";
  if (job) {
    // 它可能早就没了：404 是正常结果，不该挡住重开。
    try { await api("/api/term/kill", { job: job }); } catch (e) { /* 无所谓 */ }
  }
  dtStopTail();
  // job 由 dtNewTerm 清（它顺手清 out / off / key 这些），这里只补它的判活闸。
  DT.term.retryAt = 0;
  DT.term.lastRx = Date.now();
  await dtNewTerm(ws);
  toast("已重开终端（旧的那条多半已经断了，cd / 环境变量会丢）");
}

/**
 * 下一拍隔多久（毫秒）。
 *
 * 上一版是写死的 1000ms：不管有没有东西在动，每秒都重拉一遍左列表 + 当前会话
 * 正文。跑几个会话时这一秒就是十几条短连接（服务端 HTTP/1.0，每条一个新 TCP），
 * 界面越用越涩。现在按"有没有东西在动"分档：
 *   · 有会话在跑 / 有题在等答 → 1s（耗时秒数在涨、正文在长，用户正盯着看）
 *   · 空闲 → 3s（只用来发现"别处又开跑了"）
 *   · 窗口在后台 → 5s（没人看）
 */
function dtNextDelay() {
  if (document.hidden) return 5000;
  const live = !!DT.chat.running || DT.items.some((r) => r.running || r.ask);
  return live ? 1000 : 3000;
}

/** 自排下一拍（用 setTimeout 而不是 setInterval：每拍之间按当时的忙闲重新定时）。 */
function dtSchedule(ms) {
  if (DT.timer) { clearTimeout(DT.timer); DT.timer = 0; }
  const delay = (ms === undefined) ? dtNextDelay() : ms;
  DT.timer = setTimeout(async () => {
    DT.timer = 0;
    if (!DT.on) return;          // 窗口关了就不再排（重开时 dtBuild 会重新起）
    try { await dtTick(); } catch (e) { /* 这一拍失败无所谓，下一拍照旧 */ }
    if (!DT.on) return;
    dtSchedule();
  }, delay);
}

async function dtTick() {
  // 防重入：上一拍还没回来（网络慢 / 服务端正忙）就跳过这一拍。
  // 以前是裸的 setInterval(1000)，没有这个判断 —— 服务端一忙，请求就一拍接
  // 一拍地叠上去，越忙越叠、越叠越忙（每轮还是一条新 TCP）。
  if (DT.busy) return;
  DT.busy = true;
  try {
    await dtTickInner();
  } finally {
    DT.busy = false;
  }
}

async function dtTickInner() {
  // 兜底：窗口启动那一刻漏掉的广播（主窗口在订阅前发的）会躺在队列里
  dtTakeAttachAll();
  // 左列表和当前会话正文**并行发**：两者互不依赖（dtPollChat 只认
  // DT.chat.sid / ws，而这两样只会在下面那条附件分支的 dtSelect 里变，
  // 那时这份 chat 结果早就回来了）。串行时一拍耗时 = 两段之和，服务端一忙
  // （几个会话同时生成、抢 GIL）就拖成几百毫秒，观感是一顿一顿。
  const pItems = dtLoadItems();
  // 只在这个窗口选中的是会话时才先发正文：选中终端时 DT.chat.sid 还留着
  // 上一个会话的值，照发就是一条无用的请求。
  const pChat = DT.key.startsWith("chat|") ? dtPollChat() : null;
  await pItems;
  // 附件先到了、但当时列表还没加载出来（选不了会话）：补一次自动选中。
  // 优先按附件**所属工作区**选第一个会话（见 dtWsOfPath），否则退回全局第一个。
  if (S.attachments.length && !DT.key.startsWith("chat|")) {
    const fromWs = dtWsOfPath(
      (S.attachments.find((a) => a && a.path) || {}).path || "");
    const pick = (fromWs
      ? DT.items.find((r) => r.kind === "chat"
        && dtWsKey(r.ws) === dtWsKey(fromWs))
      : null) || DT.items.find((r) => r.kind === "chat");
    if (pick) { await dtSelect(pick); return; }
  }
  const item = DT.items.find((r) => dtKey(r.kind, r.ws, r.id) === DT.key);
  if (item && item.kind === "term") {
    // 已经发出去的那条正文请求还是要等回来（它按 myKey 自校验，切走了就丢弃），
    // 不能留一个没人 await 的 Promise：DT.busy 会被提前放开，下一拍就叠上来。
    if (pChat) await pChat;
    // 本窗口自己那条命令的输出走 SSE，不要再 tail 一遍（会重复）。
    // 常驻终端这条：dtEnsureTail 只是"确认流还连着"，不连才建 —— 输出不再
    // 依赖这一拍的节奏（以前是这里 await 一次 /api/term/tail，最快 1s 一批）。
    if (item.id !== DT.ownJob) dtEnsureTail();
    // 状态行要每拍重算：卡住的时候**没有任何事件**会推它（没输出就没推送），
    // 不在这儿刷，那句「⟳ 重开终端」永远等不到出现的时机。
    dtHead();
  } else if (pChat) {
    await pChat;
  } else {
    dtHead();
  }
}

/**
 * 主界面内嵌：把 #board 搬进会话面板，当普通容器用（2026-12-10）。
 *
 * 为什么是"搬 DOM"而不是照任务台重写一套：任务台的渲染（dtBuild / dtSelect /
 * dtPollChat / dtChatTail）已经完整，重写必分叉。这里只换宿主 —— 把 `#board`
 * 从 `.main` appendChild 进去、摘掉 `hidden`，它就成了会话区的内容。
 *
 * 和 openDetachedBoard 的关系：那边是独立窗口（`dtOn()` 为真），这边是主界面
 * （`dtOn()` 恒 false）。所以 `DT.on` 是唯一开关，**`dtOn()` 一行不动** ——
 * 主窗口那个 setInterval 里 `if (dtOn()) return` 还靠它判断"任务台开着没"。
 */
function dtEmbedInto(hostEl) {
  if (DT.on) return;                        // 已经内嵌过（enterApp 可能被调两次）
  const el = $("board");
  if (!el || !hostEl) return;
  hostEl.appendChild(el);
  el.classList.remove("hidden");
  el.classList.add("in-panel");
  DT.on = true;
  dtBuild();
  dtSchedule();
  // 主界面进来时已经有一个活动会话：立刻让 #bdChat 铺它，否则右栏是空的，
  // 用户得自己再去点一次标签才看到东西。
  const cur = (S.activeSid && S.tabs) ? S.tabs[S.activeSid] : null;
  if (cur && cur.sid) {
    try {
      const p = dtSelect({ kind: "chat", ws: cur.ws, id: cur.sid });
      if (p && p.catch) p.catch(() => { /* 铺不出来就等用户点标签 */ });
    } catch (e) { /* 同上 */ }
  }
}

/** enterApp 末尾调用：把界面切成"只有任务台"。 */
function openDetachedBoard() {
  if (!dtOn() || DT.on) return;
  const el = $("board");
  if (!el) return;
  DT.on = true;
  // 标题必须和主窗口区分开：后端和托盘靠"Chrome_WidgetWin_1 + 标题前缀"
  // 认那个 --app 主窗口，而任务台的页面标题本来一模一样。于是「⌂」找到的
  // 是**自己这个窗口**，把它提到前台 —— 它本来就在前台，看着就是"点了没
  // 反应"，还一本正经地报告成功。
  // ⚠️ 这里的 "FREE_AI" 前缀和 "TASKS" 标记都是**硬耦合**：
  // web_agent.py 的 _APP_WINDOW_TITLE / tray.py 的 APP_TITLE 认前缀，
  // 后端和托盘都靠 "TASKS" 把任务台和主窗口区分开。改一处而漏另一处
  // 不报错，症状是「⌂ 点了没反应」「托盘双击每次新开一个窗口」。
  // 全大写是用户指定的显示风格（与 FREE_AI 一致），匹配是区分大小写的。
  document.title = "FREE_AI · TASKS";
  el.classList.remove("hidden");
  dtBuild();
  boardPane("chat");

  // 「＋」= 菜单两项（本地目录 / 远程 SSH），与主工作台的 #wsAdd 口径一致。
  // stopPropagation 见 dtAddMenu 的注释：document 上的 hideCtx 会把菜单收掉。
  const addRemote = $("bdAddRemote");
  if (addRemote) {
    addRemote.classList.remove("hidden");
    addRemote.addEventListener("click", (ev) => {
      ev.stopPropagation();
      dtAddMenu(ev.currentTarget);
    });
  }
  // 「历史会话」：被「关闭会话」拿掉的会话从这儿点回来。和「＋」一样只在独立
  // 任务台里露出来 —— 嵌在主界面时左栏整列都不显示（.board.in-panel .bd-side）。
  const histBtn = $("bdHist");
  if (histBtn) {
    histBtn.classList.remove("hidden");
    histBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      dtOpenHistory();
    });
  }
  // 主界面入口：主窗口被关掉之后，任务台这边没有任何回去的路
  // （之前只能自己敲 http://127.0.0.1:8000/ 或翻收藏夹）。
  const mainBtn = $("bdMain");
  if (mainBtn) {
    mainBtn.classList.remove("hidden");
    mainBtn.addEventListener("click", async () => {
      const note = (msg, data) => {
        try { if (typeof rtLog === "function") rtLog("board.home", msg, data); } catch (e) { /* 忽略 */ }
      };
      // opener 就是打开本窗口的那个主窗口。有就顺手试一次 —— 但**绝不就此
      // return**：Chrome 对跨窗口 focus 经常是"调用成功、窗口纹丝不动"，
      // 提前 return 的结果就是用户点了没反应，而真正有效的后端那条路没走。
      let openerOk = false;
      if (window.opener && !window.opener.closed) {
        try { window.opener.focus(); openerOk = true; } catch (e) { /* 跨源，忽略 */ }
      }
      // 让主窗口自己 focus 一次：同源广播一定能到，它聚焦自己通常被允许
      if (typeof BOARD_CH !== "undefined" && BOARD_CH) {
        try { BOARD_CH.postMessage({ type: "board-focus" }); } catch (e) { /* 忽略 */ }
      }
      // 真正能生效的那条：后端用 Win32 枚举窗口 + 借前台资格提上来。
      // 必须给个 body —— api() 没 body 就发 GET，而这接口只在 POST 分支上。
      let r = null;
      try {
        r = await api("/api/app/focus", {});
      } catch (e) {
        note("接口失败", { err: String((e && e.message) || e) });
      }
      note("结果", { opener: openerOk, ok: !!(r && r.ok) });
      if (r && r.ok) {
        if (typeof toast === "function") toast("已切回主窗口");
        return;
      }
      if (openerOk) {
        // 主窗口确实开着，只是系统不让抢前台：别再多开一个标签页，
        // 让用户点任务栏那一下更省事。
        if (typeof toast === "function") toast("主窗口在后台，请点一下任务栏", true);
        return;
      }
      // 连引用都没有（主窗口被关了 / 手动打开的任务台）：只能新开。
      window.open("/", "agent-main");
    });
  }
  $("bdClose").addEventListener("click", () => window.close());
  $("bdStop").addEventListener("click", () => dtStop());
  // 状态行在"卡住了"的时候（dtHead 里置的 DT.term.stuck）变成可点的「⟳ 重开终端」。
  // 平时点它不做任何事 —— 那里本来只是一行字。
  $("bdStatus").addEventListener("click", () => {
    if (DT.term.stuck) dtRecoverTerm();
  });
  // 标题栏「md 目录」：打开这条会话的 md 归档目录（.ai/history）。
  // ws 由 dtHead 写在 dataset 上（每轮都会刷新），这里只负责转给 dtOpenMdDir。
  const revealBtn = $("bdReveal");
  if (revealBtn) {
    revealBtn.addEventListener("click", () => {
      dtOpenMdDir(revealBtn.dataset.ws || "");
    });
  }
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !e.isComposing) window.close();
  });

  // 主窗口「加入对话」→ 广播立刻到（队列是窗口还没加载完时的兜底）。
  // 先订阅再读队列：这中间的广播能收到，队列里重复的靠 DT.seen 去重。
  if (typeof BOARD_CH !== "undefined" && BOARD_CH) {
    BOARD_CH.onmessage = (e) => {
      const d = e.data || {};
      if (d.type === "attach") {
        dtAddAttach([d.item]);
        boardTakeAttach();          // 广播已送达，队列里那份没用了
      } else if (d.type === "board-ping") {
        try { BOARD_CH.postMessage({ type: "board-pong" }); } catch (err) { /* 忽略 */ }
      } else if (d.type === "board-close") {
        try { window.close(); } catch (err) { /* 浏览器不让关就留着 */ }
      } else if (d.type === "board-focus") {
        try { window.focus(); } catch (err) { /* 忽略 */ }
      } else if (d.type === "model-changed") {
        // 主窗口切了模型（顶栏那个下拉）→ 本窗口跟着重画
        S.model = d.model || S.model;
        S.endpoint = d.endpoint || "";
        dtRenderModel();
      } else if (d.type === "compact-changed") {
        // 对面的窗口切了档位（全局）→ 本窗口下拉跟着拨过去
        S.compactMode = d.compact_mode || "auto";
        dtRenderCompact();
      } else if (d.type === "reveal-tree-ack") {
        // 主窗口说它在文件树里有没有定位到（fail 时本地再退回资源管理器）
        const cb = DT_REVEAL_WAITS.get(d.id);
        if (cb) cb(d.ok ? "ok" : "fail");
      } else if (d.type === "open-file-ack") {
        // 主窗口告诉我们那个文件到底开没开
        const timer = DT_OPEN_WAITS.get(d.id);
        if (timer) {
          clearTimeout(timer);
          DT_OPEN_WAITS.delete(d.id);
        }
        if (d.ok) {
          toast("已在主窗口打开：" + baseName(d.path || ""));
        } else {
          toast("打开失败：" + (d.error || "未知原因"), true);
        }
      }
    };
    // 告诉主窗口"我活着"（主窗口可能比我们晚加载，它会自己发 ping）
    try { BOARD_CH.postMessage({ type: "board-hello" }); } catch (err) { /* 忽略 */ }
  }
  // 关窗口时告诉主窗口把按钮熄灭。beforeunload 在点 ✕ / Esc / window.close 时都会走。
  window.addEventListener("beforeunload", () => {
    try {
      if (typeof BOARD_CH !== "undefined" && BOARD_CH) {
        BOARD_CH.postMessage({ type: "board-bye" });
      }
    } catch (e) { /* 忽略 */ }
  });
  dtTakeAttachAll();
  dtHead();          // 先把标题栏画出来（含「目录」按钮的显隐），别等第一次轮询

  // 切回前台时立刻补一拍：后台是 5s 一拍，回来的第一秒不该还看着旧数据
  document.addEventListener("visibilitychange", () => {
    if (!DT.on || document.hidden) return;
    dtSchedule(0);
  });
  dtTick().catch(() => {});
  dtSchedule();
}
