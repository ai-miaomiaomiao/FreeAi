// 消息渲染 / 工具调用 / 发送 / 附件
// 从 index.html 拆出（原第 1723-2255 行）。
// ---------------------------------------------------------------------------
// 消息渲染
// ---------------------------------------------------------------------------
// 多标签页：每个会话一个独立的消息容器（box），`msgBox` 只指向「当前显示的」
// 那一个。所有渲染函数都通过它工作，所以只要切换指向，同一套代码就能服务
// 多个标签页，不用把每个函数都改成传参。
//
// 用 getter 而不是常量：切换标签时只改 S.tabs[active].box，不用重建节点、
// 也不会因为闭包捕获了旧容器而把消息写进隐藏的标签页。
function curTab() {
  const sid = S.activeSid;
  return (sid && S.tabs[sid]) || null;
}

function curBox() {
  const t = curTab();
  return t ? t.box : null;
}

// 兼容老代码：以前到处写 msgBox.innerHTML / msgBox.scrollTop，
// 用 Proxy 把读写都转发到当前活动容器，省得改几十处调用点。
const msgBox = new Proxy({}, {
  get(_t, k) {
    const b = curBox();
    if (!b) return typeof k === "string" && k.startsWith("add") ? () => {} : undefined;
    const v = b[k];
    return typeof v === "function" ? v.bind(b) : v;
  },
  set(_t, k, v) {
    const b = curBox();
    if (b) b[k] = v;
    return true;
  },
});

function clearMessages(tab) {
  const b = tab ? tab.box : curBox();
  // 整块换 DOM 是「卡片自己消失」的第一嫌疑人：未折叠的人工作业卡、（更糟的是）
  // 正开着还没敲完的自定义输入框都会跟着没。切会话 / 重铺都会走到这里，
  // 所以留一条人数 + 草稿长度，事后能跟用户说的时间点对上。
  // 作业卡现在挂在 box 末尾（见 renderHandoff），不再被段重排摘掉；但**这一条**
  // 仍然会把它清掉：切会话、刷新后重铺都走这里，清完不会自己回来（主窗口没有
  // 像 ask 那样的补画兜底）。区别是现在至少留下 handoff.cut，能对上是哪一次。
  if (b) {
    let n = 0;
    let draft = 0;
    for (const id in handoffNodes) {
      const c = handoffNodes[id];
      if (!c || !c.isConnected || c._done || !b.contains(c)) continue;
      n++;
      const inp = c.querySelector(".ask-custom-in");
      if (inp) draft = String(inp.value || "").length;
    }
    if (n) {
      rtLog("handoff.cut", "清消息区", {
        n: n, draft: draft,
        tabWs: (tab && tab.ws) || "", tabSid: (tab && tab.sid) || "",
      });
    }
    b.innerHTML = "";
  }
  // 停靠位里的块不在 b 里面（它们在 #thinkDock），清消息区清不到它们。
  // 不在这里一起清掉的话，切会话后那块「思考中…」会永远钉在输入框上方：
  // 它原来那一行已经没了，永远收不到「思考结束」事件，标题就一直是思考中。
  if (typeof dockPurge === "function") dockPurge(tab);
  S.attachments = [];
  renderAttachments();
}

/**
 * 消息区最多留多少行 DOM。
 *
 * 完整历史一直在 `<工作区>/.ai/sessions/ui/<sid>.json` 里，这里只是不给浏览器
 * 无限堆节点：聊上几百轮之后，光 markdown 渲染出来的节点就够让滚动和重绘变卡
 * （本次"用久了界面卡死"的内存大头之一）。
 *
 * 注意它管的是**当前铺了多少**：首屏只铺 UI_TAIL_MESSAGES 条，往回翻
 * 是用户主动点的（loadOlder），所以正常会话根本碰不到这个上限。
 */
const MSG_MAX_ROWS = 200;

/**
 * 打开会话时先铺几条。
 *
 * 后端现在把「界面历史」单独落盘（`.ai/sessions/ui/<sid>.json`），一次给多少
 * 由这个数字决定：给最后 20 条，一屏多一点 —— 打开会话先看最近的上下文，
 * 不是从头复习。更早的点顶部「加载更早」往回翻，见 loadOlder。
 */
const UI_TAIL_MESSAGES = 20;

/** 点一次「加载更早」往回多要几条（一屏量级；和 UI_PAGE_MESSAGES 对应）。 */
const UI_PAGE_MESSAGES = 20;

/** 超了就从最旧的删。只删消息行 —— 将来若在框里加提示节点，不会被误伤。 */
function trimMessages(box) {
  while (box.children.length > MSG_MAX_ROWS) {
    const first = box.firstElementChild;
    if (!first || !first.classList.contains("row")) break;
    box.removeChild(first);
  }
}

function nearBottom(tab) {
  const b = tab ? tab.box : curBox();
  if (!b) return true;
  return b.scrollHeight - b.scrollTop - b.clientHeight < 80;
}

function scrollToBottom(force) {
  scrollToBottomTo(null, force);
}

function scrollToBottomTo(tab, force) {
  const t = tab || curTab();
  if (!t) return;
  // 自动跟随是按标签记的：后台标签在自己滚，不该影响前台那个
  if (force) t.autoScroll = true;
  // 判据只剩这一个开关：开着才贴底。谁把它关了、为什么关，全在 25-tabs.js
  // 的 scroll 监听里（只看人手的滚动方向）—— 这里不再检查「用户刚动过手没」，
  // 因为人手上翻的那一下已经把 autoScroll 置 false 了，重复判一次只会让
  // 「滚到底之后紧接着来的流式输出」被白挡 200ms（看着像卡住）。
  if (t.autoScroll === false) return;
  scrollBoxToEnd(t.box);
}

function nowMs() {
  return (typeof performance !== "undefined" && performance.now)
    ? performance.now() : Date.now();
}

/**
 * 改消息区 `scrollTop` 的**唯一**入口。
 *
 * 为什么要收口：这个文件里前后有五处在直接写 `scrollTop`
 * （滚到底、滚到卡片、加载更早保位、收缩卡片、思考块停靠），其中只有一部分
 * 跟 25-tabs.js 的 scroll 监听打过招呼。漏掉的那几脚会被监听当成「用户上翻」，
 * 于是 `autoScroll` 被永久置 false —— 表现就是「这一轮之后再也不跟随」。
 * 收成一个函数后，**打招呼这件事不可能被漏掉**，新加的滚动也自动有。
 *
 * 另外两条硬约束：
 *
 * 1. **不在布局上就不写**。`clientHeight == 0`（面板 display:none、标签刚被切走、
 *    重排还没跑）时写进去的 scrollTop 会被浏览器夹成 0，等真正显示出来就是
 *    「视口跑到最老的地方」。宁可不滚：切回来本来就有 forceScrollToBottom。
 * 2. **目标值必须夹到 [0, scrollHeight - clientHeight]**。调用方常传
 *    `scrollHeight` 想贴底，但贴底的合法上限是 `scrollHeight - clientHeight`；
 *    多出来的那截会被浏览器夹掉，落点就不是调用方要的那个位置。
 *
 * 写之前会给容器打一笔 `_progAt`（见 `_nowP`）：25-tabs.js 的跟随开关拿它把
 * 「程序自己滚的」和「人手上翻」分开。不打这一笔，内容变矮（md 从半截表格变完整、
 * trimMessages 裁剪）让浏览器夹小 scrollTop 的那次 `dy<0` 就会被判成人手上翻，
 * 跟随被**永久**关掉 —— 之后内容再长、视口不动，用户看到的就是「往上滚、钉不住底」。
 *
 * `tag` 只在 `window.__scrollDebug = true` 时打进 console，用来查「这一脚是谁踢的」。
 */
const _nowP = () => (typeof performance !== "undefined" && performance.now)
  ? performance.now() : Date.now();

/** 完整档的校正窗口：够覆盖图片 / CJK 字体回填，又不至于排长帧。 */
const PIN_WINDOW_MS = 300;

function setBoxTop(b, want, tag) {
  if (!b) return 0;
  if (!b.isConnected || !b.clientHeight) return b.scrollTop || 0;
  const max = Math.max(0, b.scrollHeight - b.clientHeight);
  const v = Math.max(0, Math.min(max, Number(want) || 0));
  const cur = b.scrollTop;
  // 已经在目标位置（误差 1px 内）就别动，但**记账照记**：一直贴底的会话每帧都
  // 走这条短路（内容这两帧没长高），不记的话 `_pinTop` 永远是 null，人手上翻
  // 就再也认不出来 —— 症状正是"贴着底的时候怎么滚都滚不动"。
  if (Math.abs(v - cur) < 1) { b._pinTop = cur; return cur; }
  b._progAt = _nowP();
  // 取证：这一脚是不是踩在人刚滚到的位置上（人手 3 秒内动过、位移 >4px）。
  // 只在命中时才走 rtStall（自带 10 秒限流），热路径其余开销是几次字段比较。
  const tbk = b._tab;
  if (tbk && tbk._userScrollAt && Math.abs(v - cur) > 4) {
    const dtk = _nowP() - tbk._userScrollAt;
    if (dtk >= 0 && dtk < 3000) {
      rtScroll("scroll.kick", "程序滚动覆盖人手", {
        path: tag || "?", from: Math.round(cur), to: Math.round(v), dt: Math.round(dtk),
      });
    }
  }
  b.scrollTop = v;
  // 记「程序把自己写到了哪」：贴底每帧都会走到这里，用户在两次写入之间往上翻，
  // 下一帧 `pinBoxBottom` 就靠这个差值认出「人拉过去了」，详见 `userPulledUp`。
  b._pinTop = b.scrollTop;
  if (typeof window !== "undefined" && window.__scrollDebug) {
    try {
      console.log("[scroll]", tag || "?", cur, "->", v, "(max " + max + ")",
        window.__scrollTrace ? ("sh " + b.scrollHeight + " ch " + b.clientHeight) : "");
    } catch (e) { }
  }
  return v;
}

/**
 * 面板刚从 `display:none` 变 `flex` 时，把视口直接放到最底部。
 *
 * 为什么不走 `setBoxTop`：它第一道守卫是 `!b.clientHeight` 时**不写**。那条守卫
 * 是为「真的不在布局上」（标签被切走、重排还没跑）准备的，而切标签那一刻恰恰是
 * 面板刚被点亮 —— `display:flex` 已经生效，读 `scrollHeight` 会强制重排拿到刚
 * 生效的布局，但 `clientHeight` 在这次重排之前仍是 0，于是这次写被静默丢弃，
 * 只剩 rAF 那一脚，用户看到的就是「从第一行闪到最后」。
 *
 * 所以这里**不过 clientHeight 守卫、也不自己夹 [0, max]**：读 `scrollHeight`
 * 已经强制了一次重排，落点交给浏览器按新的 max 夹，一定落在合法区间。
 * 只用在「面板刚变可见」这一种情形；流式每拍仍走 `setBoxTop`（那边有
 * 「已经在目标位置就别动」的短路，热路径不能少）。
 */
function jumpBoxBottom(box) {
  if (!box) return 0;
  // 取证用（`window.__scrollTrace = true`）：写前的 top 和量到的 sh / ch 全留一份。
  // 只有写后值的话，分不清「量到的本来就是假底部」和「写对了又被别人覆盖」。
  const tr = typeof window !== "undefined" && window.__scrollTrace;
  const before = tr ? box.scrollTop : 0;
  const sh = tr ? box.scrollHeight : 0;
  const ch = tr ? box.clientHeight : 0;
  box._progAt = _nowP();
  box.scrollTop = box.scrollHeight;
  box._pinTop = box.scrollTop;     // 与 setBoxTop 同样记账，见 userPulledUp
  if (typeof window !== "undefined" && window.__scrollDebug) {
    try { console.log("[scroll] jump ->", box.scrollTop); } catch (e) { }
  }
  if (tr) {
    try { console.log("[scroll] jump", before, "sh", sh, "ch", ch, "->", box.scrollTop); } catch (e) { }
  }
  return box.scrollTop;
}

/**
 * 切标签的逐帧取证（`window.__scrollTrace = true` 才生效）。
 *
 * 与 `__scrollDebug` 分工：后者只在写入点打一行「谁写的」，这个是每帧量一次
 * 「现在是多少」—— 专治两种查不出的情形：写完被第三方覆盖、高度还在回填。
 * 连打 8 帧就停；中途 `S.activeSid` 变了也停（用户又切走了，不是这次的现象）。
 * 每行形如 `[strace] switch f3 1120 / 1920 / 800`（top / scrollHeight / clientHeight）。
 */
function scrollTrace(box, tag) {
  if (!box || typeof window === "undefined" || !window.__scrollTrace) return;
  if (typeof requestAnimationFrame !== "function") return;
  const sid0 = S.activeSid;
  let n = 0;
  const step = () => {
    if (S.activeSid !== sid0) return;
    try {
      console.log("[strace]", tag || "", "f" + n, box.scrollTop, "/", box.scrollHeight, "/", box.clientHeight);
    } catch (e) { }
    if (++n < 8) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}







/** 贴底每帧写底之前判「人把视口拉上去了」的容差：小于它算抖动。 */
const PIN_KICK_PX = 4;

/**
 * 人是不是正在往上翻 —— `pinBoxBottom` 每帧贴底之前先问一句。
 *
 * 认人的依据是序号：`box._userSeq`（25-tabs.js 的 wheel / touchmove / 翻页键各加 1）
 * 比 `box._pinSeq`（这条链上最后一次"确认过不是上翻"）大，说明有真实输入还没被处理。
 * 不用时间窗（以前是 `_userScrollAt` + 250ms）：那是时刻，主线程被别的会话的流式
 * 占住超过窗口就打点过期，人手上翻又认不出来，症状是「开着在跑的会话时怎么滚都被
 * 拽回底」。序号不会过期，只有真读到它的那一侧才追平。
 *
 * 光有序号也不够：交付时清正文、`trimMessages` 裁剪会让内容变矮，浏览器顺手把
 * `scrollTop` 夹小，那也是一次「比 `_pinTop` 更靠上」—— 那种情形没人按键，序号不动。
 * 两道判据都留着。
 */
function userPulledUp(box, px) {
  const pin = box._pinTop;
  if (pin == null || box.scrollTop >= pin - px) return false;
  return (box._userSeq || 0) > (box._pinSeq || 0);
}

/**
 * 钉到底：流式 / 回包 / 收尾都走这里。**与任务台的 `dtPinBottom`
 * （`37-detached.js:3665-3724`）同一套做法**，差别只有两处：写入口是 `setBoxTop`
 * （带夹位和 `__scrollDebug` 取证），守卫读的是主界面自己的 `autoScroll`。
 *
 * 三件事，少一件就有具体症状：
 *   · **帧合并**（`_pinQueued`）：流式每个 delta 都调一次，一帧能排十几个 rAF，
 *     每个都读 `scrollHeight`（强制同步布局），和用户正在做的滚动抢主线程 ——
 *     手感是"划一下顿一下"。
 *   · **短窗口内每帧校正**，直到 `scrollHeight` 连续两帧不变；轻量档（`light`）
 *     只补两帧就收，够流式用。**这一条是主界面以前缺的**：只写一次的话，
 *     `mdInto` 刚把正文交给 worker、DOM 还没变，写的是旧高度等于没写；等回包
 *     长高时又没人接管，视口就一路落在后面 —— 看起来是内容往上滚。
 *   · **cv-hold**：完整档给容器加这个 class。主界面的行已经恒 `visible`
 *     （`.sess-panel > .row`，见 style.css），所以这一步对行高不再有作用；
 *     保留它是为了和任务台同形状，以及万一哪天按需渲染被开回去，它就是那次
 *     拿真实高度的来源。
 *   · **人上翻就收手**：每帧写底之前先问 `userPulledUp`，命中就把跟随关掉、
 *     整轮不再写。缺这一条，流式中滚轮上翻会被下一帧写回底（症状：被拽回来、
 *     而且只有 delta 间隔大时才偶尔滚得动）。
 *
 * 世代号（`_pinGen`）：完整档抢占时把旧循环作废，否则两轮贴底会把视口往两个
 * 不同的高度拽。旧循环被世代挡住时**不会**清 `_pinQueued`（它只在正常收尾时清），
 * 所以抢占方必须自己清，否则后面再也排不进来。
 */
function pinBoxBottom(log, light) {
  if (!log) return;
  // 隐藏面板（被切走的标签）高度是 0：照样排 rAF、每帧读 scrollHeight，写却写不
  // 进去（setBoxTop 里也有同一道守卫），纯白烧帧。日志里 scroll.pin 的 sh:0 就是它。
  if (!log.clientHeight) return;
  const setTop = (v) => setBoxTop(log, v, light ? "pin" : "pinFull");
  const useHold = !light && log.classList;
  const hold = (on) => {
    if (useHold) log.classList.toggle("cv-hold", !!on);
  };
  if (log._pinQueued) {
    // 同一帧只排一次 —— 轻量档之间本来就是重复调用，合并掉即可。
    if (light) return;
    log._pinGen = (log._pinGen || 0) + 1;
    log._pinQueued = false;
  }
  log._pinQueued = true;
  const gen = (log._pinGen = (log._pinGen || 0) + 1);
  const until = _nowP() + PIN_WINDOW_MS;
  // frames 必须在 finish 之前声明：下面是「没有 rAF」的分支会直接调 finish。
  let frames = 0;
  const finish = () => {
    log._pinQueued = false;
    hold(false);
    // 取证：这一轮贴底贴了几帧、内容多高。和 ui.stall 的时间点对上，
    // 就能分清「贴底自己排了长帧」还是「别的东西占住了主线程」。
    rtScroll("scroll.pin", "贴底收尾", {
      path: "pin", light: light ? 1 : 0, frames: frames,
      sh: log.scrollHeight,
      auto: log._tab ? (log._tab.autoScroll !== false ? 1 : 0) : -1,
    });
  };
  if (typeof requestAnimationFrame !== "function") {
    finish();
    setTimeout(() => setTop(log.scrollHeight), 0);
    return;
  }
  // 完整档先**同步**贴一次：cv-hold 刚加上、还没参与过一次布局，只靠 rAF 的话
  // 本帧绘制用的仍是旧高度，观感是贴到底又跳一下。
  if (!light && !userPulledUp(log, PIN_KICK_PX)) {
    hold(true);
    setTop(log.scrollHeight);
  }
  let last = -1, steady = 0;
  const step = () => {
    // 世代变了 = 被打断，或者又开了一轮钉底（它自己会接着贴），这里别再动
    if (log._pinGen !== gen) return;
    // 跟随已经被关掉了（25-tabs.js 的 scroll 监听先跑了一步）→ 这帧也不能再写：
    // 写一次底等于把刚滚上去的那一段吞掉，观感是"滚上去又弹回"。
    const tb0 = log._tab;
    if (tb0 && tb0.autoScroll === false) { finish(); return; }
    // 人往上翻了就整轮收手：再写一次底等于把刚才那一滚吞掉，观感是被拽回来。
    // 和 25-tabs.js 的 scroll 监听不抢先后 —— 那边先跑的话 `scrollBoxToEnd`
    // 已经不会再来，这里只是补上「同一帧里 delta 先到」的那个窗口。
    if (userPulledUp(log, PIN_KICK_PX)) {
      const tb = log._tab;
      if (tb && tb.autoScroll !== false) {
        tb.autoScroll = false;
        paintSessDown(tb);
      }
      finish();
      return;
    }
    setTop(log.scrollHeight);
    // 这一帧之前的人手打点都确认过不算上翻（包括在底部滚不动的那种），追平掉：
    // 留着的话，后面内容变矮被夹小 `scrollTop` 时会被当成"人手上翻"。
    log._pinSeq = log._userSeq || 0;
    frames++;
    if (light) {
      if (frames >= 2) { finish(); return; }
      requestAnimationFrame(step);
      return;
    }
    const h = log.scrollHeight;
    if (h === last) steady++; else { steady = 0; last = h; }
    // 高度连续两帧不变 = 内容不再长，不用再排帧
    if (steady >= 2 || _nowP() >= until) { finish(); return; }
    requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

/**
 * 主界面的贴底入口：只看跟随开关，档位原样交给 `pinBoxBottom`。
 *
 * `full === true` 走完整档（首屏铺完历史 / 这一轮收尾），其余走轻量档。
 * 以前 `full` 是「加 cv-hold + 300ms 每帧校正」，现在档位只影响补几帧。
 */
function scrollBoxToEnd(b, full) {
  if (!b) return;
  const tb = b._tab;
  if (tb && tb.autoScroll === false) return;
  pinBoxBottom(b, !full);
}

/**
 * 把一张交付卡片的**顶边**送到视口下沿，而不是把内容滚到底。
 *
 * 卡片是追加在正文下方的新气泡，而正文 —— 也就是
 * 卡片「总结」段的那段话 —— 才是用户正在读的东西。滚到底等于把正文整体顶出屏幕上沿，
 * 卡片越高顶得越多（工具调用 / 改动文件 / 核验三块常常半屏以上），而且每次交付都
 * 必然走这条，所以观感是「一交付就往上跳一截」。贴底时滚到「卡片顶边 + PEEK」只移动
 * PEEK 像素：正文几乎原地不动，卡片在视口底端露出一条边，提示下面还有东西可看。
 *
 * 和 `scrollBoxToEnd` 一样排两帧：卡片虽然已经同步 paint 过（见 handleEvent 的
 * reset_text 分支），但 markdown 里的表格 / 代码块要这一帧重排完才有最终高度。
 *
 * **必须和同一帧里那次「滚到底」抢**：stats / trace 事件比 reset_text 先到，
 * 早就排好了 `scrollBoxToEnd` 的 rAF，而那一脚跑在卡片插入**之后** ——
 * 不管的话它会把视口直接甩到卡片最底部，正好是我们要避免的那个跳。
 * 好在 rAF 回调全在绘制之前执行，同一帧里后写的赢：这里紧跟着再滚一次，
 * 用户看到的直接就是最终位置，中间那一脚不会真的画出来。
 *
 * 第二帧再校一次：markdown 的表格 / 代码块、异步加载的图片，高度可能后面才定。
 *
 * **不设「只往下、不往回倒」的下限**。贴底时目标值本来就在当前位置下方（+PEEK），
 * 但上面那一脚可能已经滚过了头，这时恰恰要把它拉回来才算「正文不动」。
 * 内容不足一屏时目标值为负，由浏览器自己夹到 0。
 *
 * 真正的赋值走 `setBoxTop`（见上面的注释）。它会夹取落点：调用方要的是
 * 「卡片顶边 + PEEK」，而贴底时这个值可能超出 `scrollHeight - clientHeight`，
 * 裸写就会被浏览器夹成一个更靠上的位置。
 */
const CARD_PEEK = 8;

// 切标签时强制滚到底（不看 autoScroll）。
// 除了双 rAF，再加一个 ResizeObserver：图片是异步加载的，
// 加载完高度会再变一次，那一次不补滚就会停在中间。

/**
 * 一条消息行的骨架：`row.<cls>`，内容直接铺在行里（`row._inner === row`）。
 *
 * 抽出来是因为有**两条**画行的路：正常追加（addRow）和选择题记录补画
 * （askReplayTab）。后者不能走 addRow —— addRow 每行都 `trimMessages` +
 * `scrollToBottomTo`，两个都强制读写布局，补 N 条就是 N 次全量 reflow + N 次滚动，
 * 而补画完本来还会再统一裁一次、`renderMessages` 末尾还会再滚一次，这 N 次全是白做。
 * 长会话答过几十次，切一次标签整页要冻几百毫秒。
 *
 * 结构如果各写一份，迟早漂移成两套排版，所以只留这一份。
 *
 * 2026-12-09：外壳换成任务台那套 `.dt-msg`（单层 flex column），不再套
 * `.wrap > .inner` 两层。段引擎（02-segs-paint.js 的 segsPainter）本来就两边同一份
 * —— 任务台 `dtPaintChat` 只是 `dtPainter.paint(reset)`，没有另一套渲染可搬 ——
 * 唯一的分叉就是这个行外壳。两层 div 意味着两套 CSS、同一条排版规则改两遍。
 *
 * **`.row` 类必须保留**，三处认它：
 *   · `trimMessages`（:100 `classList.contains("row")`）；
 *   · `querySelectorAll(".row:not(.ask-hist):not(.load-more)")`；
 *   · `style.css:2642/2651/2662` 的 `.sess-panel > .row`（content-visibility 三条，
 *     管屏外行按需渲染与贴底期间的真实高度）。
 * 左右 12px 留白和宽度约束不再写在 JS 里（内联样式的老坑：写死 width 会盖住
 * `.wrap` 的 max-width，气泡顶满屏），改由 CSS 的 `.row.dt-msg` 给。
 */
function rowShell(cls) {
  const row = document.createElement("div");
  row.className = "row dt-msg " + cls;
  // 行本身就是内容容器：chatSt 注入的 getLog / makeLiveRow 都指向它，
  // 引擎认得「makeLiveRow 返回的就是 log」这种注入，不会 appendChild 自环。
  row._inner = row;
  return row;
}

function addRow(cls, tab, prepend) {
  // tab 不传就用当前活动标签；后台标签的流事件要写进它自己的容器，
  // 不能因为用户切走了就写错地方。
  const box = tab ? tab.box : curBox();
  if (!box) return null;
  const row = rowShell(cls);
  const inner = row._inner;
  if (prepend && box.firstChild) {
    // 往回加载更早的消息：插到顶部。**不裁、不滚到底** —— 裁了等于刚加载的
    // 立刻被 trimMessages 砍掉，滚到底则会把用户正在看的位置甩走。
    box.insertBefore(row, box.firstChild);
    // 这批行第一次露面也不用再「先强制渲染一次」：`.sess-panel > .row` 已经恒
    // `content-visibility: visible`，插进来就按真实高度参与布局。（以前这里加
    // 300ms 的 `.cv-hold` 再交回按需渲染，那条规则关掉后它已无作用。）
    return inner;
  }
  // 作业卡钉在消息区末尾（见 renderHandoff 的挂载注释）：新行要插到它**前面**，
  // 否则下一段正文会把卡挤到上面去，看着就跟卡没了差不多。
  const stick = lastHandoffCard(box);
  if (stick) box.insertBefore(row, stick); else box.appendChild(row);
  trimMessages(box);      // 超出上限就砍最旧的几行（历史仍在会话文件里）
  scrollToBottomTo(tab);
  return inner;
}

function addUser(text, attachmentNames) {
  return addUserTo(null, text, attachmentNames);
}

// 用户消息里带的附件，后端是**把正文整段拼进 content** 的（见 agent_llm.
// compose_user_text 生成的 `<file path="…" lines="…">正文</file>`）。
// 刚发出去时前端只显示附件名，看着很短；刷新 / 重开任务台走历史回显，
// 读到的就是这份带全文的 content —— 原样渲染的话，传过一个日志文件，
// 一条消息就能把整屏刷成几千行，自己说的那句话反而找不着了。
// 所以这里把附件块抽出来，气泡里只留一行「📎 文件名 · N 行」，点一下才展开正文。
const ATTACH_BLOCK_RE = /<(file|dir)\s+([^>]*)>([\s\S]*?)<\/\1\s*>/gi;

function splitAttachBlocks(text) {
  const s = String(text || "");
  const out = [];
  let last = 0;
  let m;
  ATTACH_BLOCK_RE.lastIndex = 0;
  while ((m = ATTACH_BLOCK_RE.exec(s))) {
    if (m.index > last) out.push({ type: "text", text: s.slice(last, m.index) });
    const attr = m[2] || "";
    const path = (/path\s*=\s*"([^"]*)"/i.exec(attr) || [])[1] || "";
    out.push({
      type: "attach",
      dir: m[1].toLowerCase() === "dir",
      path,
      span: (/lines?\s*=\s*"([^"]*)"/i.exec(attr) || [])[1] || "",
      truncated: /truncated\s*=\s*"true"/i.test(attr),
      body: m[3].replace(/^\n+|\n+$/g, ""),
    });
    last = m.index + m[0].length;
  }
  if (!out.length) return [{ type: "text", text: s }];
  if (last < s.length) out.push({ type: "text", text: s.slice(last) });
  return out;
}

function attachBlockEl(blk) {
  const box = document.createElement("div");
  box.className = "att-block";
  const head = document.createElement("div");
  head.className = "att-head";
  const name = blk.path ? baseName(blk.path) : "附件";
  const lines = blk.body ? blk.body.split("\n").length : 0;
  head.textContent = (blk.dir ? "📁 " : "📎 ") + name
    + (blk.span ? ":" + blk.span : "")
    + (blk.truncated ? " · 已截断" : "")
    + (!blk.dir && lines ? " · " + lines + " 行" : "");
  // 完整路径放 tooltip：一行里塞全路径会把气泡撑得很长，名字够认了
  head.title = (blk.path || "") + "（点击展开 / 收起）";
  box.appendChild(head);
  // 目录本来就只说「内容未展开」，没有正文可看，不需要可展开的外壳
  if (!blk.dir && blk.body) {
    const pre = document.createElement("pre");
    pre.className = "att-body";
    pre.hidden = true;
    pre.textContent = blk.body;
    box.appendChild(pre);
    head.addEventListener("click", () => {
      pre.hidden = !pre.hidden;
      box.classList.toggle("open", !pre.hidden);
    });
  } else {
    head.style.cursor = "default";
    head.title = blk.path || "";
  }
  return box;
}

/**
 * 往用户气泡里写内容：附件块折叠成一行，其余照旧走 Markdown。
 * linkify 是可选的「路径变可点」回调（任务台要用，主界面不需要）。
 */
function paintUserBubble(b, text, linkify) {
  const src = String(text || "");
  const parts = splitAttachBlocks(src);
  if (!parts.some((p) => p.type === "attach")) {
    b.innerHTML = mdToHtml(src);
    if (typeof linkify === "function") linkify(b);
    return b;
  }
  b.innerHTML = "";
  for (const p of parts) {
    if (p.type === "attach") { b.appendChild(attachBlockEl(p)); continue; }
    const t = p.text.trim();
    if (!t) continue;
    const tmp = document.createElement("div");
    tmp.innerHTML = mdToHtml(t);
    // mdToHtml 的产物<b>本身</b>就是完整的段落树，套一层 div 会多出一份外边距，
    // 所以把它拆开逐个搬进气泡，保持和「整段一次渲染」一样的排版
    if (typeof linkify === "function") linkify(tmp);
    while (tmp.firstChild) b.appendChild(tmp.firstChild);
  }
  if (!b.childNodes.length) b.innerHTML = mdToHtml(src);
  return b;
}


/** 造一个用户行外壳（**不落位**）。历史行由行引擎落位，实时行由 attachRow 落位。 */
function buildUserRow(content) {
  const row = rowShell("user");
  const b = document.createElement("div");
  b.className = "bubble";
  paintUserBubble(b, content);
  row._inner.appendChild(b);
  row._bubble = b;
  return row;
}

/** 造一个 bot 行外壳（不落位），段账本 holders 挂在 row._h 上。 */
function buildBotRow() {
  const row = rowShell("bot");
  row._h = { inner: row._inner, stat: null, text: "", tab: null, noScroll: true };
  return row;
}

/** 造一条人工作业回执（不落位）。 */
function buildHandoffRow(text) {
  const row = rowShell("bot");
  row._h = { inner: row._inner, stat: null, text: "", tab: null, noScroll: true };
  const d = document.createElement("div");
  d.className = "notice";
  d.textContent = text || "";
  row._inner.appendChild(d);
  return row;
}

/**
 * 把造好的行放进消息区 —— 只给**实时**路径用。
 * 历史行不经过这里：落位、增量复用、摘除、粘底全由 02-segs-paint 的行引擎管。
 */
function attachRow(row, tab, prepend) {
  const box = tab ? tab.box : curBox();
  if (!box || !row) return null;
  if (prepend && box.firstChild) {
    box.insertBefore(row, box.firstChild);
    // 同上：行恒 visible，插进来就是真实高度，不需要临时关掉按需渲染。
    return row;
  }
  // 作业卡钉在消息区末尾（见 renderHandoff 的挂载注释）：新行插到它前面
  const stick = lastHandoffCard(box);
  if (stick) box.insertBefore(row, stick); else box.appendChild(row);
  trimMessages(box);
  scrollToBottomTo(tab);
  return row;
}

function addUserTo(tab, text, attachmentNames, prepend) {
  let content = text || "";
  // 名字由 attachLabel 生成，已经自带图标（📎 / 📄 / 📁 / 🖼），这里不再加前缀
  if (attachmentNames && attachmentNames.length) {
    content = attachmentNames.join("、") + (content ? "\n\n" + content : "");
  }
  // 相邻重复守卫：末尾已经是「同一句话、后面还没有回复」的用户行时直接复用它。
  // 触发场景很具体：按发送就先画一条，后端 busy 时那条并没进会话（见 send 里
  // h.busyError 分支），用户再按一次，于是上下两条一模一样的用户气泡，历史里只有一条。
  const box = tab ? tab.box : curBox();
  const last = (!prepend && box) ? box.lastElementChild : null;
  const old = (last && last.classList.contains("user"))
    ? last.querySelector(".bubble") : null;
  if (old && squashSpace(old.textContent) === squashSpace(content)) {
    old._reused = true;    // 复用的是已有行，调用方别把它当本轮临时气泡摘掉
    return old;
  }
  const row = buildUserRow(content);
  if (!attachRow(row, tab, prepend)) return null;
  return row._bubble;
}

function addBot() {
  return addBotTo(null);
}

function addBotTo(tab, prepend) {
  const row = buildBotRow();
  if (!attachRow(row, tab, prepend)) return null;
  // noScroll：往回铺历史时别把视口滚到底（stat 行/工具行都会顺手滚一下）
  const holders = row._h;
  holders.tab = tab;
  holders.noScroll = !!prepend;
  // 面板级账本记下「这条就是正在写 / 刚写完的实时行」：本轮结束重铺历史时，
  // 引擎要靠它把这条摘掉，否则它会和新铺出来的那条历史行并排显示两遍。
  const t = tab || curTab();
  if (!prepend && t && t.box) {
    const tabSt = chatTabSt(t);
    tabSt.liveEl = row;
    tabSt.liveBody = holders.inner;
    tabSt.running = true;
  }
  // 熄屏中断时要把提示写到「当前」这一个气泡上；后台标签的气泡不该被它抢走。
  // 往回加载历史时更不能抢：那不是"正在生成的那一条"。
  if (!prepend && (!tab || (curTab() && curTab() === tab))) S.lastBot = holders;
  return holders;
}

/**
 * 收回「先建了行、里面什么都没画」的空壳。
 *
 * 只给「建行 → 交给某个 render 函数 → 它说没画」这种路径用（主界面补画选择题
 * 就是这种）：那个 render 的早退分支不报错、也不抛异常，只是什么都不挂。
 *
 * 为什么不看 offsetHeight / 文本：空行的 margin 由 CSS 给，节点在文档里就有高度，
 * 判"有没有子节点"是唯一确定的事实；也不看 host 之外的东西，免得把上一段
 * 正在写的正文行当成空壳收走（那种行的 inner 里有 think / 工具行）。
 *
 * @param {Object|Element} h addBotTo 的 holders，或直接一个 inner 元素
 * @returns {boolean} 真收掉了一行
 */
function dropEmptyRow(h) {
  const inner = (h && h.inner) ? h.inner : h;
  if (!inner || !inner.firstChild) return false;
  const row = (typeof inner.closest === "function") ? inner.closest(".row") : null;
  if (!row) return false;
  row.remove();
  // addBotTo 顺手把 S.lastBot 指到了这个空壳上（见 addBotTo 末尾）。行删了不撤指针，
  // 熄屏中断那条提示会写进一个已经离开文档的节点 —— 用户什么都看不到。
  // 同类写法见 liveMirror 撤临时气泡那里。
  if (S.lastBot === h) S.lastBot = null;
  // 面板级账本同理：addBotTo 把这一条记成「正在写的实时行」（tabSt.liveEl /
  // liveBody / running）。行被收走之后账本还指着它，下一轮重铺历史时引擎会去摘一个
  // 已经不在文档里的节点，而 st.running 还留着 true —— 界面就永久停在「生成中」。
  // 只清仍然指向这一行的那份，别把别的行（真的在写的那条）顺手清掉。
  const t = (h && h.tab) || null;
  if (t && t.box && typeof chatTabSt === "function") {
    const tabSt = chatTabSt(t);
    if (tabSt && tabSt.liveEl === row) {
      tabSt.liveEl = null;
      tabSt.liveBody = null;
      tabSt.running = false;
    }
  }
  return true;
}

/**
 * 人工作业回执：一行灰字，**不占用户气泡**。
 *
 * 它说的是「人把哪件活做完了」，是框架事件；用户从没打过这句话。
 * 往回铺历史（prepend）时也不许滚动 —— 否则往回翻一页就被弹到底部。
 */
function addHandoffTo(tab, text, prepend) {
  const row = buildHandoffRow(text);
  if (!attachRow(row, tab, prepend)) return;
  const h = row._h;
  h.tab = tab;
  h.noScroll = true;
  if (!prepend) scrollToBottom();
}


// 工具行要和文字穿插：如果正文已经开始输出（气泡里有内容了），
// 就把当前气泡和工具容器"封段"，下一个工具行和后续文字会另起一段，
// 顺序变成 工具→文字→工具→文字，而不是所有工具堆在开头或结尾。





/**
 * 停靠位里的块全部归位回各自的消息行（切标签时调）。
 *
 * 当前标签自己的那块留着（keepTab），否则每次重选标签都会闪一下 —— 它下一包
 * reasoning 还得原路搬回来。
 */
function dockClear(keepTab) {
  const dock = document.getElementById("thinkDock");
  if (!dock) return;
  for (const d of Array.from(dock.children)) {
    const h = d._thinkH;
    // 行已经不在文档里：这块再怎么归位也没人看，留着只会永远显示「思考中…」
    if (!h || !h.inner || !h.inner.isConnected) { d.remove(); continue; }
    if (keepTab && (!h.tab || h.tab === keepTab)) continue;
    h.inner.insertBefore(d, h.inner.firstChild);
  }
  dock.classList.toggle("hidden", !dock.children.length);
}

/**
 * 清消息区时一起清停靠位（见 clearMessages）。
 *
 * `tab` 为空表示"全清"：这时候连不属于任何标签的孤儿块一起收掉。
 */
function dockPurge(tab) {
  const dock = document.getElementById("thinkDock");
  if (!dock) return;
  for (const d of Array.from(dock.children)) {
    const h = d._thinkH;
    if (!tab || !h || !h.tab || h.tab === tab) d.remove();
  }
  dock.classList.toggle("hidden", !dock.children.length);
}

/**
 * 思考块标题的措辞（折叠态是默认）。
 *
 * n 是**已经格式化**的字数（`fmtNum`）。主界面的 `paintThinking` 和任务台的
 * `dtThinkHead` 共用这一份 —— 以前两边各写一串三目，改措辞要动两个文件，
 * 而且任务台那份第一次就漏了「live」时的括号差异。
 *
 * 注意只有文案在这里共用，块结构仍各自建（主界面有停靠位和跟随逻辑，
 * 任务台没有）。
 */
function thinkHeadText(n, live, open) {
  return live
    ? "思考中…（" + n + " 字，" + (open ? "点这里折叠）" : "点开看）")
    : "思考过程（" + n + " 字，" + (open ? "点这里折叠）" : "点这里展开）");
}




// ---------------------------------------------------------------------------
// 回复的段模型：和任务台共用 02-segs-paint.js 这一套渲染
// ---------------------------------------------------------------------------
// 以前主界面是命令式建 DOM（delta 累加 h.text 再整段重画、trace 直接 append
// 工具行、stage 直接 append 分隔），任务台是「维护 segs 快照 → 引擎增量铺」。
// 同一件事两份实现，同一个 bug 要修两遍（37-detached.js 里「主界面早有这一行、
// 任务台漏了这个分支」那类注释就是代价）。
//
// 现在主界面也维护一份 segs，追加 / 回填 / 替换的规则**照抄后端**的
// `_chat_live_append` / `_chat_live_tool` / `_chat_live_reset`
// （web_agent.py:2109 / :2199 / :2146）—— 两边吃同一份数据形状，才能走同一个
// 渲染器；历史行和实时行长得一样，也由同一条代码保证。
//
// `h.text` 的含义没变：**当前这一段**正文（收尾定稿、任务历史、错误合并读它）。



















// 历史里的工具轨迹是 agent_llm._make_trace 拼出来的一段纯文本，每行长这样：
//   1. run_command(cmd="dir") → 命中 12 项
//   2. edit_file(path="a.py") → 改了 32-38 行
// 注意真实格式带「→ 结果摘要」（见 _trace_line），结果可能为空。
// 它不是结构化事件，但按这个形状足够还原成工具行 —— 刷新前看到的穿插工具气泡，
// 刷新后如果只剩正文，等于信息凭空消失，所以在这里拆回工具行。
function parseTrace(text) {
  if (!text) return [];
  const out = [];
  // 先剥掉 <trace> 外壳。历史里存的是纯文本，但实时事件可能是完整 XML。
  let body = String(text).replace(/<\/?trace>/gi, "");
  // 顺手清掉可能混进来的裸露工具标记，否则会被下面当成"非轨迹行"漏掉，
  // 但它们本来就不该出现在轨迹里（轨迹是 _trace_line 拼的纯文本）。
  body = body.replace(/<\|+[\s\S]{0,20}?DSML[\s\S]*?<\/\|+[\s\S]{0,20}?invoke\s*>/gi, "");
  body = body.replace(/<invokes?[\s\S]*?<\/invokes?>/gi, "");
  for (const raw of body.split("\n")) {
    const line = raw.trim();
    if (!line) continue;
    // 跳过说明性文字（以 [ 或 （ 开头的两行）
    if (line.startsWith("[") || line.startsWith("（")) continue;
    // 1. name(args) → 结果   /   1. name → 结果   （箭头是 U+2192，也可能被截断）
    const m = line.match(/^(\d+)\.\s*([A-Za-z_]\w*)\s*(?:\((.*?)\))?\s*(?:\u2192\s*([\s\S]*))?$/);
    if (!m) continue;
    out.push({ name: m[2], args: m[3] || "", result: (m[4] || "").trim() });
  }
  return out;
}

//: 卡片里的「总结」段（框架固定格式：`**总结**` 单独一行，后面就是模型那段正文）。
const CARD_SUMMARY_RE = /(^|\n)\s*\*\*总结\*\*\s*\n/;

function cardHasSummary(text) {
  return CARD_SUMMARY_RE.test(String(text || ""));
}

/**
 * 去掉卡片里的「总结」段。
 *
 * 为什么要去：交卷时那张卡片的「总结」= 模型这一轮最后那段正文，而那段正文
 * 我们已经**当成过程留在上面**了。两条都画就是同一段话说两遍，所以卡片只留
 * 记录部分（工具调用 / 改动文件 / 核验），正文留在它自己的气泡里。
 * 没有「总结」段的卡片（已停止 / 已中断，末尾是「停止前」）原样返回。
 */
function stripCardSummary(text) {
  const s = String(text || "");
  const m = CARD_SUMMARY_RE.exec(s);
  return m ? s.slice(0, m.index).replace(/\s+$/, "") : s;
}

/**
 * 落盘时被 `clip_assistant_reply` 截断的正文（尾巴带「…（原回复共 N 字符」）。
 *
 * 这种正文只是卡片「总结」的前半截：此时不能把卡片的总结剥掉，否则后半截
 * 就永远看不到了 —— 宁可退回"只画卡片"。
 */
function isClippedReply(text) {
  return String(text || "").includes("（原回复共");
}

/** segs 的最后一段正文是不是就是 text（是的话不用再画一遍 content）。 */
function segsEndWith(segs, text) {
  const t = String(text || "").trim();
  if (!t) return false;
  const texts = (segs || []).filter((s) => s && s.kind === "text");
  const last = texts[texts.length - 1];
  return !!last && String(last.text || "").trim() === t;
}








/**
 * 一条 assistant 记录 → 段序列（形状和后端 `_chat_live` 的 segs 一样）。
 *
 * 以前这里是命令式一段段建 DOM（工具→容器、阶段→分隔、正文→气泡），和
 * handleEvent 的实时路径各写一份，于是同一个规则要改两处、同一个 bug 两处都犯。
 * 现在两边都先归约成 segs 再交给 02-segs-paint.js —— 历史行和实时行长得一样，
 * 由同一条代码保证。
 *
 * 有两种形状：
 *   · 新记录有 `segs`：这一轮**真实画过的段**（旁白 / 工具行按到达顺序交错），
 *     照它铺就能 1:1 还原当时的样子 —— 这是界面文件存在的理由；
 *   · 老记录只有 `trace` + 正文：退回以前的铺法（工具全堆开头 + 一段正文）。
 */
function messageSegs(m) {
  const out = [];
  if (Array.isArray(m.segs) && m.segs.length) {
    for (const s of m.segs) {
      if (!s) continue;
      if (s.kind === "tool") {
        out.push({ kind: "tool", id: s.id, name: s.name || "", args: s.args || "",
                   result: s.result || "", ok: s.ok !== false });
      } else if (s.kind === "stage" || s.kind === "stage_done") {
        out.push({ kind: s.kind, name: s.name || "", text: s.text || "",
                   auto: !!s.auto, final: !!s.final, flow: s.flow || "" });
      } else if (s.text) {
        out.push({ kind: "text", text: String(s.text) });
      }
    }
  } else {
    for (const t of parseTrace(m.trace)) {
      out.push({ kind: "tool", name: t.name || "", args: t.args || "",
                 result: t.result || "", ok: t.ok !== false });
    }
  }
  // 这一段是「结果」：**先画过程**（模型这一轮说的那段，就是总结），再画卡片，
  // 且卡片去掉重复的「总结」段 —— 否则同一段话出现两遍。
  // 已停止 / 已中断的卡片没有「总结」段（末尾是「停止前」），整张画出来即可。
  const card = m.card || "";
  const proc = card ? (m.content || "") : "";
  // 「过程」能不能单独画：有正文、没被截断、并且 segs 里还没画过正文
  const painted = out.some((s) => s.kind === "text" && String(s.text || "").trim());
  const keepProc = !!proc && !isClippedReply(proc) && !painted;
  if (card && cardHasSummary(card) && keepProc) {
    out.push({ kind: "text", text: proc });
    out.push({ kind: "text", text: stripCardSummary(card) });
  } else if (card && cardHasSummary(card)) {
    // 过程已经在 segs 里画过了：只补卡片（照样去掉总结段，别又画一遍）
    out.push({ kind: "text", text: stripCardSummary(card) });
  } else if (card) {
    out.push({ kind: "text", text: card });
  } else if (m.content && !painted) {
    // 没有 segs（老记录）或 segs 里一段正文都没有，才按 content 补一份
    out.push({ kind: "text", text: String(m.content) });
  }
  return out;
}



// 历史里的一条工具轨迹还原成工具行。抽出来是因为 renderMessages 和
// handleEvent 的 trace 分支以前各写了一份一模一样的建节点代码。

// ---------------------------------------------------------------------------
// 工具参数 / 结果的显示口径（压缩成一行、悬停看全文）
// ---------------------------------------------------------------------------

// 取末段文件名：远程路径动辄 `ssh://user@host:9400/data/dev/bsp/my_project/...`
// 几十个字符，铺在参数位上看不出是哪个文件。


// 把参数压成一行短串。
//
// 以前直接把 JSON.stringify 的全文塞进 `.ta` —— search_text 有 10 个必填参数，
// 一次调用就铺满两行多，把同一行右边的「→ 命中 N 处」「→ 读取第 N 行起 M 行」
// 整个挤到看不见（截图实证）。参数本身对用户没信息量，有用的是「查了什么、
// 读了哪个文件的哪一段」，所以按工具名各给一种紧凑写法。


// ---------------------------------------------------------------------------
// 选择题（ask_user）：模型把选项推过来，用户点一下，答案经 /api/ask/answer 送回
// ---------------------------------------------------------------------------
// 卡片挂在**这条回复**的容器里，不像待办那样常驻：它属于某一步工具调用，
// 选完就该留在对话流里当记录。
// 刷新后不还原 —— 那一轮的连接早断了，后端已按「用户没作答」收尾，
// 再画一张点不动的卡片只会误导（历史里那条 ask_user 轨迹行已经说明了问过什么）。
const askNodes = {};   // ask_id -> 卡片节点（同一条事件被重推时去重）

/**
 * 选择题卡片被**静默跳过**时留一条前端痕迹。
 *
 * 专门抽一个函数，是因为 `renderAsk` 的每个早退分支在界面上表现都是"什么都没
 * 发生"，而后端 `_ask_wait` 那头照样阻塞十分钟。用户报的"连续问话会卡住"就是
 * 这种形态：只看得见「生成中」，事后完全分不出是哪一条分支把卡片吞了。
 * 埋点带上 reason 才判得出来（查法见 md/连续问话卡住.md）。
 *
 * 只在真的要走早退时调，不进热路径：补画轮询里已经有 askNodes.isConnected
 * 那道预判挡在前面，不会每 15 秒刷一条。
 */
function askSkip(reason, ask, extra) {
  if (typeof rtLog !== "function") return;
  const a = ask || {};
  rtLog("ask.skip", reason, Object.assign({
    id: a.id || "",
    // 空串 / undefined 分开显示：前者是"后端说这一轮没有工作区"，后者是
    // "这个字段根本没来"，两种病根不一样，混成一条就判不下去了。
    ws: (a.ws === undefined) ? "(undefined)" : String(a.ws),
    sid: (a.sid === undefined) ? "(undefined)" : String(a.sid),
    opts: (a.options || []).length,
  }, extra || {}));
}

// 卡片所在的滚动容器：按「最近的那个 overflow 可滚、且内容真的超出」的祖先找。
// 不写死类名 —— 主界面滚的是会话面板、任务台滚的是 #dtLog，两套 DOM 都在这条
// 祖先链上，靠类名判会漏一边。
function askScrollBox(el) {
  for (let p = el && el.parentElement; p; p = p.parentElement) {
    const st = getComputedStyle(p);
    if (/(auto|scroll)/.test(st.overflowY) && p.scrollHeight > p.clientHeight) return p;
  }
  return null;
}

/**
 * 再问一遍前先看一眼：这一问是不是已经收尾过、折叠成一行记录挂在 `host` 里了？
 *
 * 不能只靠 `askNodes` 去重：`expireAsks` 收尾时会把**属于这一轮**的 `askNodes` 条目
 * 删掉（防止卡片还能点），而卡片节点本身作为记录留在文档里；后端在 1 秒窗口内还可
 * 能把同一个 ask 再推一次 —— 那时 `askNodes` 里已经没有它了，会重新冒出一张可点的
 * 活卡片，把刚折叠好的记录顶上去，"选完变一行文字"等于没做。
 */
function askFoldedIn(host, id) {
  if (!host || !id) return false;
  const s = String(id);
  const esc = (typeof CSS !== "undefined" && CSS.escape)
    ? CSS.escape(s)
    : s.replace(/["\\]/g, "\\$&");
  return !!host.querySelector('.ask-card.flat[data-ask-id="' + esc + '"]');
}

/**
 * `askFoldedIn` 的批量版：一次查询把 host 里**所有**已折叠的 id 收成 Set。
 *
 * 补画是循环，逐条 `askFoldedIn` 就是 N 次 `querySelector`，每次都把 log 的全部
 * 子节点遍历一遍（N 条 × M 节点）。补画前查一次就够 —— 这期间不会有新卡片落地。
 */
function foldedIdSet(host) {
  const set = new Set();
  if (!host || typeof host.querySelectorAll !== "function") return set;
  for (const el of host.querySelectorAll(".ask-card.flat[data-ask-id]")) {
    const id = el.dataset && el.dataset.askId;
    if (id) set.add(String(id));
  }
  return set;
}

/**
 * 收尾过的选择题留一份内存账本 —— 折叠结果不能只存在 DOM 里。
 *
 * `clearMessages`（主界面切标签 / 重铺历史）和 `dtPaintChat(true)`（任务台重铺）
 * 都是把消息区整块清空再照历史重建，而选择题卡片**不在历史里**（它属于某一步工具
 * 调用，历史里只有那条 ask_user 轨迹行）。于是卡片节点跟着 DOM 一起没了 ——
 * 用户看到的就是"选完之后切换一下就没了"，那条记录本该留着当凭证。
 *
 * 只记**已收尾**（答过 / 失效）的那一问。还在等作答的仍走 `/api/chat/live` 补画
 * （那边有 id/options，能画出可点的活卡片；账本里只有一行文字，画不出按钮）。
 *
 * 上限 `ASK_DONE_MAX`：一个长会话可能答几十次，节点早被 DOM 裁掉了，账本跟着无限
 * 涨没有意义。老会话切回来也看不到那么久以前的记录，超出就丢最早的。
 */
const askDone = {};          // "wk(ws)|sid|ask_id" -> { id, ws, sid, text, bad }
const askDoneOrder = [];     // 插入顺序，超上限时按它淘汰
const ASK_DONE_MAX = 200;

// 工作区归一，和 expireAsks 用的 dtWsKey 同口径（`D:\a\b` 与 `d:/a/b` 是同一目录）。
// dtWsKey 定义在 37-detached.js：这里都是**调用时**才解析，那时两个文件都已加载。
function askWsKey(p) {
  if (typeof dtWsKey === "function") return dtWsKey(p);
  return String(p || "").replace(/[\\/]+/g, "\\").replace(/\\+$/, "").toLowerCase();
}

function askDoneKey(ws, sid, id) {
  return askWsKey(ws) + "|" + String(sid || "") + "|" + String(id || "");
}

function askDonePut(ws, sid, id, text, bad) {
  if (!id) return;
  const k = askDoneKey(ws, sid, id);
  if (!askDone[k]) askDoneOrder.push(k);
  askDone[k] = { id: String(id), ws: String(ws || ""), sid: String(sid || ""),
                 text: String(text || ""), bad: !!bad };
  // 淘汰必须**按会话**算，不能全表 FIFO：否则在一个会话里连答几百次，
  // 会把别的会话（另一个标签 / 另一个工作区）的记录一并挤掉 —— 切回去照样"没了"。
  const wk = askWsKey(ws);
  const sd = String(sid || "");
  const sameSess = (it) => it && askWsKey(it.ws) === wk && String(it.sid) === sd;
  let mine = 0;
  for (const kk of askDoneOrder) if (sameSess(askDone[kk])) mine += 1;
  if (mine > ASK_DONE_MAX) {
    for (const kk of askDoneOrder) {
      if (!sameSess(askDone[kk])) continue;
      delete askDone[kk];
      askDoneOrder.splice(askDoneOrder.indexOf(kk), 1);
      break;
    }
  }
  // 兜底：会话本身可能很多（多个工作区 / 多个 sid），全表再压一道硬上限
  while (askDoneOrder.length > ASK_DONE_MAX * 4) {
    const old = askDoneOrder.shift();
    if (old) delete askDone[old];
  }
}

function askDoneGet(ws, sid, id) {
  if (!id) return null;
  return askDone[askDoneKey(ws, sid, id)] || null;
}

/** 这个会话里已经收尾的选择题，按当时折叠的先后顺序。 */
function askDoneList(ws, sid) {
  const out = [];
  for (const k of askDoneOrder) {
    const e = askDone[k];
    if (!e) continue;
    if (askWsKey(e.ws) !== askWsKey(ws)) continue;
    if (String(e.sid) !== String(sid)) continue;
    out.push(e);
  }
  return out;
}

// 一次重铺最多补回多少条折叠记录。
//
// 账本上限是 200（ASK_DONE_MAX），全补进 DOM 有两个问题：① 挤掉 MSG_MAX_ROWS
// 里的真实消息，用户往回翻只剩一堆"✓ 已选择"；② 每条都要建 DOM，重铺成本翻几倍。
// 这个数管的是"重铺后能看到几条已答记录"，不是账本容量。
//
// 取 3 而不是 30：补画的行是**追加到末尾**的（askReplayTab / askReplayBoard 都
// appendChild 到 box/log 尾部），不按时间回原位。主界面还靠 trimMessages 裁行，
// 不明显；任务台没有裁剪 —— 一轮里问过九次，重铺后就是九条"✓ 已选择"摞在
// 「流程已完成」下面把正文顶出去。3 条够看出"刚才答过什么"，更早的记录在后端
// 历史里仍在（那条 ask_user 轨迹行），不是丢数据。
const ASK_REPLAY_MAX = 2;

/**
 * 补画用：这个会话最近 `ASK_REPLAY_MAX` 条已收尾的选择题。
 *
 * 单独包一个函数，是因为任务台（37-detached.js）也要这个上限。那边直接引
 * `ASK_REPLAY_MAX` 这个 const 的话，万一加载顺序变了就撞 TDZ（`typeof` 也拦不住）；
 * 这里用**函数**传出去，函数声明会提升，跨文件调用永远是安全的。
 */
function askDoneTail(ws, sid) {
  const list = askDoneList(ws, sid);
  return list.length > ASK_REPLAY_MAX ? list.slice(-ASK_REPLAY_MAX) : list;
}

/**
 * 按账本造一张**折叠态**卡片（一行文字记录）。
 *
 * 结尾借 `collapseAsk` 收成一行，而不是在这儿另写一份折叠后的 DOM —— 两套画法
 * 迟早会漂移（`.ask-from` 隐藏、`.bad` 配色、`data-ask-id` 口径都在那边）。
 */
function askFlatCard(e) {
  if (!e || !e.id) return null;
  const card = document.createElement("div");
  card.className = "ask-card";
  card._askId = e.id;
  card.dataset.askId = String(e.id);
  card.dataset.askWs = String(e.ws || "");
  card.dataset.askSid = String(e.sid || "");
  const from = document.createElement("div");
  from.className = "ask-from";
  from.textContent = askFrom(e);
  if (e.ws) from.title = String(e.ws);
  card.appendChild(from);
  const q = document.createElement("div");
  q.className = "ask-q";
  card.appendChild(q);
  // 此时卡片还没挂进文档：askScrollBox 返回 null，collapseAsk 不会碰滚动位置；
  // noPaint 让「跳到最新」按钮的同步也一起跳过（补画是循环，理由见 collapseAsk）
  collapseAsk(card, e.text || "", e.bad, true);
  return card;
}

/**
 * 主界面重铺之后补回折叠记录（`renderMessages` 末尾调）。
 *
 * 用 `addRow` 而不是 `addBotTo`：后者会把 `S.lastBot` 指到这个只有一行文字的空壳上，
 * 后续流式 delta / 熄屏提示就会往一条"历史记录"里写。
 */
function askReplayTab(tab) {
  const t = tab || curTab();
  if (!t || !t.box) return;
  const ws = String(t.ws || "");
  const sid = String(t.sid || "");
  if (!ws || !sid) return;
  const list = askDoneTail(ws, sid);
  if (!list.length) return;
  // 去重、建行、裁行、滚动**全部攒成一批**做，这是整页卡顿的根因所在：
  //   · 去重：一次 querySelectorAll 替掉逐条 querySelector（N 次全量遍历 → 1 次）
  //   · 建行：用 rowShell，**不走 addRow** —— 那边每行都 trimMessages +
  //     scrollToBottomTo，两个都强制读写布局；补 N 条 = N 次全量 reflow
  //   · 裁行：循环结束后 trimMessages 一次就够
  //   · 滚动：renderMessages 末尾本来就有一次 scrollToBottomTo，这里一次都不做
  // 以前每条都走 addRow，长会话答过几十次，切一次标签整页要冻几百毫秒。
  const have = foldedIdSet(t.box);
  const rows = [];
  for (const e of list) {
    if (have.has(String(e.id))) continue;
    const card = askFlatCard(e);
    if (!card) continue;
    const row = rowShell("bot");
    row._inner.appendChild(card);
    // 标上来源：`paintHistoryInto` 末尾有一道「行数比消息条数多就重铺一次」的防御，
    // 补画的行会让那个计数对不上、白重铺一遍。让它按 `.ask-hist` 排除这批行。
    row.classList.add("ask-hist");
    rows.push(row);
  }
  if (!rows.length) return;
  for (const row of rows) t.box.appendChild(row);
  trimMessages(t.box);
}

/**
 * 把选择题卡片折叠成一行记录。
 *
 * 为什么要折叠：卡片是追加在消息流**末尾**的（`renderAsk` 里 appendChild + 滚到底），
 * 只要它还保持「问题 + 一排按钮 + 提示」这个三行高度，视野就会被一直钉在最后这块上
 * —— 表现为"答题框永远显示在最底部、不跟着会话滚"。选完之后它已经不是"待答的东西"，
 * 只是一条记录，就该和普通消息一样被滚过去。
 *
 * 贴底判断必须在收缩**之前**取：折叠会把 scrollHeight 变小，之后再判永远算"没贴底"。
 * 只有原本就贴底才把视口带到底；用户正往上翻历史时一个字都不动，免得被拽走。
 */
function collapseAsk(card, text, bad, noPaint) {
  if (!card) return;
  // 倒计时到此为止：答过 / 被收尾 / 被超时自己折叠，三条路都走这里。
  // 不清的话这个 1 秒 ticker 会一直跑到卡片离开文档才被 isConnected 挡住，
  // 白烧几十秒定时器，还会在 `hintLeft` 已经被 remove 之后继续找节点。
  if (card._tik) { clearInterval(card._tik); card._tik = null; }
  const box = askScrollBox(card);
  const stick = !box || (box.scrollHeight - box.scrollTop - box.clientHeight < 80);
  card.classList.add("done", "flat");
  card.classList.toggle("bad", !!bad);
  const q = card.querySelector(".ask-q");
  if (q) q.textContent = text;
  // 记进账本：DOM 会被重铺清掉（切会话 / 任务台重画），折叠结果要在那儿活下来
  const ds = card.dataset || {};
  if (ds.askId) askDonePut(ds.askWs, ds.askSid, ds.askId, text, bad);
  // 按钮组和提示行都不要了：折叠态只剩一行。重复调用安全（第二次找不到就跳过）。
  const opts = card.querySelector(".ask-opts");
  if (opts) opts.remove();
  const hint = card.querySelector(".ask-hint");
  if (hint) hint.remove();
  if (box && stick) setBoxTop(box, box.scrollHeight, "askFold");
  // 任务台自己有一套「跳到最新」按钮，收缩后高度变了要同步状态（主界面无此节点，函数内部会直接返回）。
  // `noPaint` 给补画那条路用：卡片此刻还没挂进文档，高度变化对按钮毫无影响，而补画是循环 ——
  // 每条都 toggle 一次 classList 就是 N 次强制布局。补完由调用方统一调一次。
  if (!noPaint && typeof dtPaintDown === "function") dtPaintDown();
}

/**
 * 卡片开头的来源行：这一问是**哪个工作区**问的。
 *
 * 为什么要有它：串台（在 A 会话答题、B 会话也弹出来）那条链**没有修掉** ——
 * 过滤键是 `rec["ws"] = ctx["workspace"]`，请求方走 `_req_ws`→`_resolver` 回落，
 * 同一物理工作区、多个标签时两边算出来的值相同，前端那道比较恒真。既然挡不住，
 * 就把来源**标出来**：用户扫一眼就知道这张卡属于哪个空间，不会再以为点错了窗口。
 *
 * ws 缺失时**不能写「当前」**，写「未知」。
 *
 * 实测踩过：后端 emit 那一处补 ws 的改动落盘了但进程没重启，运行中的 ask
 * 对象里根本没有 ws，卡片上照样印着「❗ 当前空间询问：」—— 在别的会话看到
 * 这张卡的人会读成"那就是我这个空间在问"，正好是最误导的一种说法。
 * 「未知」是实话：不知道来源就别假装知道。
 */
function askFrom(ask) {
  const ws = String((ask && ask.ws) || "");
  if (!ws) return "❗ 未知空间询问：";
  const name = (typeof wsLabel === "function") ? wsLabel(ws) : baseName(ws);
  return "❗ 当前「" + name + "」空间询问：";
}

// ---------------------------------------------------------------------------
// 人工作业卡片（handoff）：AI 派一件必须**人**做的事，自己不阻塞继续跑
// ---------------------------------------------------------------------------
// 和 ask-card 的关键区别：**它不属于某一轮**。
//   · ask 卡是「那一轮在等你答」，轮次一结束卡片就作废；
//   · 这张卡是「你去做，做完了点一下」，那一轮早就跑完了也照样有效，
//     点完后端会自动让 AI 接着跑（见 web_agent._kick_handoff_resume）。
// 所以它不画倒计时、不随轮次置灰，只看 status（pending / done / cancelled）。
const handoffNodes = {};     // id -> 卡片节点（同一事件被重推时去重）
const handoffDone = {};      // id -> true（本页面内已收尾，重铺后不再画回来）
const handoffDueSeen = {};   // "id|at" -> 1（到点提醒只弹一次）
const handoffBanners = {};   // "id|at" -> 顶部横幅节点（必须人工点掉）

/** 提示音：两声短滴。
 *
 * 为什么不引音频文件：这一条提醒的价值就在「人此刻没看屏幕」，声音是唯一
 * 能穿透的东西；而为了一个提示音加个 .mp3 资源，打包和离线缓存都得跟着改。
 * AudioContext 在**用户还没交互**的页面上会被浏览器挂起，出不来声 —— 那也
 * 只是没声音，横幅和 toast 照样在，所以整段吞掉异常。
 */
function handoffBeep() {
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    if (!handoffBeep._ctx) handoffBeep._ctx = new AC();
    const ctx = handoffBeep._ctx;
    if (ctx.state === "suspended") ctx.resume();
    const ding = (freq, at, dur) => {
      const o = ctx.createOscillator();
      const g = ctx.createGain();
      o.type = "sine";
      o.frequency.value = freq;
      g.gain.value = 0.08;
      o.connect(g); g.connect(ctx.destination);
      o.start(at); o.stop(at + dur);
    };
    const t = ctx.currentTime;
    ding(880, t, 0.18);
    ding(1180, t + 0.26, 0.22);
  } catch (e) { /* 没声音也得能提醒 */ }
}

/** 到点提醒的常驻横幅：与 toast 的差别是**不点不消**。
 *
 * toast 一闪就没了（3 秒），人正在打电话的话根本看不到；而「该挂断了」这种
 * 提醒错过就是事故。所以这里停一个直到用户点「知道了」才移除的条。
 */
function showHandoffBanner(d, key) {
  if (handoffBanners[key]) return;
  const bar = document.createElement("div");
  bar.dataset.handoffDue = key;
  bar.style.cssText = "position:fixed;left:50%;transform:translateX(-50%);top:14px;" +
    "z-index:210;max-width:min(640px,92vw);padding:10px 14px;border-radius:10px;" +
    "display:flex;gap:12px;align-items:center;color:#fff;font-size:13px;" +
    "background:#b25b00;box-shadow:0 6px 22px rgba(0,0,0,.35);";
  const txt = document.createElement("div");
  txt.style.cssText = "flex:1;line-height:1.5;";
  txt.textContent = "⏰ " + (d.label || "人工作业到点") + "：" + (d.title || "");
  const ok = document.createElement("button");
  ok.type = "button";
  ok.textContent = "知道了";
  ok.style.cssText = "padding:4px 10px;border-radius:7px;border:0;cursor:pointer;" +
    "background:rgba(255,255,255,.9);color:#6b3600;font-size:12px;white-space:nowrap;";
  ok.addEventListener("click", () => {
    delete handoffBanners[key];
    if (bar.isConnected) bar.remove();
  });
  bar.appendChild(txt);
  bar.appendChild(ok);
  handoffBanners[key] = bar;
  document.body.appendChild(bar);
}

/** 到点提醒（人工作业里的「该接听了 / 该挂了」）。
 *
 * 后端 tick 到点后把条目挂在 `/api/chat/active` 和 `/api/chat/live` 的
 * `handoff_due` 上，这里负责让它**看得见也听得见** —— 不经过模型，不烧 token。
 *
 * 三层一起上，缺一层就会漏提醒：toast（扫一眼就看到）、横幅（不点不消）、
 * 声音（人根本没在看屏幕时唯一有效的）。同一条只响一次，靠 handoffDueSeen。
 */
function noticeHandoffDue(list) {
  for (const d of (list || [])) {
    if (!d || !d.id) continue;
    const key = String(d.id) + "|" + String(d.at || "");
    if (handoffDueSeen[key]) continue;
    handoffDueSeen[key] = 1;
    const text = "⏰ " + (d.label || d.title || "人工作业到点提醒");
    if (typeof toast === "function") toast(text);
    else addNotice(null, text);
    handoffBeep();
    showHandoffBanner(d, key);
  }
}

function handoffTime(ts) {
  const n = Number(ts) || 0;
  if (!n) return "";
  const d = new Date(n * 1000);
  const p = (x) => (x < 10 ? "0" : "") + x;
  return (d.getMonth() + 1) + "-" + p(d.getDate()) + " "
    + p(d.getHours()) + ":" + p(d.getMinutes());
}

/**
 * 「✎ 自定义…」输入框：把原有选项整排藏掉，换成一个输入框 + 发送 / 取消。
 *
 * ask 卡和 handoff 卡共用这一份。两处各抄一遍必然走偏（一处补了 Enter 提交、
 * 另一处忘了），而它们的差别只有「提交之后干什么」，那件事交给 onCommit。
 *
 * opts：`.ask-opts` 容器（`.ask-opts.custom` 的隐藏规则见 style.css）。
 *   o.multi          多选：按钮写「加入」而不是「发送」
 *   o.placeholder    输入框占位文案
 *   o.onCommit(text) 提交。返回 false = 内容不合法，输入框留着让人改；
 *                    其它返回值都当成功，输入框自动收起。
 *   o.onEmpty()      写了空白就按发送时说什么（不给就什么都不说）
 *   o.disabled()     这一问 / 这张卡已经收尾，不再接受提交
 */
function openCustomBox(opts, o) {
  o = o || {};
  // 已经开着就不再叠一层（连点两下的场景）
  if (!opts || opts.querySelector(".ask-custom")) return false;
  // 原有按钮整排先藏起来 —— **不删节点**：取消时要原样回来，多选已勾的
  // 状态也还在里面
  opts.classList.add("custom");

  const wrap = document.createElement("div");
  wrap.className = "ask-custom";

  const inp = document.createElement("input");
  inp.type = "text";
  inp.className = "ask-custom-in";
  inp.placeholder = o.placeholder || (o.multi ? "写一项加进去" : "写答案，回车发送");
  // 后端 `_norm_item` 就把备注截到 400 字，输入框先按同口径拦一下：
  // 否则人写了 600 字，提交后进模型的只剩前 400 字，且没有任何提示。
  inp.maxLength = 400;

  const go = document.createElement("button");
  go.type = "button";
  go.className = "ask-opt ask-custom-go";
  go.textContent = o.multi ? "加入" : "发送";

  const no = document.createElement("button");
  no.type = "button";
  no.className = "ask-opt ask-custom-no";
  no.textContent = "取消";

  const close = () => {
    wrap.remove();
    opts.classList.remove("custom");
  };

  const commit = () => {
    if (o.disabled && o.disabled()) return;
    const text = String(inp.value || "").trim();
    if (!text) {
      // 没有 hint 行可写的卡片（handoff）就改占位文案顶一句，不新增长高
      if (o.onEmpty) o.onEmpty();
      else inp.placeholder = "请先写点内容再发送";
      inp.focus();
      return;
    }
    if (o.onCommit && o.onCommit(text) === false) { inp.focus(); return; }
    close();
  };

  go.addEventListener("click", commit);
  inp.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); commit(); }
    else if (e.key === "Escape") { e.preventDefault(); close(); }
  });
  no.addEventListener("click", close);

  wrap.appendChild(inp);
  wrap.appendChild(go);
  wrap.appendChild(no);
  opts.appendChild(wrap);
  inp.focus();
  return true;
}

function collapseHandoff(card, text, bad) {
  if (!card) return;
  if (card._tik) { clearInterval(card._tik); card._tik = null; }
  card.innerHTML = "";
  card.style.opacity = "0.75";
  const line = document.createElement("div");
  line.className = "ask-hint";
  line.textContent = text;
  if (bad) line.style.color = "var(--bad, #d9534f)";
  card.appendChild(line);
}

/**
 * 交回执。`note` 是用户自己写的那一句（「✎ 自定义…」进来的），不写就是空串。
 *
 * 后端 `_handle_handoff_done` 一直在读 `body["note"]`，存进 result 之后由
 * `_handoff_resume_text` 拼成「用户备注：xxx」进续跑那一轮的 user 消息 ——
 * 以前前端把 note 写死成空串，这条路等于断在最后一步，卡片上只剩「我完成了」
 * 和「取消」两个按钮，人想说「做完了，但异常和预期不一样」只能等 AI 自己问。
 */
async function handoffAnswer(card, it, status, note) {
  if (!card || card._done) return;
  card._done = true;
  const h = card._h || null;
  const tab = (h && h.tab) || {};
  const title = it.title || "";
  const noteText = String(note || "").trim();
  // 「还没来得及输入」的现场：人已经点开「✎ 自定义…」并在框里写了字，却没提交
  // （点了别的按钮 / 卡被折叠 / 页面重铺）。这种字丢了以前一点痕迹都没有。
  const pendingInp = (card && card.querySelector) ? card.querySelector(".ask-custom-in") : null;
  const pendingTxt = pendingInp ? String(pendingInp.value || "").trim() : "";
  if (pendingTxt && !noteText) {
    rtLog("handoff.lost", "草稿未提交", {
      id: String(it.id).slice(0, 6), len: pendingTxt.length, status: String(status || ""),
    });
  }
  // 折叠后是一行小字，备注截 60 字防撑爆；完整内容已经在 note 里送走了
  const okText = (status === "done" ? "✓ 已完成：" + title : "✗ 已取消：" + title)
    + (noteText ? "（备注：" + noteText.slice(0, 60) + "）" : "");
  collapseHandoff(card, okText + "（提交中…）");
  handoffDone[it.id] = true;
  // 同一件活可能同时在两个窗口里各画着一张卡，这一张折了，那一张还不知道
  broadcastHandoffDone(it.id, status, title);
  try {
    const r = await api("/api/handoff/done", {
      ws: it.ws || tab.ws || "",
      sid: it.sid || tab.sid || "",
      id: it.id, status: status, note: noteText,
    });
    if (!r || !r.ok) { collapseHandoff(card, okText + "（没生效）", true); return; }
    // resumed=true 表示后端已经替你起了一轮续跑（那一轮早就结束了的情况）
    collapseHandoff(card, okText + (r.resumed ? "（AI 正在接着做…）" : ""));
    // 那一轮跑在**后台线程**里，不走这条已经结束的请求，前端收不到任何事件。
    // 光把卡片折成一行小字不够：登记给轮询，等后端放开就重铺历史把正文拉回来。
    // 为什么不能只靠 ACTIVE_MIRROR，见 HANDOFF_WAIT 的注释。
    if (r.resumed) {
      const key = tab.key || activeKeyOf({
        sid: it.sid || tab.sid || "", ws: it.ws || tab.ws || "",
      });
      if (key && S.tabs[key]) HANDOFF_WAIT.set(key, { t0: Date.now(), seen: false });
      if (typeof syncActiveSessions === "function") syncActiveSessions();
    }
  } catch (e) {
    collapseHandoff(card, okText + "（提交失败：" + ((e && e.message) || e) + "）", true);
  }
}

/**
 * 把「某张人工作业卡已经收尾」这件事广播给同源的其他窗口。
 *
 * 为什么需要：主界面和任务台会各画一张同一 id 的卡，用户只在其中一处点了
 * 「我完成了」，另一处的节点没有任何渠道得知 —— SSE 只推给发起那一轮，
 * 而主界面不靠轮询画卡。结果就是点完了，另一个窗口那张框还挂在待办的样子。
 *
 * 载体用 localStorage 而不是 BroadcastChannel：storage 事件只在**其他**窗口
 * 触发，正好省掉「同窗口要不要去重」这一层（本窗口那张已由 handoffAnswer
 * 自己折叠过）；老 Edge 也认。
 */
function broadcastHandoffDone(id, status, title) {
  if (!id) return;
  try {
    localStorage.setItem("handoff_done", JSON.stringify({
      id: String(id), status: status, title: title || "", t: Date.now(),
    }));
  } catch (e) { /* 隐私模式 / 配额满：跨窗失效，本窗口照常 */ }
}

/** 按 id 找到已画出的卡片并折叠 —— 跨窗广播和轮询兜底共用这一个出口。 */
function collapseHandoffById(id, status, title, src) {
  const card = handoffNodes[id];
  if (!card || !card.isConnected || card._done) return;
  // 折叠会把整张卡（连同正开着的自定义输入框）换成一行小字 —— 人还没敲完就
  // 没了的那句话，就是在这里丢的。记下草稿长度和触发来源（轮询 / 跨窗广播 /
  // 重推事件），才能和「重铺清屏」区分开：两种表现一样，修法完全不同。
  const inp = card.querySelector(".ask-custom-in");
  rtLog("handoff.fold", "收起", {
    id: String(id).slice(0, 6), status: String(status || ""), src: String(src || ""),
    draft: inp ? String(inp.value || "").length : 0,
  });
  card._done = true;
  handoffDone[id] = true;
  const t = String(title || "");
  collapseHandoff(card, (status === "cancelled" ? "✗ 已取消：" : "✓ 已完成：") + t);
}

window.addEventListener("storage", (e) => {
  if (e.key !== "handoff_done" || !e.newValue) return;
  try {
    const d = JSON.parse(e.newValue);
    collapseHandoffById(d.id, d.status, d.title, "storage");
  } catch (err) { /* 坏数据忽略，不值得让整页报错 */ }
});

/** 消息区末尾那张还在待办的作业卡（末尾没有就返回 null）。 */
function lastHandoffCard(box) {
  if (!box) return null;
  for (let n = box.lastElementChild; n; n = n.previousElementSibling) {
    if (!n.dataset || !n.dataset.handoffId) continue;
    return n._done ? null : n;
  }
  return null;
}

/** 把还在待办的作业卡挪回消息区末尾 —— 有别的内容加进 box 之后调一次。 */
function handoffRestick(h) {
  const box = (h && h.tab && h.tab.box) || null;
  if (!box) return;
  for (const id in handoffNodes) {
    const c = handoffNodes[id];
    if (!c || !c.isConnected || c._done || c.parentNode !== box) continue;
    if (box.lastElementChild !== c) box.appendChild(c);
  }
}

function renderHandoff(h, it) {
  // 入口即留痕：这是「事件有没有送到主窗口」的唯一分界点。排查顺序是
  // handoff.sse（到了）→ handoff.skip（被哪道判据挡的）→ handoff.cut / fold（画了又被谁撤的）。
  if (!h || !h.inner || !it || !it.id) {
    rtLog("handoff.skip", "no-host", {
      noHost: !h, noInner: !(h && h.inner), noId: !(it && it.id),
    });
    return;
  }
  // 【AI改】人工作业统一搬到会话栏上方的固定待办带（#pendDock / #dtPendDock，
  // 见 26-pending.js），不再往消息区插卡片。原因：插进 h.inner 的卡片只活在
  // 「这一轮的 DOM」里 —— 换会话看不见、刷新后靠 live 补画（补画一失败就永远
  // 不显示），任务台更是所有会话共用 dtLog 而互相串台。带子读 /api/pending
  // 一份服务端快照，这里只负责催它立刻重画，别等那 2 秒的轮询。
  if (typeof pdKick === "function") {
    rtLog("handoff.band", "交给待办带", { id: String(it.id).slice(0, 6), status: it.status });
    pdKick();
    return;
  }
  // 去重记录可能是上一份 DOM 的残留（重铺 / 切会话整块换过），节点不在文档里就当没画过
  const prev = handoffNodes[it.id];
  if (prev && !prev.isConnected) delete handoffNodes[it.id];
  const status = String(it.status || "pending");
  rtLog("handoff.sse", "收到", {
    id: String(it.id).slice(0, 6),
    ws: it.ws, sid: it.sid, status: status,
    tabWs: (h.tab && h.tab.ws) || "", tabSid: (h.tab && h.tab.sid) || "",
    dup: !!handoffNodes[it.id], connected: !!(prev && prev.isConnected),
  });
  // 节点已经在文档里：同一条被重推时不重画，但**状态变成收尾了就要折起来**。
  // 以前这里无条件 return，于是别的窗口点了「完成」之后，这张卡就永远停在
  // 待办的样子 —— 第二份事件带着 status=done 进来，却被那句 return 吃掉了。
  if (handoffNodes[it.id]) {
    if (status !== "pending") {
      collapseHandoffById(it.id, status, it.title, "sse-status");
    } else {
      rtLog("handoff.skip", "dup-connected", { id: String(it.id).slice(0, 6) });
    }
    return;
  }
  if (handoffDone[it.id]) {
    rtLog("handoff.skip", "done-flag", { id: String(it.id).slice(0, 6) });
    return;
  }
  if (status !== "pending") {
    handoffDone[it.id] = true;
    rtLog("handoff.skip", "status-not-pending", {
      id: String(it.id).slice(0, 6), status: status,
    });
    return;
  }

  const card = document.createElement("div");
  card.className = "ask-card";
  card.dataset.handoffId = String(it.id);
  card._h = h;
  handoffNodes[it.id] = card;

  const from = document.createElement("div");
  from.className = "ask-from";
  const wsName = String(it.ws || (h.tab && h.tab.ws) || "").split(/[\\/]/).filter(Boolean).pop() || "";
  from.textContent = "🤝 人工作业" + (wsName ? " · " + wsName : "");
  if (it.ws) from.title = String(it.ws);
  card.appendChild(from);

  const q = document.createElement("div");
  q.className = "ask-q";
  q.textContent = it.title || "人工操作";
  card.appendChild(q);

  if (it.detail) {
    const d = document.createElement("div");
    d.className = "ask-hint";
    d.textContent = it.detail;
    card.appendChild(d);
  }
  const ats = it.ats || [];
  if (ats.length) {
    const t = document.createElement("div");
    t.className = "ask-hint";
    t.textContent = ats.map((a) => (a.label || "提醒") + " " + handoffTime(a.at)).join("　");
    card.appendChild(t);
  }

  const opts = document.createElement("div");
  opts.className = "ask-opts";
  const b1 = document.createElement("button");
  b1.type = "button"; b1.className = "ask-opt"; b1.textContent = "✓ 我完成了";
  b1.addEventListener("click", () => handoffAnswer(card, it, "done"));
  const b2 = document.createElement("button");
  b2.type = "button"; b2.className = "ask-opt"; b2.textContent = "✗ 取消这件事";
  b2.addEventListener("click", () => handoffAnswer(card, it, "cancelled"));
  // 第三个出口：活做了，但结果不止「完成 / 没完成」两个字。
  // 没有它的时候只能点「我完成了」交一张空回执，AI 下一轮得再问一遍「结果怎么样」，
  // 等于把一次人工作业拆成两轮。自定义文本按「已完成 + 备注」提交，语义和
  // `_handoff_resume_text` 的「用户备注」对齐；「取消」不给备注入口 —— 取消了
  // 这件事本身就没有结果可报，最多补一句理由，那属于另发一条消息。
  const b3 = document.createElement("button");
  b3.type = "button"; b3.className = "ask-opt ask-custom-btn"; b3.textContent = "✎ 自定义…";
  b3.title = "我完成了，但结果不止一句话，自己写";
  b3.addEventListener("click", () => {
    if (card._done) return;
    openCustomBox(opts, {
      placeholder: "写结果 / 备注，回车提交（算作已完成）",
      disabled: () => !!card._done,
      onCommit: (text) => { handoffAnswer(card, it, "done", text); },
    });
  });
  opts.appendChild(b1);
  opts.appendChild(b2);
  opts.appendChild(b3);
  card.appendChild(opts);

  // 挂在**消息区末尾**（h.tab.box），不挂进 h.inner。
  // h.inner 是段渲染引擎自己的容器（chatSt 里 getLog / liveEl / makeLiveRow 全指向它），
  // 卡不是引擎建的节点，引擎重排那一段 DOM 时会把它一起摘掉 —— 而且不走
  // clearMessages，连 handoff.cut 都留不下。日志里就只剩一条 handoff.sse，
  // 没有 fold、没有 cut，界面表现是「卡弹了一下自己消失」，谁也说不清是谁撤的。
  // 代价：卡固定在最后一条消息下方，不再夹在「卡前 / 卡后」两段正文中间。
  // 任务台（37-detached 的 dtHandoffRow）传的 tab 只有 ws/sid 没有 box，
  // 仍然退化到它自己那一行，行为和以前一致。
  const home = (h.tab && h.tab.box) || null;
  if (home) home.appendChild(card); else h.inner.appendChild(card);
  scrollToBottom();
}

/**
 * 画一张选择题卡。
 *
 * 返回值是这个函数唯一的契约，调用方必须看：
 *   true  = 卡片节点真的建出来了、挂在 h 上了；
 *   false = 一个节点都没建（band 早退 / 参数不全 / 已折叠 / 没有选项）。
 * 为什么非要区分：主界面补画是**先 addBotTo 建一行、再交给 renderAsk**（每 15 秒
 * 一拍）。早退不给信号时那行空 .row.bot 没人回收，几百拍就是一片上千像素的留白，
 * 还会先吃掉 trimMessages 的 MSG_MAX_ROWS 名额 —— 用户看到的就是「会话中间一大片空」。
 */
function renderAsk(h, ask) {
  // 去重记录可能是"上一份 DOM"的残留：消息区被清空 / 重铺之后卡片节点已经不在
  // 文档里，askNodes[id] 却还留着，只按 id 判等会让这张卡片永远画不回来。
  // 节点不在文档里就当没画过（主界面 clearMessages、任务台 dtPaintChat(true)
  // 都会整块换掉 DOM，两边都得能重画）。
  // 【AI改】选择题也走固定待办带（#pendDock / #dtPendDock，见 26-pending.js）：
  // 卡片不再往 tab.box 里插。以前的挂载点有个致命组合 —— 换会话那条 DOM 就没了，
  // 刷新后只能等 live 补画，而模型那边照样阻塞着等满 600 秒（人根本不知道有题）。
  // 带子读 /api/pending，这里只催它立刻重画一次。
  if (typeof pdKick === "function") {
    askSkip("band", ask, { id: String((ask && ask.id) || "").slice(0, 6) });
    pdKick();
    // 这里**没建任何节点**，必须如实回 false：调用方（补画路径）先建了行，
    // 见不到信号就会把空行留在流里。
    return false;
  }
  const prev = (ask && ask.id) ? askNodes[ask.id] : null;
  if (prev && !prev.isConnected) delete askNodes[ask.id];
  // 三个早退分支都必须留痕：它们的效果一样（卡片不出现、后端照样等满
  // 600 秒），但病根完全不同 —— 不知道是哪一个就只能靠猜。
  if (!h || !ask || !ask.id || askNodes[ask.id]) {
    askSkip("early", ask, { noHost: !h, noId: !(ask && ask.id), dup: !!prev });
    return false;
  }
  // 已经收尾过（答过 / 失效）的那一问不再重画，理由见 askFoldedIn 的注释
  if (askFoldedIn(h.inner, ask.id)) { askSkip("folded", ask); return false; }
  const options = (ask.options || []).map((o) => String(o || "")).filter(Boolean);
  if (!options.length) { askSkip("no-options", ask); return false; }

  const card = document.createElement("div");
  card.className = "ask-card";
  card._askId = ask.id;
  // 上面那道「已折叠就不再画」按 data-ask-id 查，必须和 askFoldedIn 里的 String(id) 同口径
  card.dataset.askId = String(ask.id);
  // 归属：这一问属于哪个工作区 / 哪个会话。expireAsks 收尾时**只收自己这一轮的**，
  // 以前它无条件扫所有 root，于是会话 4 的题被会话 2 的收尾折叠成「✗ 未作答」——
  // 用户看到的就是"刚弹出来闪一下就不见了，还说我没选"。
  // 取不到就留空串：认不出归属的卡宁可不收（判据见 expireAsks）。
  card.dataset.askWs = String(ask.ws || (h.tab && h.tab.ws) || "");
  card.dataset.askSid = String(ask.sid !== undefined ? ask.sid : ((h.tab && h.tab.sid) || ""));
  card._multi = !!ask.multi;
  askNodes[ask.id] = card;

  // 来源行必须放在问题**上面**：卡片一出来先看到"哪个空间在问"，
  // 再看问题本身，顺序反了就得先读完问题才反应过来不是自己这边的。
  const from = document.createElement("div");
  from.className = "ask-from";
  from.textContent = askFrom(ask);
  // 显示名是别名 / 末级目录，未必等于真实目录：全路径挂 title，悬停可核对
  if (ask.ws) from.title = String(ask.ws);
  card.appendChild(from);

  const q = document.createElement("div");
  q.className = "ask-q";
  q.textContent = ask.question || "请选择";
  card.appendChild(q);

  const opts = document.createElement("div");
  opts.className = "ask-opts";
  card.appendChild(opts);

  // 提示行拆成两段：「怎么操作」+「还剩多少秒」。
  // 拆开是因为倒计时**每秒**都要改写自己那一段，混成一个 textContent 的话，
  // 「至少选一项」「请先写点内容再发」这类临时提示会在 1 秒内被倒计时抹掉。
  const hint = document.createElement("div");
  hint.className = "ask-hint";
  const hintMain = document.createElement("span");
  hintMain.className = "ask-hint-main";
  hintMain.textContent = card._multi ? "可多选，选好后点「确定」" : "点一下即提交，或点「自定义」自己写";
  hint.appendChild(hintMain);
  const hintLeft = document.createElement("span");
  hintLeft.className = "ask-hint-left";
  hint.appendChild(hintLeft);
  card.appendChild(hint);

  // 倒计时：让「还要等多久」自己走起来，到点自己收尾。
  //
  // 以前这里只印一句静态的「（N 秒内有效）」，然后什么都不发生。后端 `_ask_wait`
  // 超时返回之后，卡片仍然原地挂着那三行 —— 界面上看就是"整页卡住了"，
  // 用户只能点一下才发现「那一轮已结束，没有生效」。缺省超时给到 2 小时之后，
  // 最坏情况是盯着一张不动的卡片等两小时，所以这段倒计时更得留住。
  //
  // 起点用 ask.timeout：SSE 推过来的那份是**总时长**，`/api/chat/live` 的 asks
  // 给的是**剩余秒数**，两种都按"从现在起还有 N 秒"算 —— 差最多一两秒，够用，
  // 而且不用再给卡片另加一个 deadline 字段。
  //
  // 必须自检 isConnected：重铺 / 清空整块换掉 DOM 时卡片离开文档，定时器得自己停，
  // 否则每重铺一次就攒下一个 1 秒 ticker —— 那才是真的卡。
  const total = Math.max(0, Math.round(Number(ask.timeout) || 0));
  // ask_user 现在给 2 小时，直接印「7200 秒」读不出量级，按时 / 分 / 秒分档。
  const fmtLeft = (s) => {
    s = Math.max(0, Math.ceil(s));
    if (s >= 3600) {
      const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
      return h + " 小时" + (m ? " " + m + " 分" : "");
    }
    if (s >= 60) {
      const m = Math.floor(s / 60), ss = s % 60;
      return m + " 分" + (ss ? " " + ss + " 秒" : "");
    }
    return s + " 秒";
  };
  if (total > 0) {
    // 【AI改】deadline 必须能往后推：后端 `_ask_wait` 对 ask_user / todo 到期是
    // **续期**接着等，不是收尾。这里照老样子到点折叠，等于把一张还在等人的卡
    // 按死（折叠后按钮不可交互），用户回来只看到「已超时：这一轮已结束」。
    // 危险命令确认卡相反：后端到期就按拒绝处理，所以它照旧折叠收尾。
    let deadline = Date.now() + total * 1000;
    let renewed = 0;
    const tick = () => {
      if (!card.isConnected || card._done) { clearInterval(card._tik); card._tik = null; return; }
      const left = Math.ceil((deadline - Date.now()) / 1000);
      if (left > 0) {
        hintLeft.textContent = "（还剩 " + fmtLeft(left) + "）"
          + (renewed ? " · 已续 " + renewed + " 轮" : "");
        return;
      }
      if (ask.kind !== "confirm") {
        deadline = Date.now() + total * 1000;
        renewed += 1;
        hintLeft.textContent = "（还剩 " + fmtLeft(total) + "）· 已续 " + renewed + " 轮";
        return;
      }
      clearInterval(card._tik);
      card._tik = null;
      // 收尾形态和答过 / 未作答那条路一致（折叠成一行 + bad 配色），
      // 让「已超时」在消息流里只是一条记录，不再把视野钉在底部。
      // 危险命令确认卡（kind=confirm）说成「没有生效」太含糊 —— 它超时的
      // 实际后果是**这条命令没执行**，那是用户最需要一眼看到的信息。
      collapseAsk(card, "⌛ 已超时：没有确认，这条命令不会执行", true);
    };
    hintLeft.textContent = "（还剩 " + fmtLeft(total) + "）";
    card._tik = setInterval(tick, 1000);
  }

  // 卡片夹在两段之间：卡片之前已经输出的正文留在旧气泡里，
  // 用户选完之后模型的下一段话另起一个新气泡。
  sealSegment(h);

  const submit = async (value) => {
    if (card._done) return;
    card._done = true;
    // 【AI改】诊断：旧卡片这条路还在被走吗。新版页面 renderAsk 见到 pdKick 就早退，
    // 能走到这里说明有旧缓存页面在提交 —— 而这条 POST 不带 ws，事后分不出归属。
    try { console.log("[ask.submit]", ask.id, new Error().stack); } catch (e) { }
    const chosen = Array.isArray(value) ? value : [value];
    const label = chosen.join("、");
    // 点完立刻折叠成一行。原来是把按钮标 .on + 改一行 hint：按钮组还在，卡片仍占
    // 「问题 + 按钮 + 提示」三行，于是这张卡永远钉在消息流末尾 —— 就是"一直显示在最底部"。
    collapseAsk(card, "✓ 已选择：" + label);
    try {
      const r = await api("/api/ask/answer", { ask_id: ask.id, value: value });
      // 那一轮已经收尾了（超时 / 用户点过停止）：明确告诉用户这一下没生效
      if (!r || !r.ok) collapseAsk(card, "✓ 已选择：" + label + "（那一轮已结束，没有生效）", true);
    } catch (e) {
      collapseAsk(card, "✗ 提交失败：" + label + "（" + ((e && e.message) || e) + "）", true);
    }
  };

  for (const text of options) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "ask-opt";
    b.textContent = text;
    b.title = text;
    b._val = text;
    b.addEventListener("click", () => {
      if (card._done) return;
      if (!card._multi) { submit(text); return; }   // 单选：点一下直接提交
      b.classList.toggle("on");
    });
    opts.appendChild(b);
  }

  // 多选的「确定」：自定义加入的那一项要插在它**前面**，所以提到外层作用域
  let okBtn = null;
  if (card._multi) {
    okBtn = document.createElement("button");
    okBtn.type = "button";
    okBtn.className = "ask-ok";
    okBtn.textContent = "确定";
    okBtn.addEventListener("click", () => {
      if (card._done) return;
      const picked = Array.from(opts.querySelectorAll(".ask-opt.on")).map((x) => x._val);
      if (!picked.length) { hintMain.textContent = "至少选一项"; return; }
      submit(picked);
    });
    opts.appendChild(okBtn);
  }

  /**
   * 自定义答案：模型给的是它想到的那几条，用户想说的常常不在里面。
   *
   * 以前没有出口 —— 只能干等超时（缺省 `ASK_MAX_WAIT = 600` 秒）或者另发一条消息，那一轮就卡着
   * 不动（`_ask_wait` 阻塞）。所以入口必须做到卡片上，不能指望模型自己多给一个
   * 「其他」选项：`_ask_options` 的 2-6 上限和是非题拦截都还在，而且那是靠模型
   * 自觉，它会忘。
   *
   * 确认卡片（`kind === "confirm"`）**不给**这个入口：那是「允许一次 / 拒绝执行」
   * 的封闭选项，允许写任意文本等于把手写请求变成口头授权。
   */
  if (ask.kind !== "confirm") {
    const cbtn = document.createElement("button");
    cbtn.type = "button";
    cbtn.className = "ask-opt ask-custom-btn";
    cbtn.textContent = "✎ 自定义…";
    cbtn.title = "选项里没有我要的答案，自己写";
    cbtn.addEventListener("click", () => {
      if (card._done) return;
      openCustom();
    });
    opts.appendChild(cbtn);
  }

  function openCustom() {
    if (card._done) return;
    // 输入框本体在 openCustomBox 里（handoff 卡共用同一份），这里只交代
    // 「提交之后干什么」：单选就是答案，多选把文本加成一项已勾选项。
    openCustomBox(opts, {
      multi: card._multi,
      placeholder: card._multi ? "写一项加进去，再点「确定」" : "写答案，回车发送",
      disabled: () => !!card._done,
      onEmpty: () => { hintMain.textContent = "请先写点内容再发"; },
      onCommit: (text) => {
        if (!card._multi) { submit(text); return; }   // 单选：自定义文本就是答案
        // 多选：当成一个额外**已勾上**的选项加进选项区，用户还能继续勾别的再点确定。
        // 这样走的是既有的「确定 → querySelectorAll(".ask-opt.on")」那条路，
        // 提交格式和普通多选完全一样，后端不需要为自定义单开一条分支。
        const b = document.createElement("button");
        b.type = "button";
        b.className = "ask-opt on";
        b.textContent = text;
        b.title = text;
        b._val = text;
        b.addEventListener("click", () => { if (!card._done) b.classList.toggle("on"); });
        opts.insertBefore(b, okBtn || null);
      },
    });
  }

  // 贴不贴底要在 append **之前**取：先 append 已经把这个容器的 scrollHeight 撑大，
  // 之后再判永远算"没贴底"。
  //
  // 以前这里是无条件 `scrollToBottom()`：卡片每秒被重推一次（任务台轮询 / 重铺补画），
  // 每一次都把视口钉回最后一块 —— 表现出来就是"答题框一直显示在最底部、不跟着会话滚"，
  // 用户往上翻一屏，下一秒又被拽回去。
  //
  // 也不再用 `scrollToBottom()` 这个入口：它滚的是 `curTab()`，而任务台的卡片挂在
  // `#dtLog` 里，那条路会去滚主界面的消息区。直接滚卡片自己所在的容器。
  const box = (h && h.inner) ? askScrollBox(h.inner) : null;
  const stick = !box || (box.scrollHeight - box.scrollTop - box.clientHeight < 80);
  h.inner.appendChild(card);
  if (stick && box) setBoxTop(box, box.scrollHeight, "ask");
  return true;
}

// 这一轮结束（正常收尾 / 用户点停止 / 连接断开）：这一轮还没答的卡片置灰。
// 留着让它能点，点了也送不回已经结束的那一轮 —— 后端查不到 ask_id，
// 只会回 ok:false，用户却以为选上了。
//
// **只收自己这一轮的**。以前这里无条件把所有 root 里的 `.ask-card` 全折叠，
// 而任务台窗口的日志区（#dtLog）是这个窗口**唯一**的一条 —— 会话 4 的题正等着
// 作答时，用户切回会话 2 随便跑一轮，那一轮收尾就把会话 4 的卡折成「未作答」。
//
// `ws` / `sid` 显式传进来优先（任务台那边 curTab() 拿不到有效 tab，只能由调用方给）。
function expireAsks(tab, ws, sid) {
  const t = tab || curTab();
  // 显式传了就用显式的（任务台的 curTab() 拿不到有效 tab）；传了空串等于没传，
  // 退回这个标签自己的 —— 否则任务台一旦取不到 ws 就永远收不了卡。
  const argWs = (ws === undefined || ws === null) ? "" : String(ws);
  const argSid = (sid === undefined || sid === null) ? "" : String(sid);
  const tws = argWs || String((t && t.ws) || "");
  const tsid = argSid || String((t && t.sid) || "");
  // 工作区比对口径交给 dtWsKey（`D:\a\b` 与 `d:/a/b` 是同一个目录）。它定义在
  // 37-detached.js，正常加载时一定在；拿不到就退化成同口径的本地实现。
  const wk = (typeof dtWsKey === "function")
    ? dtWsKey
    : (p) => String(p || "").replace(/[\\/]+/g, "\\").replace(/\\+$/, "").toLowerCase();

  const roots = [];
  const ownBox = (t && t.box) || null;
  if (ownBox) roots.push(ownBox);
  // 任务台窗口（?detached=board）自己也能发起会话，那边的卡片挂在 #dtLog 里
  // （见 37-detached.js 的 dtAskRow），一并收回。
  const dt = typeof $ === "function" ? $("dtLog") : null;
  if (dt) roots.push(dt);

  for (const root of roots) {
    // 长在这个标签自己消息区里的卡，DOM 位置本身就是归属证据；
    // #dtLog 是共享的那一条，必须靠 data-ask-ws 认，认不出就别动。
    const isOwn = !!ownBox && root === ownBox;
    // 没作答就收尾的卡片同样折叠成一行：一张点不动的三行卡片留在末尾，和已答的
    // 那张一样会把视野钉在底部。用 :not(.flat) 而不是 :not(.done) —— 已折叠过的
    // 只剩一行文字，不必再动（重复调 collapseAsk 也不会出错，只是白跑一趟）。
    for (const card of root.querySelectorAll(".ask-card:not(.flat)")) {
      const cws = String(card.dataset.askWs || "");
      const known = cws && tws;
      if (!isOwn && !known) continue;              // 共享日志区判不出归属 → 不收
      if (known && wk(cws) !== wk(tws)) continue;  // 是别的会话的题 → 不收
      const csid = String(card.dataset.askSid || "");
      if (csid && tsid && csid !== tsid) continue;
      collapseAsk(card, "✗ 未作答，这一轮已结束（这张卡片失效了）", true);
    }
  }
  // askNodes 也只删**属于这一轮**的：整表清空会把别的会话还在等作答的去重记录
  // 一起抹掉，那张卡的 DOM 被重铺之后会冒出第二张，用户点到新那张时后端对不上
  // ask_id —— 表现同样是「选过了又被说没选」。
  for (const id of Object.keys(askNodes)) {
    const el = askNodes[id];
    const ds = (el && el.dataset) || {};
    const cws = String(ds.askWs || "");
    const known = cws && tws;
    if (!known || wk(cws) !== wk(tws)) continue;
    const csid = String(ds.askSid || "");
    if (csid && tsid && csid !== tsid) continue;
    delete askNodes[id];
  }
}

// ---------------------------------------------------------------------------
// 待办清单（常驻在消息区上方，不跟滚动）
// ---------------------------------------------------------------------------
// 每调一次 todo 就整块重绘，而不是新建一条 —— 否则一次任务会留下一串半成品。
// 位置固定在会话面板顶部（见 25-tabs.js 的 .todo-dock），所以：
//   · 任务跑几十轮也一直在视野里，不会像消息那样滚上去；
//   · 每个标签各有一份，后台会话更新不会写到前台头上；
//   · 清单存在后端（.ai/todo/<会话>.json），刷新后由 /api/session 带回来。
function renderTodo(tab, items) {
  const t = tab || curTab();
  if (!t || !t.todoEl) return;
  const dock = t.todoEl;

  const list = (items || []).filter((i) => i && String(i.text || "").trim());
  t.todoItems = list;
  if (!list.length) {
    dock.innerHTML = "";
    dock.classList.add("hidden");
    return;
  }

  dock.classList.remove("hidden");
  dock.classList.toggle("collapsed", t.todoOpen === false);
  dock.innerHTML = "";

  const done = list.filter((i) => i.status === "done").length;
  const head = document.createElement("div");
  head.className = "todo-dock-head";
  head.title = "点击折叠 / 展开";

  const caret = document.createElement("span");
  caret.className = "todo-caret";
  caret.textContent = t.todoOpen === false ? "▸" : "▾";
  const title = document.createElement("span");
  title.textContent = "待办 " + done + "/" + list.length +
    (done === list.length ? "（全部完成）" : "");
  const spacer = document.createElement("span");
  spacer.className = "spacer";
  const clr = document.createElement("button");
  clr.className = "todo-x";
  clr.textContent = "清空";
  clr.title = "清空清单（同时写回磁盘）";
  clr.addEventListener("click", (ev) => {
    ev.stopPropagation();          // 别让点「清空」顺手把面板折叠了
    clearTodo(t);
  });

  head.appendChild(caret);
  head.appendChild(title);
  head.appendChild(spacer);
  head.appendChild(clr);
  head.addEventListener("click", () => {
    t.todoOpen = t.todoOpen === false;   // 折叠状态只存内存：刷新后默认展开
    renderTodo(t, t.todoItems);
  });
  dock.appendChild(head);

  const bar = document.createElement("div");
  bar.className = "todo-bar";
  const fill = document.createElement("i");
  fill.style.width = Math.round(done / list.length * 100) + "%";
  bar.appendChild(fill);
  dock.appendChild(bar);

  const body = document.createElement("div");
  body.className = "todo-dock-list";
  for (const it of list) {
    const row = document.createElement("div");
    row.className = "todo-item " + (it.status || "pending");
    const ic = document.createElement("span");
    ic.className = "todo-ic";
    ic.textContent = it.status === "done" ? "✓" : it.status === "doing" ? "▸" : "○";
    const tx = document.createElement("span");
    tx.className = "todo-tx";
    // 模型给的任务描述，走纯文本 —— 不解析 markdown，避免一行清单变多行
    tx.textContent = it.text;
    row.appendChild(ic);
    row.appendChild(tx);
    body.appendChild(row);
  }
  dock.appendChild(body);
}

// 清空清单：必须走服务端，光清 DOM 刷新一下又回来了。
async function clearTodo(tab) {
  const t = tab || curTab();
  if (!t) return;
  try {
    await api("/api/session/todo",
              { sid: t.sid, ws: t.ws || S.workspace || "", items: [] });
  } catch (e) {
    toast("清空待办失败：" + e.message, true);
    return;
  }
  renderTodo(t, []);
}

function addStatRow(h, stats) {
  if (!stats) return;
  if (h.stat) h.stat.remove();

  const hit = stats.cache_hit || 0;
  const miss = stats.cache_miss || 0;
  const total = hit + miss;
  // 缓存命中率保留一位小数：四舍五入会把 99.6% 显示成 100%，看着像“一次没漏”，
  // 反而让人怀疑是不是算错了。99.6% 才说明前面几百 token 是新内容，符合预期。
  const rate = total ? Math.floor(hit / total * 1000) / 10 : 0;

  const brief = ["⏱ " + fmtMs(stats.elapsed_ms)];
  brief.push(fmtNum(stats.total_tokens) + " tokens");
  if (total) brief.push("缓存 " + rate + "%（" + fmtNum(hit) + "/" + fmtNum(total) + "）");
  if (stats.reasoning_tokens) brief.push("思考 " + fmtNum(stats.reasoning_tokens));
  if (stats.tool_calls) brief.push(stats.tool_calls + " 次工具");
  if (stats.rounds > 1) brief.push(stats.rounds + " 轮");

  const row = document.createElement("div");
  row.className = "stat-row";
  row.textContent = brief.join("  ·  ");
  row.title = [
    "输入 " + fmtNum(stats.prompt_tokens) + " tokens",
    "输出 " + fmtNum(stats.completion_tokens) + " tokens",
    "合计 " + fmtNum(stats.total_tokens) + " tokens",
    "缓存 命中 " + fmtNum(hit) + " / 未命中 " + fmtNum(miss) +
      (total ? "（命中率 " + rate + "%）" : ""),
    stats.reasoning_tokens ? "思考 " + fmtNum(stats.reasoning_tokens) + " tokens" : "",
    "轮次 " + (stats.rounds || 0) + " · 工具调用 " + (stats.tool_calls || 0) + " 次",
    "耗时 " + fmtMs(stats.elapsed_ms),
    stats.credit ? "消耗额度 " + stats.credit : "",
  ].filter(Boolean).join("\n");

  h.inner.appendChild(row);
  h.stat = row;
  if (!h.noScroll) scrollToBottom();
}

function addNotice(h, text) {
  const d = document.createElement("div");
  d.className = "notice";
  d.textContent = text;
  (h ? h.inner : msgBox).appendChild(d);
  scrollToBottom();
}

/**
 * 「校验中…」这类**临时**状态行：进核对之前插一行灰字，下一个真事件到了就撤。
 *
 * 为什么要它：交付前的核对是同步的（前端全量检查 node tools/check_frontend.js
 * 实测 2.7~3.1 秒，远程工作区还要 SSH 扫版本库），这段时间后端一个事件都发不出来。
 * 以前那里就是这么干等着 —— 用户看到的是「跑到第四步卡一下」，其实是在干活，
 * 只是没有任何东西能证明它在干活。
 *
 * 它**不写进 h.text**：那是这一轮真正说过的话，会进历史和卡片；这里只是状态。
 */
function setBusyHint(h, text) {
  const box = (h && h.inner) || msgBox;
  let d = h && h.busyEl;
  if (!d || !d.parentNode) {
    d = document.createElement("div");
    d.className = "notice busy-hint";
    if (h) h.busyEl = d;
    box.appendChild(d);
  }
  if (d.textContent !== text) d.textContent = text;
  scrollToBottom();
}

/** 撤掉那条临时状态行（回来就说明核对跑完了，一句话都不留） */
function clearBusyHint(h) {
  const d = h && h.busyEl;
  if (d && d.parentNode) d.parentNode.removeChild(d);
  if (h) h.busyEl = null;
}

// ---------------------------------------------------------------------------
// 阶段结论的展开态：跨重绘记住
// ---------------------------------------------------------------------------
// 这些 <details> 不归哪个容器所有，节点随时会被整片重造：
//   · 任务台：dtPaintChat 现在按前缀只追加（不再每来一段就整行重铺），但后端
//     300 段上限删头、点「还有 N 条工具记录」放开上限时仍会重建
//   · 主界面换会话 / 刷新走 paintAssistant，从头建
// open 只活在 DOM 上，节点一换就回到默认折叠 —— 表现出来就是
// 「刚展开看结论，鼠标还没挪开，它自己关上了」。
//
// 所以把「用户要展开」记在这本账里：建节点时恢复，toggle 时写回。
// key = kind + name + 结论长度：
//   · name 一步一阶段，天然唯一
//   · 带长度是为了把「同一阶段被打回、重来后写了另一份结论」分成两条记录，
//     否则新结论会白继承旧结论的展开态
//   · kind 缺省按 stage_done 算：主界面拿到的 SSE 事件 / 历史段不带 kind，
//     而任务台的 segs 段带（stage / stage_done），归一化之后两边同步
// 值存 true / false 两态（不是「展开就记、折叠就删」）：用户**主动关掉**也得
// 记下来，否则「最后一步默认铺开」的结论每次重铺都会重新弹开，关不掉。
// 拿不到 = 他从没点过，这时才按默认（最后一步展开，其余折叠）。
const STAGE_OPEN = new Map();   // key -> true / false（有 key = 用户点过）

function stageKey(data) {
  const d = data || {};
  const kind = String(d.kind || "stage_done");
  const name = String(d.name || "");
  const body = String(d.conclusion != null ? d.conclusion : (d.text || ""));
  return kind + "\u0000" + name + "\u0000" + body.length;
}

/** 这一阶段的结论，用户上次是展开着的吗？ */
function stageOpenGet(data) {
  return STAGE_OPEN.get(stageKey(data)) === true;
}

/** 用户点过这一块吗？点过就说明他的选择优先于默认展开规则。 */
function stageOpenSeen(data) {
  return STAGE_OPEN.has(stageKey(data));
}

/** 记下用户这一次的选择（展开 / 折叠）。 */
function stageOpenSet(data, open) {
  const k = stageKey(data);
  STAGE_OPEN.set(k, !!open);
}

/**
 * 多步流程：这一步的结论。
 *
 * 结论本来是给下一步的 prompt 用的（模型看得到），但人看不到就会疑惑
 * "刚才那步到底得出什么了、为什么跳到这一步"。
 *
 * **默认折叠，最后一步除外**：中间几步的 conclusion 常常就是模型正文的复述，
 * 默认铺开的话同一段话一轮里会出现三遍（工具行里的 finish_stage 参数、这里、
 * 卡片「总结」），看着像交付跑了三次。折成一行，要看再点。
 *
 * 但**最后一步（没有下一跳）在聊天模式下必须直接铺开**：那一步写的结论就是
 * 用户要的答案本体（deliver 的 conclusion），折起来等于把交付内容藏进「点开看」。
 * 其它模式不这样：它们最后一步有交付卡片，展开会和卡片里那段总结重复展示。
 *
 * 「用户点开/关掉之后」要一直保持：重铺不该把人的选择抹掉，见上面那本账。
 */
/**
 * 阶段行的口径：标题措辞、正文、默认展开与否。
 *
 * 主界面和任务台都只在这一份口径外面套各自的外壳（一个进
 * `.row`、一个进 `.dt-msg`），措辞和折叠规则只有这一份。以前两边各写一套，
 * 已经漂过一次：任务台那份漏了「（自动摘录）」，兜底截出来的结论在任务台看着
 * 像模型正经写的。
 *
 * 入参两种写法都认：主界面给 `{conclusion}`（SSE / 历史段的字段），任务台给
 * `{text}`（segs 段的字段）—— 和 `stageKey` 同一个口径，调用方不用换字段名。
 */
function stageInfo(data) {
  const d = data || {};
  const kind = String(d.kind || "stage_done");
  const body = String(d.conclusion != null ? d.conclusion : (d.text || ""));
  // kind=stage 是「这一步开始了」：只有一行标题、没有结论体。
  const done = kind !== "stage";
  // 「自动摘录」= 模型没调 finish_stage，后端按默认顺序推进、拿正文尾部当结论。
  // auto 同时要排除默认展开：自动摘录就是正文尾部，展开等于把正文再贴一遍。
  const isFinal = !d.auto && !!d.final && String(d.flow || "") === "chat";
  return {
    label: (done ? (d.auto ? "本步结论（自动摘录）" : "本步结论") : "本步开始")
      + (d.name ? " · " + d.name : "")
      + (done && body ? "（" + fmtNum(body.length) + (isFinal ? " 字）" : " 字，点开看）") : ""),
    body: body,
    done: done,
    isFinal: isFinal,
    // 有正文才建体；跑完了却没写结论时给一句占位（以前任务台直接不建，
    // 于是同一个空结论在主界面有提示、在任务台像"这行坏了"）。
    hasBody: !!body || done,
    emptyText: "（这一步没写结论）",
    rowClass: "stage-done",
    bodyClass: "stage-done-body",
  };
}

/**
 * 阶段行 details 的**节点构造**（不含外壳）：主界面 `buildStageDone` 和任务台的
 * `makeStageLine` 共用这一份。
 *
 * 只造节点、不挂载：任务台把它当一段塞进自己的序列里，挂载由调用方负责。
 *
 * 两边只差「挂到哪个外壳里」：主界面塞进 `.row > .inner`，任务台当成一段塞进
 * `.dt-msg`。结构、展开账本、正文渲染规则只有这一份 —— 以前主界面这块和任务台的
 * `dtStageLine` 各写一遍，缓存字段还是两套（`_mdSrc` 与 `_stageData`）。
 *
 * 正文统一走 `dtMd`（37-detached.js，运行期一定已加载）：它自带 sanitizeText、
 * 4 万字降级和 `_mdSrc/_mdHtml` 缓存，任务台实时更新那段靠 `_mdSrc` 判「这段
 * 文字没变就别重跑 markdown」。主界面以前直接 mdToHtml(sanitizeText())，改走
 * 同一条路顺带拿到这两个缓存 —— 结论几万字时少一次整篇解析。
 */
function stageDetails(data) {
  const info = stageInfo(data);
  const d = document.createElement("details");
  d.className = info.rowClass;
  // 实时重绘按它取最新正文（任务台 dtPaintChat 的更新循环）
  d._stageData = data;
  const s = document.createElement("summary");
  s.textContent = info.label;
  d.appendChild(s);
  // 「这一步开始了」只有标题、没有体：给它硬塞一句「（这一步没写结论）」是错的
  // ——那一步还没跑完。所以 hasBody 里 done 也要参与判定。
  if (info.hasBody) {
    const p = document.createElement("div");
    p.className = info.bodyClass;
    // 结论是模型写的 Markdown（标题 / 列表 / 表格 / 代码块都有）：以前走 textContent
    // 全靠 white-space:pre-wrap 撑排版，** 和 # 这些标记原样露在页面上。
    // 空结论保持原样，别渲染出一个空的 md 容器（那会多出一份外边距）。
    if (info.body) {
      const html = dtMd(info.body) || "";
      p.innerHTML = html;
      // dtMd 的缓存口径，种上免得刚建好就被当成"没算过"
      p._mdSrc = info.body;
      p._mdHtml = html;
    } else {
      p.textContent = info.emptyText;
    }
    d.appendChild(p);
  }
  // 先恢复（重铺后仍是用户上次的样子），再绑事件写回。
  // 只读不写是不行的：用户点了要记下来，否则下一次重铺又收起。
  // 用户点过就以他的选择为准；没点过才用默认（最后一步展开）。
  d.open = stageOpenSeen(data) ? stageOpenGet(data) : info.isFinal;
  d.addEventListener("toggle", () => stageOpenSet(data, d.open));
  return d;
}

function buildStageDone(data) {
  return stageDetails(data);
}

function addError(text) {
  addErrorTo(null, text);
}

function addErrorTo(tab, text) {
  const inner = addRow("bot", tab);
  if (!inner) return;
  const b = document.createElement("div");
  b.className = "bubble error";
  b.textContent = text;
  inner.appendChild(b);
  scrollToBottomTo(tab);
}

// ---------------------------------------------------------------------------
// 发送 / 停止
// ---------------------------------------------------------------------------
const input = document.getElementById("input");
const sendBtn = document.getElementById("sendBtn");

/**
 * 没有活动工作区时把输入区置灰。
 *
 * 光在 send() 里拦一下不够：输入框看着能打字、按回车才弹提示，体验很怪。
 * 置灰 + 改占位文字，用户一眼就知道"得先选工作区"。
 *
 * 注意不要 disable 掉整个 textarea —— 切工作区是会发生的，禁用状态如果
 * 忘了恢复，用户会以为输入框坏了。所以每次都是"按当前状态重新设置"。
 */
function syncComposerEnabled() {
  const ok = !!S.workspace;
  if (input) {
    input.disabled = !ok;
    input.placeholder = ok
      ? "说点什么…（Enter 发送，Shift+Enter 换行）"
      : "请先在左上角选一个工作区";
  }
  if (sendBtn) sendBtn.disabled = !ok;
}

// 输入框 / 发送按钮的绑定已整段删除：`#input`、`#sendBtn` 自 2026-12-10 起
// 就从 index.html 移除了（主界面消息全部由内嵌 #board 的 dtLog 铺，发送走
// 任务台的 .dt-composer）。留着这三处 addEventListener 会在 null 上抛
// TypeError，把本文件顶层的后续语句一起截断（下面 S.running / S.controller
// 的 defineProperty、:3448 的 startQueuePump）—— 症状不是白屏，而是
// 「标签栏停止按钮和熄屏中断悄悄失效」，极难查。要恢复输入区就先确认
// index.html 里真有这两个元素，再在 `if (input)` / `if (sendBtn)` 里绑。

// 运行态按标签页隔离：A 标签在生成时切到 B，B 应该是「空闲」状态，
// 而不是继承 A 的「停止」按钮。所以 running/controller 都挂在 tab 上。
Object.defineProperty(S, "running", {
  get() { const t = curTab(); return !!(t && t.running); },
  set(v) { const t = curTab(); if (t) t.running = !!v; },
});

Object.defineProperty(S, "controller", {
  get() { const t = curTab(); return t ? t.controller : null; },
  set(v) { const t = curTab(); if (t) t.controller = v; },
});

// 刷新按钮外观。不传 tab 就用当前标签 —— 后台标签完成时也要更新。
// 输入区和按钮是所有标签共用的（见 index.html 的 .composer），所以这里
// 只在「这个标签就是当前标签」时才动 UI；后台标签只更新 running 标记，
// 切回去时 switchTab 会重新刷一次，避免后台标签把前台按钮改成「停止」。
function setBtnRunning(running, tab, t0) {
  const t = tab || curTab();
  if (!t) return;
  // 计时按**边沿**维护，不是按当前值。以前是 `if (running) { if (!t.runT0) … }`，
  // 结束时从不清 runT0：第二轮 `!t.runT0` 恒假，时长接着上一轮的起点算、越跑越大
  // （任务面板的耗时和标签栏那颗时长都跟着错）。第三参 t0 给「镜像后端状态」用 ——
  // 那时的真正起点是后端的 startedAt，不能用 now 盖掉。
  const was = !!t.running;
  t.running = !!running;
  if (t.running && !was) t.runT0 = t0 || Date.now();
  else if (!t.running && was) t.runT1 = Date.now();
  // 本地真的开了一轮流（有 controller）时，就不再是"镜像后端状态"了
  if (running && t.controller) {
    const k = activeKeyOf(t);
    ACTIVE_MIRROR.delete(k);
    ACTIVE_SUPPRESS.delete(k);
  }
  if (typeof updateTaskBadge === "function") updateTaskBadge();
  updateTabBar();     // 后台标签加个「●」标记
  if (t !== curTab()) return;
  const sb = document.getElementById("sendBtn"), ip = document.getElementById("input");
  if (sb) {
    sb.classList.toggle("stop", !!running);
    sb.textContent = running ? "停止" : "发送";
  }
  if (ip) {
    ip.placeholder = running
      ? "正在生成…（点「停止」可中断）"
      : "输入消息，Enter 发送 / Shift+Enter 换行";
  }
}

// ---------------------------------------------------------------------------
// 刷新后的「还在生成」：把后端状态镜像回标签
// ---------------------------------------------------------------------------
// 前端把 running 记在标签对象上，刷新就丢；而后端的 _INFLIGHT 还占着。
// 不管的话界面显示"可以发送"，一发就被回"上一条还在回答"。
// 这里只做**展示**（流已经断了，接不回去 —— 但**后端那一轮还在跑**，
// 断连不等于停止；跑完落盘，下面第二个循环会把结果拉回来），靠轮询把状态对回来：
//   · 后端还占着 → 标成生成中（按钮显示「停止」，任务面板也能看到）
//   · 后端放开了 → 收掉标记，并把这一轮的最终回复拉回来
const ACTIVE_MIRROR = new Set();     // 由后端标成"生成中"的标签 key（本地没有流）
const ACTIVE_SUPPRESS = new Set();   // 刚点过停止的：短时间内别被后端状态又标回来
let ACTIVE_TIMER = 0;
let ACTIVE_FAILS = 0;

// 点完人工作业卡片之后的那一轮续跑：tabKey -> { t0, seen }。
//
// 为什么要单独登记：续跑是后端在**后台线程**里起的（`_start_handoff_resume`），
// 回复只写进会话文件、不写任何 HTTP 响应，前端连 SSE 都没有。而下面
// ACTIVE_MIRROR 那条收尾路要求**某一拍亲眼看到**它在跑（live 里有它）才收，
// 续跑若在两拍之间（最长 15 秒）起落完，标记根本进不去 —— 界面就停在那行
// 「（AI 正在接着做…）」小字上：用户点了完成、后端也确实跑了，正文永远不出现。
// 所以点的那一刻先登记，之后不管看没看见它跑，只要 active 报它不在了，
// 就主动重铺一次历史，把续跑那一轮的正文拉回来。
const HANDOFF_WAIT = new Map();

/**
 * 让内嵌的 `#bdChat` 重新铺这个会话。
 *
 * 会话区自 2026-12-10 起内嵌任务台（`#board`），真正显示消息的是 `dtLog`，
 * 主界面那套 `#sessPanels` 已经藏了。下面三处（人工作业续跑 / 跨窗口镜像收尾 /
 * 压缩后重铺）以前都调 `paintHistoryInto` 往隐藏面板里铺 —— DOM 上确实建了，
 * 但没有任何人看得见。现在统一走这里，和点左栏选会话是同一条路，不另开一套。
 *
 * 不是当前标签就只标 `lazy`：切过去时由 `switchTab` → `dtSelect` 拉。
 */
function reloadBoardChat(t) {
  if (!t) return;
  if (S.tabs[S.activeSid] !== t) { t.lazy = true; return; }
  const bd = $("board");
  if (!bd || !bd.classList.contains("in-panel")) return;  // 独立窗口模式自己管
  if (typeof dtSelect !== "function" || !t.sid) return;
  try {
    const p = dtSelect({ kind: "chat", ws: t.ws, id: t.sid });
    if (p && p.catch) p.catch(() => { /* 切不过去就保持原样 */ });
  } catch (e) { /* 同上 */ }
}

// 后端那一轮结束了：撤临时气泡、恢复按钮、把最终回复铺回来。
// 两条路共用（本地断流后由后端跑完 / 点完人工作业后由后端续跑）。
function settleMirrorTab(t) {
  if (!t) return;
  // 临时气泡先撤：下面重铺历史会整片换掉消息区，留着就成两份了
  liveMirrorClose(t);
  setBtnRunning(false, t);
  t.rendered = false;                  // 允许重铺（流式期间这里没渲染过）
  reloadBoardChat(t);                  // 当前标签让 #bdChat 重铺；后台标签标 lazy
}

//: 路径归一化（后端给的是 normcase 的 Windows 路径，前端这边大小写/斜杠都可能不同）
//: 规则收在 00-core.js 的 wsNorm：任务台（dtWsKey）、标签栏（sessAskKey）用的是同一条。
const activeNorm = wsNorm;

function activeKeyOf(t) {
  return tabKey(t.sid, t.ws || S.workspace || "");
}

// ask 卡靠 SSE 推过来，而 SSE 这条通道是「发出去就不管」的：_sse_send 往一条已经
// 断掉、或已被 OS 缓冲吞掉的连接写**不会报错**，于是既没有 ask.gone 也没有重发，
// 用户只能盯着「生成中」干等满后端那 600 秒。controller 非空只说明"这一轮还在本
// 页面跑着"，不说明"事件真到了浏览器"——所以它不该成为跳过补画的理由，只该让补画
// 先等一拍，把「SSE 正常」这条主流路让出来。
const ASK_FALLBACK_MS = 20000;
const ASK_FALLBACK_AT = new Map();   // 标签 key → 首次发现"在跑却无卡"的时刻

// 本会话还有没有活着的 ask 卡。口径照抄 expireAsks 收尾段：.ask-card:not(.flat)
// 加上 wk（= dtWsKey）/ sid 双过滤；人工作业卡没有 data-ask-id，天然不算。
// 必须同源：两处判的不是同一批卡，就会出现"收尾把卡收了、这里还说有卡"（永不补画）
// 或反过来（每拍都补一次），补画时机跟着一起跑偏。
function askHasLiveCard(t) {
  const box = (t && t.box) || null;
  if (!box || typeof box.querySelectorAll !== "function") return false;
  const wk = (typeof dtWsKey === "function")
    ? dtWsKey
    : (p) => String(p || "").replace(/[\\/]+/g, "\\").replace(/\\+$/, "").toLowerCase();
  const tws = wk(t.ws || S.workspace || "");
  const tsid = String(t.sid || "");
  for (const card of box.querySelectorAll(".ask-card:not(.flat)[data-ask-id]")) {
    const cws = wk((card.dataset || {}).askWs || "");
    const csid = String((card.dataset || {}).askSid || "");
    if (cws && tws && cws !== tws) continue;
    if (csid && tsid && csid !== tsid) continue;
    return true;
  }
  return false;
}

// 「在跑但一张卡都没有」持续够久才算兜底到期。有卡就清计时：SSE 到了就不该再补，
// 否则每 3 / 15 秒白问一次 live。
function askFallbackDue(t) {
  const key = activeKeyOf(t);
  if (askHasLiveCard(t)) { ASK_FALLBACK_AT.delete(key); return false; }
  const t0 = ASK_FALLBACK_AT.get(key);
  if (!t0) { ASK_FALLBACK_AT.set(key, Date.now()); return false; }
  return Date.now() - t0 >= ASK_FALLBACK_MS;
}

async function syncActiveSessions() {
  let list = [];
  let asks = [];          // 待答快照（全局），下面用来判断"这个会话在等我答题"
  try {
    const r = await api("/api/chat/active");
    list = (r && r.active) || [];
    asks = (r && r.asks) || [];
  // 人工作业到点提醒（不经过模型，见 noticeHandoffDue）
  noticeHandoffDue((r && r.handoff_due) || []);
    ACTIVE_FAILS = 0;
  } catch (e) {
    // 老服务端没有这个接口 / 网络抖动：重试几次，一直失败就别再打扰
    ACTIVE_FAILS += 1;
    if (ACTIVE_FAILS < 5) scheduleActiveSync(15000);
    return;
  }

  // 标签索引：ws|sid → key。ws 对不上就跳过 —— 宁可少标一个，
  // 也不要把 A 项目"会话 1"的生成状态标到 B 项目的"会话 1"上。
  const byKey = {};
  for (const k of Object.keys(S.tabs || {})) {
    const t = S.tabs[k];
    if (t && t.sid) byKey[activeNorm(t.ws) + "|" + t.sid] = k;
  }

  // 全局待答快照：标签栏和会话弹窗靠它标「!」。以前只有任务台左栏能看出「别的
  // 会话在等我答题」，用户坐在这排标签上完全不知道，只能干等到超时。
  // 只在集合变化时重画标签栏 —— 这个函数 15 秒一轮，无条件重画会把悬停高亮和
  // 正开着的右键菜单一起闪掉。
  const askSet = new Set();
  for (const q of asks) {
    if (!q || !q.sid || !q.ws) continue;   // 没带工作区的别猜（同上：宁可少标一个）
    askSet.add(activeNorm(q.ws) + "|" + q.sid);
  }
  const askSig = Array.from(askSet).sort().join(",");
  if (askSig !== S.asksSig) {
    S.asksSig = askSig;
    S.asks = askSet;
    if (typeof updateTabBar === "function") updateTabBar();
  }

  const live = new Set();
  for (const it of list) {
    if (!it || !it.sid) continue;
    // 后端没带工作区（映射缺失）就别猜：早年 ws="" 会匹配到"早期建的、ws 也是空"
    // 的标签，把 A 项目正在跑的状态标到 B 项目上 —— 表现出来就是
    // "别的会话在跑，这个会话却发不出去（被判成生成中，排队）"。
    if (!it.ws) continue;
    const key = byKey[activeNorm(it.ws) + "|" + it.sid];
    if (!key || ACTIVE_SUPPRESS.has(key)) continue;
    const t = S.tabs[key];
    if (!t) continue;
    live.add(key);
    if (t.controller) continue;          // 本地有流，一切以本地为准
    // 没有 controller = 本地没有那条流，**不管 running 是什么都要纳入托管**。
    // 以前只在 !t.running 时才 add，于是「running 已被标成 true、controller 却是空」
    // （刷新 / 切工作区之后留下来的）这种标签两头都没人管：不进 ACTIVE_MIRROR，
    // 下面那圈收尾就轮不到它；liveMirrorTick 也要先有托管才会转。结果是后端
    // 早跑完了，界面还永久空白 + 按钮停在「停止」（见 md/会话状态机.md）。
    ACTIVE_MIRROR.add(key);
    if (!t.running) {
      // 起点用后端的 startedAt（耗时才对），但必须**传进第三参**而不是先赋值 ——
      // 先赋值这一行就成了"已经在跑"，setBtnRunning 的边沿逻辑不再重置起点
      setBtnRunning(true, t, Number(it.startedAt) || Date.now());  // 只是展示：controller 仍然是 null
      // 刷新 / 换窗口后重新接上：明确告诉用户任务没丢。后端那一轮还在跑
      // （断连不等于停止），只是这条流接不回去了。不说这句，界面只剩一个
      // 「停止」按钮，看着就像"刷新把任务弄没了"。
      if (S.tabs[S.activeSid] === t && typeof toast === "function") {
        toast("这一轮还在后台跑，刷新不影响；跑完会自动显示结果");
      }
    }
  }

  // 后端已经不占了：收掉镜像标记，并把这一轮的最终回复拉回来
  for (const key of Array.from(ACTIVE_MIRROR)) {
    if (live.has(key)) continue;
    ACTIVE_MIRROR.delete(key);
    HANDOFF_WAIT.delete(key);            // 同一条收尾路，别让下面那圈再拉一遍
    settleMirrorTab(S.tabs[key]);
  }

  // 点了「我完成了」之后的续跑：见 HANDOFF_WAIT 的注释
  for (const [key, mark] of Array.from(HANDOFF_WAIT)) {
    // 上面那圈刚收过同一个 key：快照里还留着，别重铺第二遍
    if (!HANDOFF_WAIT.has(key)) continue;
    const t = S.tabs[key];
    // 标签没了、或本地自己起了一轮流（用户又发了话）：交给正常收尾
    if (!t || t.controller) { HANDOFF_WAIT.delete(key); continue; }
    if (live.has(key)) { mark.seen = true; continue; }   // 后端正在跑，等它结束
    // 续跑线程要先把会话锁抢回来、再等第一包事件，这期间快照里还看不到它。
    // 宽限期只用于这一小段：判早了就会 settleMirrorTab 重铺一份**还没有结果**
    // 的历史，随后 HANDOFF_WAIT 被删，这一轮的正文再也不会自己出现。
    if (!mark.seen && Date.now() - mark.t0 < 10000) continue;
    HANDOFF_WAIT.delete(key);
    settleMirrorTab(t);
  }
  // 这一轮是「刷新 / 断流后由后端跑完」的：前端没有任何 finally 会走到，
  // 队列如果只在 finally 里出队，这条路上的排队消息永远不发。泵是那条路唯一的出口。
  if (typeof queueKick === "function") queueKick();

  // 刷新页面 / 换窗口之后，正在等用户点的那张选择题会**消失**：卡片是走发起
  // 请求那条 SSE 推过来的，刷新就把连接断了，可后端 `_ask_wait` 还在那头阻塞
  // 等着（最长 600 秒）。用户看到的是"生成中"，却一个按钮都没有 —— 只能干等
  // 到超时，那一轮等于白跑。
  //
  // `/api/chat/active` 的 asks 只够判断"**这个**会话在等我答题"（它给左栏标
  // 「!」用，只带 ws/sid/question），重画卡片还要 id/options/multi —— 那些在
  // `/api/chat/live` 里有齐全的一份（和任务台补画走的是同一个接口）。
  const cur = S.tabs[S.activeSid];
  // controller 非空 = 这一轮就在本页面跑着，正常情况下卡片由 SSE 直接推过来。
  // 但"推过来"只是后端的视角（见 ASK_FALLBACK_MS 的注释），连接死了它也不知道，
  // 所以 controller 非空时改成"先等一拍，仍没卡就补"，而不是直接不补。
  if (cur && cur.sid) {
    // controller 空 = 刷新 / 换窗口，本来就没有流，立刻补，不计时
    if (!cur.controller) ASK_FALLBACK_AT.delete(activeKeyOf(cur));
    const askable = asks.some((q) => q && q.sid === cur.sid
      && activeNorm(q.ws) === activeNorm(cur.ws));
    // 后端已经不在等答了就把计时清掉：不然这一拍记下的 t0 会留到模型下一轮重新
    // ask_user 时，让补画一上来就被判成"等够 20 秒"，抢在 SSE 前面画一张。
    if (!askable) ASK_FALLBACK_AT.delete(activeKeyOf(cur));
    // 有活卡就早退：resume（controller 为空）时上面那个 `||` 恒真，以前每 3 秒
    // 白打一次 live、再写一条 got=1/painted=0 的 ask.paint。加一句"卡还在不在
    // DOM 里"，在就什么都不用做（`askHasLiveCard` 的口径同 expireAsks）。
    // 【AI改】待办带活着就整条兜底都不用走。
    // 带子模式下 renderAsk 恒返回 false（卡片进 #pendDock / #dtPendDock，见 26-pending.js
    // 的 pendBandOn 注释），askHasLiveCard 也永远读不到 .ask-card，于是这个条件每 20 秒
    // 成立一次：addBotTo 建一行 → attachRow 无条件 scrollToBottomTo → trimMessages 满了
    // 就删掉最旧的真实历史行 → renderAsk 说 false → dropEmptyRow 收壳。用户报的
    // 「ask 一直不点，界面每 20 秒自己弹到底部、历史还少一条」就是这条循环。
    // 断在这里而不是去改 renderAsk 的契约：带子是真画了卡，只是不在 tab.box 里。
    if (askable && !(typeof pendBandOn === "function" && pendBandOn())
        && !askHasLiveCard(cur)
        && (!cur.controller || askFallbackDue(cur))) {
      api("/api/chat/live?sid=" + encodeURIComponent(cur.sid), null, { ws: cur.ws })
        .then((d) => {
          // 请求是异步的：回来时用户可能已经切走了，别把 A 的卡片画到 B 上
          if (S.tabs[S.activeSid] !== cur) return;
          const got = ((d && d.asks) || []).length;
          let painted = 0;
          // 每道 continue 都带原因收进 skips，最后并进同一条 ask.paint。
          // 为什么需要：这条路径以前只报 got/painted，一旦 got>0 而 painted=0
          // （用户报的就是这种），光看两个数字分不出是哪道判据吞的 —— 而那几道
          // 判据的修法完全不同（dup-node 是 DOM 残留，ws-mismatch 是归属串了，
          // done/folded 是收尾账本先到了）。逐条 rtLog 不行：一轮可能捞到好几张，
          // 会把 runtime.log 刷满，所以只汇总成一个短字段。
          const skips = [];
          for (const a of ((d && d.asks) || [])) {
            const skip = (why, detail) => {
              skips.push(why + ":" + String((a && a.id) || "-").slice(0, 6)
                + (detail ? "(" + detail + ")" : ""));
            };
            // 已经画过（askNodes 有它**且节点还在文档里**）就跳过，否则会每 15 秒
            // 多出一个空气泡。没选项的画不出按钮，也不建行。
            //
            // 判 isConnected 而不是只判表里有：重铺（切标签 / clearMessages）之后
            // 节点已经不在文档里，只按 id 判等会让这张卡从此再也画不回来。
            if (!a || !a.id) { skip("no-id"); continue; }
            if (askNodes[a.id] && askNodes[a.id].isConnected) {
              // 只记 "dup-node" 说明不了问题：它已经在 DOM 里，可用户报的是看不见。
              // 高度 0 / 祖先不可见（offsetParent 为 null）/ 停在视口外，三种表现
              // 在界面上一样，修法完全不同，所以把位置一起带出去。
              const n = askNodes[a.id];
              const r = (typeof n.getBoundingClientRect === "function")
                ? n.getBoundingClientRect() : { top: 0, height: 0 };
              skip("dup-node", "h=" + Math.round(r.height || 0)
                + ",top=" + Math.round(r.top || 0)
                + ",vp=" + (r.top >= 0 && r.top < (window.innerHeight || 0) ? 1 : 0)
                + ",off=" + (n.offsetParent ? 1 : 0)
                // askNodes 是**全局**表，不按标签分。卡片被画进后台标签的 box 时
                // 就属于这里：askHasLiveCard(cur) 只看当前标签，所以放行；而
                // isConnected 仍为 true，于是当前标签永远补不出一张。
                + ",at=" + ((n.closest && (n.closest(".sess-panel") || {}).dataset || {}).sid
                  || "-") + "/" + String(cur.sid || "-"));
              continue;
            }
            if (!(a.options || []).length) { skip("no-options"); continue; }
            // 归属再核一遍：上面 askable 那次预判和这次请求是两次往返，中间
            // 切过会话就判不住了。
            //
            // **这里必须 fail-closed**（缺 ws 就不画），和以前「字段缺失时照画」
            // 相反：这条分支是**补画**，一次性把所有待答项摊到当前标签上，
            // 判不出归属就等于可能在往别人的会话里塞卡。缺字段意味着判不出，
            // 那就别画 —— 真属于这个标签的那张，SSE 会画（SSE 有确定的 h.tab）。
            if (!a.ws) { skip("no-ws"); continue; }
            if (activeNorm(a.ws) !== activeNorm(cur.ws)) { skip("ws-mismatch"); continue; }
            if (a.sid !== undefined && String(a.sid) !== String(cur.sid)) { skip("sid-mismatch"); continue; }
            // 这一问已经收尾过（答过 / 失效）：它在账本里 / 文档里已是一行记录。
            // 再补画一张可点的活卡片，等于把刚折叠好的记录顶掉 —— 后端那边
            // `_ask_wait` 早就返回了，点了只会回「那一轮已结束」，用户看到的是
            // "选过了又说没选"。先判再建行，别留下一个空壳。
            const asid = (a.sid !== undefined) ? a.sid : cur.sid;
            if (askDoneGet(a.ws, asid, a.id)) { skip("done"); continue; }
            if (askFoldedIn(cur.box, a.id)) { skip("folded"); continue; }
            const host = addBotTo(cur, false);
            // addRow 取不到 tab.box 时返回 null（见 addRow 开头），这时建不出行，
            // 也就没地方挂卡片 —— 同一类静默失败，单独给个原因。
            if (!host) { skip("host-null"); continue; }
            // 行是先建的（addBotTo），renderAsk 可能一个节点都不画（band 早退 /
            // 已折叠 / 没有选项）。不回滚就等于每拍留一个空 .row.bot：日志里
            // ask.paint got=1 painted=1 出现了 400+ 次，界面上就是一片上千像素的空白，
            // 而且先吃掉 trimMessages 的名额、把真实历史行裁掉。
            if (renderAsk(host, a) === false) {
              dropEmptyRow(host);
              skip("no-card");
              continue;
            }
            painted += 1;
          }
          // 这条路径以前是哑的：补画到底跑没跑、捞到几张，全看不出来，只能靠
          // "用户说没卡"反推。留一条痕，下次直接搜 ask.paint。不按 got 加条件：
          // got=0 是「/api/chat/active 说在等、live 却给不出」的不一致态，正是最
          // 该留下的那一条。走到这里的频率本来就低（20 秒一次且确实没卡）。
          rtLog("ask.paint", "补画", {
            sid: cur.sid, ws: cur.ws || "",
            via: cur.controller ? "fallback" : "resume", got, painted,
            // skip 只在不为空时才有内容：空串说明每条都真画了（或后端没给），
            // 这时 got-painted 自己就说得清，不用再堆一个字段。
            skip: skips.join(","),
          });
        })
        .catch(() => { /* 补画失败不影响状态同步，下一轮还会再试 */ });
    }
  }

  // 有会话在别处（任务台）跑着：起 / 续接续轮询，把正在写的正文画到当前标签上。
  // 放在状态同步末尾而不是 switchTab 里：切标签时下 1.5 秒那一拍自己就接上了，
  // 而这里顺手把"刚发现后端在跑"的那一刻也叫醒一次，不用等下一拍。
  liveMirrorSchedule();

  // 还有镜像在跑、或刚点完人工作业在等续跑，就 3 秒问一次；
  // 都空了放慢（只为了发现"别的窗口在跑"）
  scheduleActiveSync((ACTIVE_MIRROR.size || HANDOFF_WAIT.size) ? 3000 : 15000);
}

function scheduleActiveSync(ms) {
  if (ACTIVE_TIMER) clearTimeout(ACTIVE_TIMER);
  ACTIVE_TIMER = setTimeout(() => {
    ACTIVE_TIMER = 0;
    if (document.hidden) { scheduleActiveSync(15000); return; }
    syncActiveSessions();
  }, ms || 15000);
}

// ---------------------------------------------------------------------------
// 跨窗口接续显示：任务台里发起的那一轮，主界面跟着看
// ---------------------------------------------------------------------------
// 为什么需要：那一轮的 SSE 连接属于**发起它的那个窗口**（任务台）。窗口被关掉
// 或刷新之后连接就断了，但后端不会因此停止（`should_cancel` 的注释说得明白：
// 断连只是不再往这条死连接写事件，那一轮照旧跑完并写进会话）。
//
// 于是主界面这边只剩一个「停止」按钮（`syncActiveSessions` 标的镜像状态），
// 正文一个字都看不见 —— 用户以为任务丢了，其实它一直在跑。关掉任务台被当成
// 「中断任务」，就是这么来的。
//
// 补法：这个标签没有本地 controller、后端又还在跑，就去轮询 `/api/chat/live`
// 把正在写的正文 / 工具行 / 当前阶段画进一条**临时气泡**（不写历史、不进
// h.text、不进 S.lastBot 那套收尾逻辑）。后端说 running=false 就撤掉气泡、
// 重新铺一次历史，和本地发起那一轮的收尾长得一样。
//
// 只画**当前**标签：别的标签在后台跑着，用户切过去时下一拍自然接上 —— 轮询
// 循环在 `ACTIVE_MIRROR` 或 `LIVE_MIRROR` 非空期间一直转着。
const LIVE_MIRROR = new Map();   // tabKey -> { h, body, seq, sig, painted }
let LIVE_TIMER = 0;

function liveMirrorGet(t) {
  return t ? LIVE_MIRROR.get(activeKeyOf(t)) : null;
}

/**
 * 开（或复用）这条临时气泡。
 *
 * 结构走 `addBotTo`，和正常那条回复一模一样：`.row > .wrap > .inner`，正文是
 * `.bubble`、工具行是 `.tool-row`、阶段是 `.stage-bar` —— 用户看到的是同一套
 * 排版，不是"另一套预览"。
 */
function liveMirrorOpen(t) {
  const k = activeKeyOf(t);
  let m = LIVE_MIRROR.get(k);
  if (m && m.h && m.h.inner && m.h.inner.isConnected) return m;
  const h = addBotTo(t, false);
  if (!h) return null;
  // 目的只有一个：让用户知道"这段不是这个窗口发的、关掉那个窗口也没事"，
  // 否则看到自己没发过的回答在眼前长出来，第一反应是串台了。
  const tip = document.createElement("div");
  tip.className = "notice";
  tip.textContent = "这一轮在别的窗口里发起（任务台），这里实时同步；"
    + "关掉那个窗口不影响结果";
  h.inner.appendChild(tip);
  const body = document.createElement("div");
  h.inner.appendChild(body);
  m = { h, body, seq: -1, sig: "", painted: false, d: null,
        bar: null, barLabel: "", busyEl: null };
  // 段账本挂在这条临时气泡上：引擎靠它做前缀增量，气泡撤掉时整份一起丢
  //（见 liveMirrorClose）。字段名和任务台的 DT.chat 一致 —— 那是引擎的约定。
  m.st = {
    history: [], histKeys: [], histEls: [], histSid: "", histMore: null,
    live: "", segs: [], trace: "", busy: "", running: true,
    liveEl: body, segKeys: [], segEls: [], segMoreEl: null,
    toolRows: [], toolCap: 0, traceSig: "", anchorH: 0,
    paintedSid: "", forceBottom: false,
  };
  m.painter = segsPainter({
    st: m.st,
    // 只画「实时那一条」，历史归 paintHistoryInto 管：引擎的 reset 分支永远
    // 不会被走到（这里只调 paint(false)），所以 makeRow / makeMore 用不上。
    getLog: () => t.box,
    curKey: () => k,
    makeRow: () => document.createElement("div"),
    makeMore: () => null,
    makeLiveRow: () => body,          // liveEl 已预置，引擎不会自己建
    makeTraceRow: (tr) => makeTraceRow({
      name: tr.name || "", args: tr.args || "", result: tr.result || "",
      run: tr.run,
    }),
    makeStageLine: (s) => buildStageDone({
      kind: s.kind || "stage_done", name: s.name || "", conclusion: s.text || "",
      auto: !!s.auto, final: !!s.final, flow: s.flow || "",
    }),
    parseTrace: (s) => parseTrace(s),
    mdInto: (node, raw) => chatMdInto(node, raw),
    nearBottom: () => nearBottom(t),
    pinHook: () => {},
    pinBottom: () => scrollToBottomTo(t),
    
    // 主界面的工具行从来不折（历史里也是全列出来）：这里跟着它，别让同一个
    // 界面出现两种折叠规矩。上限给到永远不会触发的量级。
    maxTools: 1000000,
    bodyClass: "bubble",
    bodySel: ".bubble",
    liveClass: "live",
    stageLabel: (s) => stageInfo(s).label,
    afterLive: () => liveMirrorTail(m, t),
  });
  LIVE_MIRROR.set(k, m);
  return m;
}

/** 撤掉临时气泡（重铺历史之前必须先撤，否则同一段正文会留两遍）。 */
function liveMirrorClose(t) {
  const k = activeKeyOf(t);
  const m = LIVE_MIRROR.get(k);
  if (!m) return;
  LIVE_MIRROR.delete(k);
  try {
    // 整行删：只删 .inner 会在消息区留下一个空的 .row.wrap
    const row = m.h && m.h.inner ? m.h.inner.closest(".row") : null;
    if (row && row.parentNode) row.parentNode.removeChild(row);
    else if (m.h && m.h.inner && m.h.inner.parentNode) {
      m.h.inner.parentNode.removeChild(m.h.inner);
    }
  } catch (e) { /* 已经不在文档里 */ }
  // 这条气泡曾经占用过 S.lastBot：留着它，熄屏中断那条提示会写进一个
  // 已经删掉的节点（用户什么也看不到）。
  if (S.lastBot === m.h) S.lastBot = null;
}

/**
 * 按 `/api/chat/live` 的 segs 重铺临时气泡。
 *
 * 为什么整体重建而不是增量追加：轮询 1.5 秒一拍，segs 最多 300 段，重建的
 * 代价可以忽略；增量对齐要维护"上一拍画到第几段"，一旦后端把末尾那段正文
 * 改写（`_chat_live_reset` 会就地替换），增量那边就会把旧的一段留在界面上。
 * 重建不会残留，代价是滚动位置由 `scrollToBottomTo` 接管。
 *
 * `sig` 判等挡掉"什么都没变"的那一拍，免得每 1.5 秒把整块 DOM 掀一次
 * （表格 / 代码块重排会让正在读的页面跳一下）。
 */
function liveMirrorPaint(t, d) {
  const m = liveMirrorOpen(t);
  if (!m || !m.body) return;
  const segs = Array.isArray(d.segs) ? d.segs : [];
  const label = (d.stage && d.stage.label) || "";
  const sig = String(d.seq) + "|" + (d.running ? 1 : 0) + "|" + label
    + "|" + segs.length;
  if (sig === m.sig) return;
  m.sig = sig;
  m.seq = Number(d.seq) || 0;

  m.d = d;
  const st = m.st;
  st.segs = segs;
  st.live = String(d.text || "");
  st.busy = String(d.busy || "");
  st.running = true;                 // 这条临时气泡只在「后端还在跑」时存在
  // 兜底节点（后端还没攒出 segs 时画的那一整段正文，见 liveMirrorTail）不能
  // 留到段分支：留着的话同一段话会以「一段一个气泡 + 整段一个气泡」出现两遍。
  if (segs.length && m.fbEl) {
    if (m.fbEl.parentNode) m.fbEl.remove();
    m.fbEl = null;
  }
  // 交给共用的段引擎（02-segs-paint.js）：前缀没变就只追加 / 只改文字，
  // 「工具→正文→工具」的穿插、_mdSrc 缓存、阶段行、工具行就地更新全在里面 ——
  // 和任务台同一套规则。以前这里是每拍 `body.textContent=""` 整块重建，
  // 每段都重跑一次 mdToHtml。
  m.painter.paint(false);
  m.painted = true;
}

/**
 * 引擎不管的两样东西（它们不属于 segs）：当前阶段那条分隔、以及「校验中…」。
 *
 * 挂法必须幂等 —— 引擎每拍都会调一次；把节点挪到开头是**因为**阶段条永远
 * 在最上面，而引擎每拍往后追加段，插一次就够。
 */
function liveMirrorTail(m, t) {
  const d = m.d || {};
  const body = m.body;
  if (!body) return;
  const label = String((d.stage && d.stage.label) || "");
  if (label) {
    if (!m.bar) {
      m.bar = document.createElement("div");
      m.bar.className = "stage-bar";
      m.barLabel = "";
    }
    if (m.barLabel !== label) {
      m.bar.textContent = label;
      m.barLabel = label;
    }
    if (body.firstChild !== m.bar) body.insertBefore(m.bar, body.firstChild);
  } else if (m.bar && m.bar.parentNode) {
    m.bar.remove();
    m.barLabel = "";
  }
  // 「校验中…」：交付前的同步核对一个事件都发不出来，只有 live 里有
  const busy = String(d.busy || "");
  if (busy) {
    if (!m.busyEl || m.busyEl.parentNode !== body) {
      m.busyEl = document.createElement("div");
      m.busyEl.className = "notice busy-hint";
      body.appendChild(m.busyEl);
    }
    if (m.busyEl.textContent !== busy) m.busyEl.textContent = busy;
  } else if (m.busyEl && m.busyEl.parentNode) {
    m.busyEl.remove();
    m.busyEl = null;
  }
  // segs 还空着时引擎兜底画的那一整段正文记一笔：等 segs 一来就得摘掉
  //（见 liveMirrorPaint），否则同一段话会同时以「整段」和「分段」出现两遍
  m.fbEl = (m.st.segs && m.st.segs.length) ? null : body.querySelector(".bubble");
}

/** 这一轮结束了（或在别处被接手了）：撤气泡、按历史重铺。 */
function liveMirrorDone(t) {
  if (!t) return;
  const had = !!liveMirrorGet(t);
  liveMirrorClose(t);
  if (!had) { liveMirrorSchedule(); return; }
  const k = activeKeyOf(t);
  ACTIVE_MIRROR.delete(k);          // 已经自己收尾了，别让 syncActiveSessions 再来一遍
  setBtnRunning(false, t);
  t.rendered = false;
  reloadBoardChat(t);               // 同 settleMirrorTab：当前标签重铺，后台标 lazy
  liveMirrorSchedule();
}

/**
 * 接续轮询的一拍。
 *
 * 只处理**当前标签**，且只在"后端还在跑、但这个标签没有本地流"时干活：
 *   · 有 controller → 这一轮就在本页面，SSE 会推事件，不抢；
 *   · 既没 controller 也没被标成生成中 → 没东西可接。
 */
async function liveMirrorTick() {
  LIVE_TIMER = 0;
  const t = S.tabs[S.activeSid];
  if (!t || !t.sid) { liveMirrorSchedule(); return; }
  if (t.controller) {
    // 本地流接手了（用户在这个窗口里重新发了一条）：临时气泡让位，
    // 否则同一轮的内容会在界面上出现两份。
    liveMirrorClose(t);
    liveMirrorSchedule();
    return;
  }
  const k = activeKeyOf(t);
  if (!t.running && !LIVE_MIRROR.has(k)) { liveMirrorSchedule(); return; }
  const m = LIVE_MIRROR.get(k);
  let d = null;
  try {
    d = await api("/api/chat/live?sid=" + encodeURIComponent(t.sid)
                  + "&seq=" + (m && m.seq >= 0 ? m.seq : ""),
                  null, { ws: t.ws || S.workspace || "" });
  } catch (e) { liveMirrorSchedule(); return; }
  // 请求在飞的这一拍里用户可能已经切走、或者自己发了一条：这份属于上一个状态
  if (S.tabs[S.activeSid] !== t || t.controller) { liveMirrorSchedule(); return; }
  if (!d) { liveMirrorSchedule(); return; }
  if (d.unchanged) { liveMirrorSchedule(); return; }
  if (!d.running) {
    // 后端已经收尾：正式内容在历史里了，把临时气泡换成它。
    // 「从来没画过」（painted=false）同样要收：以前这里只排下一拍，指望
    // syncActiveSessions 收状态，可那个函数只认 ACTIVE_MIRROR 里的标签 ——
    // 空白就一直挂着。settleMirrorTab 幂等（没有临时气泡就只复位按钮 + 重铺），
    // 两边都收一次也不会画两遍。
    if (m && m.painted) liveMirrorDone(t);
    else settleMirrorTab(t);
    return;
  }
  liveMirrorPaint(t, d);
  liveMirrorSchedule();
}

function liveMirrorSchedule() {
  if (LIVE_TIMER) return;
  // 当前标签标着「生成中」却没有 controller（刷新 / 换窗口带过来的状态）也要转：
  // 这种标签进不了 ACTIVE_MIRROR（那个集合只装后端还活着的），没人叫醒它就
  // 永远空白、按钮也一直停在「停止」。转起来 liveMirrorTick 会去问后端，
  // 问出 running=false 就 settleMirrorTab 收尾重铺（见 md/会话状态机.md）。
  const _cur = S.tabs[S.activeSid];
  const _orphan = !!(_cur && _cur.running && !_cur.controller);
  if (!ACTIVE_MIRROR.size && !LIVE_MIRROR.size && !_orphan) return;   // 没有要接的：停转，等 syncActiveSessions 叫醒
  // 后台标签页里定时器会被节流到秒级、fetch 也可能被压住：这时慢一点没意义，
  // 但也不能停 —— 用户切回来那一拍要能立刻接上。
  const gap = document.hidden ? 3000 : 1500;
  LIVE_TIMER = setTimeout(() => {
    LIVE_TIMER = 0;
    if (document.hidden) { liveMirrorSchedule(); return; }
    liveMirrorTick();
  }, gap);
}

function stop(src, tab) {
  // 第二参：停哪个标签的会话。不传就是当前标签（底部按钮、队列都走这条）。
  // 标签栏那颗 ■ 传的是**它自己** —— 后台标签在跑时，前台根本不是它
  const t = tab || curTab();
  if (!t) return;
  // 先给后端一个**明确的**停止信号，再断开连接。
  //
  // 只 abort 是不够的：连接断开在内核层面未必立刻可见（半关、代理缓冲、
  // 数据还在发送队列里），后端的 select+MSG_PEEK 就探不到 EOF，于是它
  // 继续跑、会话占用不释放 —— 界面表现就是「点了停止，再发消息说过上
  // 一条还在进行」。带上 sid/ws 让它认得出是哪个会话。
  // 第二次点停止（6 秒内没退干净又点了一次，或轮询把按钮标回「停止」后
  // 再点）带 force：后端直接把在途占用摘掉，立刻能发下一条，不再干等。
  const force = !!(t.lastStopAt && Date.now() - t.lastStopAt > 6000);
  t.lastStopAt = Date.now();
  // 记下这次停止是哪个入口发起的：后端 chat.stop 日志只记了「收到了请求」，
  // 查不出是谁发的。本机反复出现「我没点停止却显示已停止」，靠这条对时间线。
  //   btn   = 底部按钮（生成中它会被改成「停止」）
  //   queue = 队列「立即发送」（会先停掉正在跑的那一轮）
  const ws = t.ws || "";
  if (typeof rtLog === "function") {
    rtLog("chat.stop.ask", "", {
      sid: t.sid, ws: ws,
      src: src || "?", force: force,
    });
  }
  if (!ws) {
    // 标签自带的 ws 丢了就别发：后端认不出这是哪个工作区的会话，发出去
    // 只会误停别处同名的 sid（两个工作区都有 s1）——「停 A 停成了 B」。
    toast("这个标签没有绑定工作区，刷新页面后重新打开它再停止", true);
    return;
  }
  let sp = null;
  try {
    sp = api("/api/chat/stop",
      { sid: t.sid, ws: ws, force: force })
      .catch((e) => {
        // 以前这里 .catch(()=>{}) 把失败吞了：停止请求 401/404 时界面照样
        // 提示「已停止」，用户看到的却是那一轮还在跑。留一条客户端日志。
        if (typeof rtLog === "function") {
          rtLog("chat.stop.fail", String((e && e.message) || e),
            { sid: t.sid, force: force });
        }
      });
  } catch (e) { /* 忽略 */ }
  // 记下这次请求：用户往往点完停止立刻重发，如果新消息先到后端，
  // 停止标记还没立起来，新消息就会被判成「上一条还在跑」—— 正是截图里那句。
  t.stopPromise = sp;
  if (t.controller) {
    t.controller.abort();   // 断开连接，省得白等；后端也会自己停
    t.controller = null;
  }
  setBtnRunning(false, t);
  // 正等着作答的选择题卡片一并收回：停止标记立起来之后，后端那个 ask_user
  // 会立刻返回「用户中断了提问」，卡片再点也没有意义。
  expireAsks(t);
  // 刷新后镜像出来的"生成中"：后端那边还要几秒才收尾，
  // 这段时间别再让轮询把它标回去（否则按钮会闪回「停止」）
  const mk = activeKeyOf(t);
  ACTIVE_MIRROR.delete(mk);
  ACTIVE_SUPPRESS.add(mk);
  // force 时后端已经把在途占用摘掉了，但旧那一轮还在收尾，/api/chat/active
  // 这一拍照样会报它在跑 —— 压 60 秒，别再让按钮闪回「停止」。
  setTimeout(() => ACTIVE_SUPPRESS.delete(mk), force ? 60000 : 12000);
  toast(force ? "已强制解锁，可以发下一条了" : "已停止");
}


// 手机熄屏时浏览器会冻结本页：fetch 的流被挂起，reader.read() 永远等不到数据
// —— 表现就是「一直转圈，停不下来」。所以熄屏时要主动掐断连接。
// **注意不是取消任务**：后端 `_client_gone()` 探测到断开后仍会把这一轮跑完并
// 写进会话，回到前台刷新就能看到完整结果。
//
// 坑：visibilitychange 在「切到别的窗口 / 切标签页 / 最小化」时同样会触发
// hidden，但桌面浏览器那时**不会冻结页面**，流还在正常收。照旧逻辑一律掐断，
// 结果只是点一下别的窗口回来就提示「中断了，刷新看结果」—— 纯属误报。
//
// 真正的判据只有熄屏才成立：`window.screen.visibilityState === "hidden"`。
// 这个属性桌面上恒为 "visible"，只有手机锁屏才变 "hidden"。
// 拿不准时一律**不掐**：宁可极少数老机型真的转圈，也不要天天误报中断。
function screenOff() {
  try {
    return !!(window.screen && window.screen.visibilityState === "hidden");
  } catch (e) { return false; }
}

let hiddenAborted = false;

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") {
    if (S.controller && S.running && screenOff()) {
      hiddenAborted = true;
      try { S.controller.abort(); } catch (e) { /* 忽略 */ }
      S.controller = null;
    }
    return;
  }
  // 回到前台：把「被系统掐断」的观感说清楚，否则用户会以为是自己点错了
  if (hiddenAborted) {
    hiddenAborted = false;
    setBtnRunning(false);
    // 只在界面上还什么都没画时才补这句：已经画出内容时，正文比提示有用
    const lb = S.lastBot;
    if (lb && !(lb.st && lb.st.segs.length)) {
      chatNote(lb, "（熄屏导致连接中断，后端仍在继续处理；刷新页面可查看完整结果）");
    }
    toast("熄屏中断了连接，刷新可看完整结果");
  }
});

// ---------------------------------------------------------------------------
// 发送排队
// ---------------------------------------------------------------------------
// AI 正在生成时用户往往还想说下一句。以前 `send()` 遇到 `tab.running` 直接
// return —— 输入框里的字还在，但按回车毫无反应，像卡死了。
// 现在改成排队：这一轮结束后自动发下一条；也能手动「立即发送」（先停当前轮）、
// 「编辑」（拿回输入框改）或「取消」。
//
// 队列挂在**标签**上而不是全局：切到别的会话时看到的是那个会话自己的队列。

let SQ_SEQ = 0;

/**
 * 正在生成时把这句话「插」进当前轮（中途补充），插不进去返回 false。
 *
 * 和排队不同：排队是等这一轮跑完再发（AI 已经按原计划做完了），插话是
 * **不打断**地让 AI 在下一步之前看见 —— 已经跑过的工具不白跑，说错的方向
 * 能立刻纠回来。后端只在「下一批工具结果回填完」那一刻吸收（那时插一条
 * user 消息才不会打断 tool_calls 配对），所以插入是「下一步生效」，不是
 * 立刻打断当前这一步。
 *
 * 只发文本：带附件时一律走排队，别把图/文件悄悄丢掉。
 */
async function tryInject(tab, text, ws) {
  if (!tab || !tab.sid || !text) return false;
  if (S.attachments && S.attachments.length) return false;
  try {
    const r = await api("/api/chat/say",
      { sid: tab.sid, ws: ws || tab.ws || "", message: text },
      { timeout: 8000 });
    // 只看 ok：running=false 也可能是**接住了** —— 那一轮停在人工作业上等人，
    // 后端把话存进了挂起点（人点完成的续跑一起交给 AI）。按 running 判会退回
    // 排队，用户看到的就是「插一句，流程却又从第 1 步重开」。
    if (!r || !r.ok) return false;
    // 界面上得留痕：这条是「插进去的」，不是又开了一轮。
    // 打 .inject 记号：它此刻还没进历史（后端下一步才吸收），重铺历史时先摘掉
    // 再按历史重画，否则同一句话会和重画出来的那条并排显示两遍
    // （任务台侧同一套做法见 37-detached.js 的 .dt-inject）。
    const b = addUserTo(tab, text);
    const row = (b && b.closest) ? b.closest(".row") : null;
    if (row) row.classList.add("inject");
    toast(r.running ? "已插入当前轮，AI 下一步就能看到"
                    : "已记下：这一步恢复时会一起交给 AI");
    return true;
  } catch (e) {
    return false;      // 后端没接（没在跑 / 超时）：退回排队，消息不丢
  }
}

function queuePush(tab, text, files) {
  if (!tab) return;
  if (!tab.queue) tab.queue = [];
  tab.queue.push({ id: "q" + (++SQ_SEQ), text: text || "", files: files || [] });
}

/** 放回队首（进不去的那条不能凭空消失）。 */
function queueUnshift(tab, item) {
  if (!tab) return;
  if (!tab.queue) tab.queue = [];
  const it = { id: item.id || ("q" + (++SQ_SEQ)),
               text: item.text || "", files: (item.files || []).slice() };
  tab.queue.unshift(it);
  if (tab === curTab()) renderQueue(tab);
}

/** 队列条：只画当前标签的队列。 */
function renderQueue(tab) {
  const box = document.getElementById("sendQueue");
  if (!box) return;
  tab = tab || curTab();
  const q = (tab && tab.queue) || [];
  if (!q.length) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.classList.remove("hidden");
  box.innerHTML = "";

  const head = document.createElement("div");
  head.className = "sq-head";
  head.textContent = "排队中 " + q.length + " 条（这轮结束后自动发送）";
  box.appendChild(head);

  q.forEach((it, idx) => {
    const row = document.createElement("div");
    row.className = "sq-row";

    const n = document.createElement("span");
    n.className = "sq-n";
    n.textContent = (idx + 1) + ".";

    const t = document.createElement("span");
    t.className = "sq-text";
    const extra = (it.files || []).length;
    const one = (it.text || "").replace(/\s+/g, " ");
    t.textContent = one || ("（" + extra + " 个附件）");
    t.title = it.text || "";

    const acts = document.createElement("span");
    acts.className = "sq-acts";
    const mk = (label, cls, fn) => {
      const b = document.createElement("button");
      b.textContent = label;
      if (cls) b.className = cls;
      b.addEventListener("click", fn);
      acts.appendChild(b);
    };
    // 「插入当前轮」：不打断正在跑的这一轮，把这条塞进 AI 的下一步。
    // 只在后端确实在跑的时候给这颗按钮 —— 没在跑的话这条本来就该等收尾后
    // 正常发出去，给个"插入"只会让人以为按了会立刻生效。
    if (tab.running) mk("插入", "", () => queueInjectNow(it.id));
    mk("立即发送", "", () => queueSendNow(it.id));
    mk("编辑", "", () => queueEdit(it.id));
    mk("取消", "danger", () => queueDrop(it.id));

    row.appendChild(n);
    row.appendChild(t);
    row.appendChild(acts);
    box.appendChild(row);
  });
}

/**
 * 插入当前轮：不打断正在跑的这一轮，把这条塞进 AI 的下一步（后端 /api/chat/say）。
 *
 * 带附件的条目不插：tryInject 只发文本，硬插会把图/文件悄悄丢掉 —— 退回排队，
 * 这轮结束后连附件一起发才不丢东西。插不进去（后端说这轮已经收尾了）同样
 * 不删条目，它还在队列里等正常发送。
 */
async function queueInjectNow(id) {
  const tab = curTab();
  if (!tab || !tab.queue) return;
  const i = tab.queue.findIndex((x) => x.id === id);
  if (i < 0) return;
  const item = tab.queue[i];
  if ((item.files || []).length) {
    toast("带附件的条目不能插进当前轮，等这轮结束一起发", true);
    return;
  }
  // 输入区挂着的草稿附件也会让 tryInject 返回 false（它按全局 S.attachments 判），
  // 单独拦一下，否则会落到下面那句「这一轮刚好结束了」的错误措辞上。
  if (S.attachments && S.attachments.length) {
    toast("输入框里还挂着附件，先发掉或清掉再插入这条", true);
    return;
  }
  // 成功不在这里 toast：tryInject 内部已经弹过了，而且它按后端的 running
  // 分「已插入当前轮」/「已记下：这一步恢复时会一起交给 AI」两种，措辞更准。
  if (await tryInject(tab, item.text || "", tab.ws || "")) {
    tab.queue.splice(i, 1);
    renderQueue(tab);
  } else {
    toast("这一轮刚好结束了，这条仍在队列里", true);
  }
}

function queueDrop(id) {
  const tab = curTab();
  if (!tab || !tab.queue) return;
  const i = tab.queue.findIndex((x) => x.id === id);
  if (i < 0) return;
  tab.queue.splice(i, 1);
  renderQueue(tab);
  toast("已取消这条排队");
}

/** 编辑 = 拿回输入框改；输入框里已有草稿时把草稿压回队首，不覆盖。 */
function queueEdit(id) {
  const tab = curTab();
  if (!tab || !tab.queue) return;
  const i = tab.queue.findIndex((x) => x.id === id);
  if (i < 0) return;
  const ip = document.getElementById("input");
  const draft = ip ? ip.value.trim() : "";
  const item = tab.queue.splice(i, 1)[0];
  if (draft) {
    tab.queue.unshift({ id: "q" + (++SQ_SEQ), text: draft, files: S.attachments.slice() });
    S.attachments = [];
    renderAttachments();
  }
  if (ip) {
    ip.value = item.text || "";
    ip.style.height = "auto";
    ip.style.height = Math.min(ip.scrollHeight, 190) + "px";
    ip.focus();
  }
  if ((item.files || []).length) {
    S.attachments = item.files.slice();
    renderAttachments();
  }
  renderQueue(tab);
}

/** 立即发送：先停掉正在跑的这一轮，再把它发出去。 */
async function queueSendNow(id) {
  const tab = curTab();
  if (!tab || !tab.queue) return;
  const i = tab.queue.findIndex((x) => x.id === id);
  if (i < 0) return;
  const ip = document.getElementById("input");
  if (ip && ip.value.trim()) {
    toast("输入框里还有没发出去的草稿，先发它或清空再插队", true);
    return;
  }
  const item = tab.queue.splice(i, 1)[0];
  renderQueue(tab);
  if (tab.running || tab.sending) {
    try { stop("queue"); } catch (e) { /* 停不下来也照发，send 会等 stopPromise */ }
    // running 由 stop() 同步清掉，sending 要等 fetch 收尾（finally）。
    // 最多等 2 秒，还不行就把这条放回队首，别让它凭空消失。
    for (let n = 0; n < 40 && tab.sending; n++) {
      await new Promise((r) => setTimeout(r, 50));
    }
    if (tab.sending) {
      tab.queue.unshift(item);
      renderQueue(tab);
      toast("上一条还在收尾，稍后再点「立即发送」", true);
      return;
    }
  }
  if (ip) ip.value = item.text || "";
  if ((item.files || []).length) {
    S.attachments = item.files.slice();
    renderAttachments();
  }
  send();
}

/**
 * 一轮结束：队列里还有就把下一条发出去。
 *
 * 为什么出队要带 tab，而且不看输入框：出队的语义是「上一轮说完了，接着发下一条」，
 * 跟此刻用户眼睛落在哪个标签、手在打什么字**无关**。以前只处理当前标签、还要求
 * 输入框是空的，于是切走一下、或者顺手打了几个字，队列就卡死在原地没人管 ——
 * 用户看到的正是「排队了，但上一轮结束没有自动发」。
 *
 * 也不碰输入框：出队走 send({dequeue}) 自带 text/files，草稿原地保留。
 */
function drainQueue(tab) {
  tab = tab || curTab();
  if (!tab || !tab.queue || !tab.queue.length) return;
  // 这一轮还没结束、或者上一拍的请求还在路上，就别动
  if (tab.running || tab.sending) return;
  const item = tab.queue.shift();
  if (tab === curTab()) renderQueue(tab);
  toast("已发送排队的消息" + (tab.queue.length ? "（还剩 " + tab.queue.length + " 条）" : ""));
  // send 是同步执行到第一个 await 的，里面立刻会把 tab.sending 立起来，
  // 所以下一拍泵不会再对同一个标签出队，这里不用额外占位。
  send({ tab: tab, text: item.text, files: item.files, item: item, dequeue: true });
}

// ---------------------------------------------------------------------------
// 队列泵
// ---------------------------------------------------------------------------
// 光靠 send() 的 finally 一处出队不够，这些路一条都不经过它：
//   · 刷新 / 断流后后端把这一轮跑完（前端只在 syncActiveSessions 里收到状态）；
//   · 队列是在别的标签上攒的，而当前标签刚好在跑；
//   · 上面 drainQueue 那几条「进不去就放回队首」的重试。
// 泵只做一件事：每隔一会儿看一遍还有没有「闲着的标签 + 非空队列」，有就发。
let Q_PUMP_TIMER = 0;
let Q_PUMP_BUSY = false;

function pumpQueues() {
  if (Q_PUMP_BUSY) return;
  Q_PUMP_BUSY = true;
  try {
    for (const key of Object.keys(S.tabs || {})) {
      const t = S.tabs[key];
      if (!t || !t.queue || !t.queue.length) continue;
      if (t.running || t.sending) continue;
      drainQueue(t);
    }
  } catch (e) { /* 泵不能把界面搞崩 */ }
  Q_PUMP_BUSY = false;
}

/** 立刻跑一次泵（不用等下一拍）。 */
function queueKick() {
  setTimeout(pumpQueues, 0);
}

function startQueuePump() {
  if (Q_PUMP_TIMER) return;
  Q_PUMP_TIMER = setInterval(pumpQueues, 1200);
}

// 泵停用（不是删函数）：主界面已无入队入口 —— #input / #sendBtn / #sendQueue
// 三样都已从 index.html 删除，tab.queue 恒为空，起来只是每 1.2 秒白遍历一遍标签。
// 出队那一整套（send({dequeue}) / drainQueue）保持完整，将来恢复输入区时
// 把下面这行取消注释即可。
// startQueuePump();

/**
 * 发一条消息。
 *
 * `opts`（可选）只有队列出队会传：{ tab, text, files, dequeue }。带了它就
 * 不再读、也不再清空输入框 —— 用户可能正在打别的话，草稿不能被冲掉。
 */
async function send(opts) {
  const o = opts || {};
  const fromQueue = !!o.dequeue;
  // 没有活动工作区就不能发：会话、记忆、.ai 都挂在某个工作区下面，
  // 没选工作区时后端会退回默认目录，聊出来的东西不知道落到哪儿，
  // 下次切工作区还会"凭空消失"。直接拦住比事后解释省事。
  if (!S.workspace) {
    toast("请先在左上角选一个工作区", true);
    return;
  }
  // 输入区是全局共用的（底部一套），切标签时内容不跟着走 —— 这是有意的：
  // 输入到一半切去别的会话看一眼再回来，草稿还在。
  const ip = document.getElementById("input");
  const text = (fromQueue ? String(o.text || "") : (ip ? ip.value : "")).trim();
  const queuedFiles = fromQueue ? (o.files || []).slice() : null;
  const hasFiles = queuedFiles ? queuedFiles.length > 0 : S.attachments.length > 0;
  // 空内容当误触直接返回。**必须放在建会话之前**，否则点一下空的发送
  // 就会白建一个空会话。
  if (!text && !hasFiles) {
    toast("输入框是空的（或者附件没带上）", true);
    if (ip) ip.focus();
    return;
  }

  // 「新会话」勾着：这条消息要发进**新建的会话**，不是当前会话。
  // 钩子放在上面的空内容检查**之后** —— 空输入点一下发送不该白建一个空会话。
  const newChk = document.getElementById("newSessChk");
  const wantNew = !!(newChk && newChk.checked);
  // 请求体不带任何 design 字段：写不写文档取决于所选模式的流程里有没有「改文档」这一步。

  // 绑定「发起时」的标签页：发送途中用户切到别的标签，回调里的 S 已经指向
  // 新标签了，继续用全局状态会把 A 的回复写进 B —— 所以全程用 tab 局部变量。
  // 出队时用队列条目记下的那个标签：后台会话的队列在它自己标签上，
  // 不能因为用户此刻在看别的会话就把消息发错地方。
  let tab = fromQueue ? (o.tab || null) : curTab();
  if (!fromQueue && (wantNew || !tab)) {
    // 没勾「新会话」但当前工作区一个标签都没有（刚切过来 / 全关光了）→
    // 现建一个再发。以前这里直接 return，表现就是"打了字、点发送，什么都没发生"。
    // 新建要请求后端，这中间再按一次回车会重入 send()：用一个只在建会话阶段
    // 生效的锁挡住，免得一次回车建出两个空会话。
    if (send._opening) return;
    send._opening = true;
    try {
      tab = await newSessionInWorkspace();
    } finally {
      send._opening = false;
      // 勾选是一次性的：发出去就取消，否则每按一次发送都会又开一个会话
      if (newChk && newChk.checked) {
        newChk.checked = false;
        const wrap = document.getElementById("newSessWrap");
        if (wrap) wrap.classList.remove("on");
      }
    }
    // 建失败已经 toast 过；建到了别的工作区（期间用户切走了）也不该偷偷发出去
    if (!tab || (tab.hidden && !fromQueue)) return;
  }
  const box = tab.box;
  // 标签必须**自带**工作区。以前这里用 `tab.ws || S.workspace` 兜底，一旦某个
  // 标签的 ws 是空（早期建的 / 恢复出来的老标签），这条消息就会被写进**当前
  // 页面**那个工作区里同名的会话 —— 两个工作区都有 s1 时，表现就是
  // "p60 的对话串到 jv 里"。宁可拦住让人刷新，也不要往错的地方写。
  const ws = tab.ws || "";
  if (!ws) {
    // 出队的条目放回队首：留着等这个标签修好，总比静默丢掉强
    if (fromQueue) {
      tab.sending = false;
      queueUnshift(tab, o.item || { text: text, files: queuedFiles || [] });
    } else {
      toast("这个标签没有绑定工作区，刷新页面后重新打开它再发", true);
    }
    return;
  }
  // 正在生成时一律排队，不动正在跑的这一轮 —— 与任务台同一规矩
  // （37-detached.js 的 dtSendChat 在 running 时也只走 dtQueueHere）。
  // 以前这里先试 tryInject：插得进去就直接进当前轮，结果同一句话在主界面
  // 会被"插入"、在任务台只会"排队"，两端走出两种结果。要立刻插进去就点
  // 队列表里的「插入」按钮 —— 那是显式动作，默认动作不改变正在跑的那一轮。
  // 出队（dequeue）跳过这一段：那一下后端可能还报 running（刚收尾），
  // 走排队会把它重新塞回队尾 —— 队列原地打转永远发不出去。
  if (!fromQueue && (tab.running || tab.sending)) {
    queuePush(tab, text, S.attachments.slice());
    S.attachments = [];
    renderAttachments();
    if (ip) { ip.value = ""; ip.style.height = "auto"; }
    renderQueue(tab);
    toast("已排队 " + tab.queue.length + " 条，这轮结束后自动发送（要立刻插进当前轮就点队列里的「插入」）");
    return;
  }
  // 出队：先把锁立起来。send 在下面还有 await（建会话 / 等 stopPromise），
  // 泵这一拍要是插进来，同一个标签会连出两条、并发撞后端 busy。
  // 后面每一条提前返回的分支都得把它放下，否则这个标签再也发不出东西。
  if (fromQueue && !tab) {
    toast("这条排队的消息找不到它所属的会话了，已取消", true);
    return;
  }
  if (fromQueue) tab.sending = true;
  // 同一轮可能已经跑着（比如后台标签刚被镜像成 running）：再发只会撞后端
  // 的 busy，还把这条消息的正文丢进空气里。放回队首，等这一轮收尾。
  // 别的 workspace 的隐藏标签也不发：那个工作区此刻不在页面上，发了它的
  // 工具调用会落到用户看不见的地方。
  if (fromQueue && (tab.running || tab.hidden)) {
    tab.sending = false;
    queueUnshift(tab, o.item || { text: text, files: queuedFiles || [] });
    return;
  }
  // 下面有一个 await，这期间再按一次回车会重入 send()（输入框还没清空，
  // 文字一样，于是同一条消息被发两次）。用一个只管重入的标记挡住。
  tab.sending = true;

  // 刚点过「停止」：等停止请求真正送达后端再发下一条。否则请求赛跑，
  // 新消息先到时后端还看不到停止标记，直接回「上一条还在回答」。
  if (tab.stopPromise) {
    try { await tab.stopPromise; } catch (e) { /* 忽略 */ }
    tab.stopPromise = null;
  }

  // 出队：用条目自带的附件。**不动输入框和共享附件区** —— 那时用户可能正在
  // 为别的会话打草稿，清掉就是把人的字吃了。
  const files = fromQueue ? (queuedFiles || []) : S.attachments.slice();
  if (!fromQueue) {
    S.attachments = [];
    renderAttachments();
    if (ip) { ip.value = ""; ip.style.height = "auto"; }
  }

  // 拆分口径在 00-core.js（任务台发送时用的是同一个函数）
  const { paths, dirs, snippets, images } = splitAttachments(files);
  // 存住这条气泡：后端回 busy 时它并**没有**进会话，收尾要把它摘掉
  // （见 finally 里的 h.busyError 分支），否则界面上凭空多一条用户消息。
  const userBubble = addUserTo(tab, text, files.map(attachLabel));
  const h = addBotTo(tab);

  const controller = new AbortController();
  tab.controller = controller;
  setBtnRunning(true, tab);
  hiddenAborted = false;      // 每次发送复位，免得被上一轮的熄屏标记串到这一轮

  let gotAny = false;
  try {
    const resp = await fetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Authorization": "Bearer " + S.token },
      // 带上 sid：后端按它决定写进哪个会话。不带就只能写全局 active，
      // 多标签页会互相覆盖。
      // 带上 ws：两个工作区并行时，后端据此把工具调用、日志、会话文件
      // 都落到**这个标签所属**的工作区，而不是页面上高亮的那棵。
      body: JSON.stringify({ sid: tab.sid, ws: ws,
                            message: text, attachments: paths,
                            dirs, snippets, images,
                            // 智能体（会话级）：后端据此决定流程档位、工具
                            // 白名单、系统提示词，并把它写回会话文件。
                            // 设计文档也由它决定（看流程里有没有改文档那一步）。
                            agent: currentAgent() }),
      signal: controller.signal,
    });

    if (resp.status === 401) { logout("登录已失效"); return; }
    if (!resp.ok || !resp.body) {
      const t = await resp.text().catch(() => "");
      throw new Error(t || ("HTTP " + resp.status));
    }

    // 请求已经落地 = 后端把这条消息 append 进会话了，会话名随之变成它的
    // 截断（见 agent_llm 的 _auto_title）。这里顺手把新名字拉回来：不拉的话
    // 标签栏要等刷新页面才变，而任务台左栏早就变了，同一个会话两个名字。
    refreshTabTitle(tab);

    await readSSE(resp.body, (obj) => {
      gotAny = true;
      handleEvent(h, obj);
    }, () => { h.finished = true; });
    // 流提前结束（服务被重启、代理掐断、网络抖动）时，readSSE 会安静 break，
    // 这时回复只有半截，界面上却看不出任何异常，用户只会觉得「说到一半没了」。
    // 服务端正常收尾一定发 data: [DONE]，没等到就明确标一下。
    if (!h.finished && !h.error) {
      chatNote(h, "（连接提前断开，上面的内容可能不完整；刷新页面可查看完整结果）");
    }
  } catch (err) {
    if (err.name === "AbortError") {
      // 熄屏中断和用户点「停止」都会走到这里，但含义完全不同：
      // 前者后端还在跑，只是我们收不到事件了，别写成「已停止」误导人。
      if (hiddenAborted) {
        chatNote(h, "（熄屏导致连接中断，后端仍在继续处理；刷新页面可查看完整结果）");
      } else {
        // 用户点停止：并进末尾那段正文（没有正文才另起一段）
        const st = chatSt(h);
        const tail = segTailText(st);
        if (tail) tail.text = (tail.text ? tail.text + "\n\n" : "") + "（已停止）";
        else st.segs.push({ kind: "text", text: "(已停止)" });
        h.segOpen = true;
        chatPaint(h);
      }
    } else {
      addErrorTo(tab, "请求失败：" + (err.message || err));
    }
  } finally {
    // 兜底：不管这一轮怎么结束，思考块都必须归位、标题都不许停在「思考中…」。
    // handleEvent 那条判据只管「收到了事件」的情况；这三条路它一条都覆盖不到：
    //   ① 一个事件都没来（连上就被掐、后端 502）；
    //   ② 流提前断开 —— 上面那支把提示写进 b.innerHTML 而**没回写 h.text**，
    //      于是 thinkLive 里 `!(h.text||"").trim()` 判不出「已经结束」，
    //      这正是「字都四万多字了还显示思考中」的成因；
    //   ③ 熄屏 / 用户点停止走 AbortError。
    // finishThinking 自带 `if (h.thinkDone) return`，重复调用无副作用。
    finishThinking(h);

    // 后端回 busy = 这条消息根本没进会话（没 append 进历史），文字别跟着丢。
    // 输入框已经被清空过，所以只在「用户没打新内容」时还原，避免覆盖。
    // 出队的条目放回队首：那一下后端还报 running（刚好收尾），下一拍泵会重试。
    if (h.busyError) {
      // 这条消息根本没进会话：把刚画的那条用户气泡摘掉，只留「文字回输入框」
      // 和上面那行错误。留着它就是一条历史里不存在的幽灵用户行 —— 用户看着
      // 输入框里还有字再按一次（那次会作为插话进历史），界面上就是上下两条
      // 一模一样的气泡，而历史里只有一条。
      // `_reused` 是相邻重复守卫复用了一条已有行，那条不能摘。
      if (userBubble && !userBubble._reused) {
        const ur = userBubble.closest ? userBubble.closest(".row") : null;
        if (ur) ur.remove();
      }
      if (fromQueue) {
        queueUnshift(tab, o.item || { text: text, files: files });
      } else {
        if (ip && !ip.value.trim()) {
          ip.value = text;
          ip.style.height = "auto";
          ip.style.height = Math.min(ip.scrollHeight, 190) + "px";
        }
        if (files.length && !S.attachments.length) {
          S.attachments = files;
          renderAttachments();
        }
      }
    }

    // 收尾时把还在防抖里的那次重绘立刻定稿，别让用户盯着半张表格
    chatFlush(h);
    // 收尾必须显式带上 tab：发送途中用户可能切到了别的标签，
    // 不带 tab 的话 setBtnRunning 会去改「当前」那个标签 ——
    // 把别人正在跑的「停止」按钮刷成「发送」，而发起者自己的
    // running 标志却永远停在 true，切回去就再也没法发送。
    if (tab.controller === controller) tab.controller = null;
    tab.sending = false;
    setBtnRunning(false, tab);
    // 这一轮到此为止：还没作答的选择题卡片收回（再点也送不回那一轮）
    expireAsks(tab);

    // 会话也要进任务历史。以前只有终端（90-tools.js）和上传下载（35-task.js）
    // 上报，于是「跑过的会话」在任务面板里**完全不存在**：
    // 「现在在跑」只收 running 的标签，一轮结束它就从面板上消失了，
    // 「最近运行过」里也没有 —— 用户会以为会话没跑过。
    try {
      if (typeof reportTask === "function" && !h.busyError && (gotAny || h.text)) {
        const t1 = Date.now();
        const t0 = tab.runT0 || t1;
        reportTask({
          id: "chat-" + (tab.sid || tab.key) + "-" + t0,
          kind: "chat",
          // 光写"会话 2"几张卡片长得一样，带上前 40 个字才认得出是哪一轮
          name: (tab.title || "会话") + (text ? " · " + text.slice(0, 40) : ""),
          cwd: "",
          ws: tab.ws || S.workspace || "",
          state: h.busyError ? "err" : "ok",
          startedAt: t0,
          endedAt: t1,
          ms: t1 - t0,
          tail: String(h.text || "（没有返回内容）").slice(-2000),
        });
      }
    } catch (e) { /* 记历史失败不影响会话本身 */ }

    scrollToBottom();
    // 这一轮完了：队列里还有就接着发下一条（见「发送排队」）。
    // 交给常驻泵而不是就地 drain：这次收尾可能正是「后台会话」的一轮，
    // 就地 drain 会把消息硬塞进此刻共享的输入框里。
    queueKick();
  }

  if (!gotAny) {
    const st = h.st;
    const painted = st && st.segs.some((s) => s.kind === "text" && String(s.text || "").trim());
    if (!painted) chatNote(h, "(没有返回内容)");
  }
}

// 逐块解析 SSE
async function readSSE(body, onEvent, onDone) {
  const reader = body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buf = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    // SSE 以空行分隔事件。
    // 用游标扫、循环结束只 slice 一次：以前是每解析完一个事件就 slice 一遍，
    // 一个 64KB 的块里能塞近千个事件，等于把剩下的缓冲反复复制上千遍。
    // 终端跑一次大输出时，光这一项就能把主线程按住好几百毫秒。
    let start = 0;
    let idx;
    // 一批 = 一次 read 拿到的东西。事件数就是积压程度：页面被遮挡节流那段时间里
    // 数据照收（fetch 在网络线程上跑，不吃主线程），恢复后从一个块里连滚上千个
    // 事件，主线程被按住不放 —— 这才是「卡几十秒」的来源，不是渲染慢。
    let evN = 0, evMs = 0, evMax = 0;
    while ((idx = buf.indexOf("\n\n", start)) >= 0) {
      const chunk = buf.slice(start, idx);
      start = idx + 2;
      for (const line of chunk.split("\n")) {
        const s = line.trim();
        if (!s.startsWith("data:")) continue;
        const payload = s.slice(5).trim();
        if (payload === "[DONE]") { if (onDone) onDone(); continue; }
        let obj;
        try { obj = JSON.parse(payload); } catch (e) { continue; }
        const t0 = _nowP();
        onEvent(obj);
        const dt = _nowP() - t0;
        evN++;
        evMs += dt;
        if (dt > evMax) evMax = dt;
      }
    }
    if (start) buf = buf.slice(start);   // 只在这一轮结束后一次性挪掉已消费的部分
    if (evN >= 50 || evMs >= 300) {
      rtScroll("scroll.task", "SSE 一批积压", {
        path: "sse", n: evN, ms: Math.round(evMs), max: Math.round(evMax),
        bytes: value.byteLength, left: buf.length,
      });
    }
  }
}


/**
 * worker 回包写完 DOM 之后补一次贴底。
 *
 * 为什么必须有：`mdAsync`（01-md-core.js）把 markdown 丢给 worker 算，真正的
 * `innerHTML` 落在那条异步回调里 —— 而段引擎收尾补的只有两帧
 * （02-segs-paint.js 的 `pinBottom(log, true)`），两帧远早于 worker 回包。
 * 于是这一行的最终高度是在"没人接管"的时候长出来的：视口停在离底约一行，
 * 最后一行正文被裁在下面。表 / 代码块一进来（一次长高上百像素）就稳定复现。
 *
 * 判据只有一个：`autoScroll` 开着就跟（就是 25-tabs.js 的 scroll 监听看的那个
 * 「用户有没有上翻」开关）。**不能拿回包之后的 gap 判断「用户是不是翻走了」** ——
 * 回包本身就把这一行撑高 300~800px，刷新后 20 条历史几乎同时回包，gap 立刻越过
 * 半屏，于是每一条都被误判成「用户自己翻上去」，一次都不贴：内容往下长、视口不动，
 * 表现就是「刷新后自动往上滚，钉不住底」。那条半屏保险只在 `content-visibility: auto`
 * 把屏外行钉成 96px 估高的年代成立；改成 `visible`（style.css 的 `.sess-panel > .row`）
 * 之后，回包撑高的幅度是真实的，保险的前提就没了。
 *
 * 剩下的 `gap <= 2` 只省一次 rAF 和一次强制布局，不改变行为。
 * node 不在当前面板里（后台标签回包 / 已被重铺换掉）什么都不做。
 */
function pinAfterRender(node) {
  const t = curTab();
  if (!t || !t.box || !node || !node.isConnected) return;
  if (!t.box.contains(node)) return;       // 不是这个会话的行
  if (t.autoScroll === false) return;      // 用户上翻过：不抢他的位置
  const b = t.box;
  const gap = b.scrollHeight - b.scrollTop - b.clientHeight;
  if (gap <= 2) return;                    // 已经在底上，没必要再排一帧
  scrollToBottomTo(t);
}

/**
 * 把一段正文按 Markdown 写进节点（缓存账本 + worker 渲染）。
 *
 * 和任务台的 `dtMdInto` 同一套口径：`_mdSrc` 挡住「这段文字没变」，
 * `_mdHtml` 挡住「算出来跟现在挂着的一样」。主界面以前只有逐字流那一条路
 * （`renderBubble` 带 90ms 防抖），补画 / 重铺走的是每次 `mdToHtml` 全量重算 ——
 * 1.5 秒一拍，一段三万字的正文就是每拍一次整篇正则。
 */
function chatMdInto(node, raw) {
  if (!node) return;
  const src = String(raw || "");
  if (node._mdSrc === src) return;
  node._mdSrc = src;
  const mySeq = node._mdSeq = (node._mdSeq || 0) + 1;
  mdAsync(node, src, (html, clean) => {
    if (!node.isConnected) return;       // 节点被重铺换掉了
    if (node._mdSeq !== mySeq) return;   // 期间又画过更新的版本
    const text = String(clean == null ? src : clean);
    const out = text ? (html || "…") : "";
    if (node._mdHtml === out) return;
    node._mdHtml = out;
    node.innerHTML = out;
    // 生成途中也能点路径：不用等这一轮结束、重铺历史之后才行
    if (text && typeof linkify === "function") linkify(node);
    pinAfterRender(node);   // 回包这一下才真正长高，见函数注释
  });
}

// 聊天气泡支持 Markdown（标题/列表/表格/代码块/加粗…）。
// 流式时每来一个 delta 就整体重解析一次 Markdown 太浪费，而且会看到
// 半截的表格语法跳来跳去，所以流式期间做 90ms 防抖，收尾时立即定稿。
//
// 解析本身（sanitizeText + mdToHtml，纯正则）交给 worker，主线程只做最后那次
// innerHTML —— 见 01-md-core.js 的 mdAsync。以前这两步都在主线程：回答到一万
// 字时每秒几十个 delta 就是几 MB 的正则扫描，表现是"一边生成一边滚，卡得划
// 不动"。防抖仍要有，它挡的是另一件事：半截的表格语法跳来跳去。
function renderBubble(b, text, final) {
  // 源没变就别再排一次渲染：引擎每拍会对每一段都调一次 mdInto，
  // 缓存全靠这一条兜住（不然同一个界面每拍把每段 markdown 重跑一遍）。
  if (b._mdSrc === text && !b._mdTimer) return;
  clearTimeout(b._mdTimer);
  const paint = () => {
    // 版本号：worker 的结果是异步回来的，晚到的那份不能盖掉后画的版本
    //（reset_text / 收尾会同步写一次，见 chatResetText 与 chatFlush）
    const mySeq = b._mdSeq = (b._mdSeq || 0) + 1;
    mdAsync(b, text, (html) => {
      if (!b.isConnected) return;        // 气泡已被重铺换掉
      if (b._mdSeq !== mySeq) return;    // 期间又画过更新的版本
      // mdToHtml 内部已做 HTML 转义，不会引入注入
      b.innerHTML = html || "";
      // 缓存键记**原文**：sanitizeText 是确定的，原文一样结果就一样；
      // `_mdHtml` 一起记，chatMdInto 那条路才不会以为「没画过」再画一遍
      b._mdSrc = text;
      b._mdHtml = html || "";
      pinAfterRender(b);   // 同 chatMdInto：worker 回包之后补一次贴底
    });
  };
  if (final) { paint(); return; }
  b._mdTimer = setTimeout(paint, 90);
}

function handleEvent(h, obj) {
  // 除了「纯 reasoning 增量」，任何事件都意味着"思考已经结束"，标题要切回来。
  // 只认 delta 不够：模型可能思考完直接调工具，一个字都不吐。
  //
  // 这里以前是**白名单**（只列 delta / trace / stage / stage_done / reset_text /
  // ask / error），而 stats、tool、todo、handoff、inbox、busy 全不在里面。
  // 一轮里只要最后来的是这几条中的任意一条（或被限流打断、后端没发 error、
  // 流提前断开），thinkDone 就永远停在 false，那块「思考中…」会一直钉在
  // #thinkDock 停靠位里不走 —— 界面底部并列着好几条，就是历轮这么攒下来的。
  // 白名单注定继续漏，反过来只认「纯 reasoning」才是闭合的。
  const pureThink = obj.reasoning !== undefined
    && obj.delta === undefined && !obj.trace && !obj.stage && !obj.stage_done
    && obj.reset_text === undefined && !obj.ask && !obj.error;
  if (!pureThink) finishThinking(h);
  if (obj.delta !== undefined) {
    // 只往段模型里追加，怎么铺交给引擎（末尾那段走 90ms 防抖，见 chatSegMd）
    chatDelta(h, obj.delta);
  }
  // 模型的思考增量：单独一块，永远在气泡最上面
  if (obj.reasoning) {
    appendThinking(h, obj.reasoning);
    // 这里**不滚**。思考期间这块被 thinkDockApply 搬到 #thinkDock（钉在输入框
    // 上方），消息区的内容高度根本不增长 —— 滚一脚没有任何理由，唯一效果是把
    // 用户的视口拽回底部。以前每来一包 reasoning 就 scrollToBottom() 一次，
    // 配合 setBoxTop 不停续期的 400ms 程序时间窗，用户的滚动被反复抹掉，
    // 观感就是"思考中很难往上滚"。
  }
  // 交付前的同步核对：后端在进核对之前发一条 busy，真事件一到就撤
  // （见 setBusyHint）。撤的点选 reset_text / stats / error 这几个"这一轮有
  // 了真结果"的事件 —— 核对跑完必然至少来其中一条，不会挂在屏幕上不走。
  if (obj.busy && obj.busy.text) setBusyHint(h, obj.busy.text);
  else if (obj.reset_text !== undefined || obj.stats || obj.error) clearBusyHint(h);
  // 流程阶段（评审 / 执行 / 校验 / 交付）：主界面不画进度条（那是任务台的活），
  // 但**打回**必须让用户看见 —— 否则他只看到气泡被清空又重写，以为卡住了。
  if (obj.stage && obj.stage.back) {
    addNotice(h, "交付核对没过，打回重跑（第 " + obj.stage.back + " 次）");
  }
  // 配置了 stages 的智能体：每步开始 / 每步结论各成一段（和任务台走同一条
  // 渲染路径）。内核阶段（评审/执行）后端在流程模式下已经滤掉了。
  if (obj.stage && obj.stage.total) chatStage(h, obj.stage);
  if (obj.stage_done) chatStageDone(h, obj.stage_done);

  // 后端的工具轨迹事件：还原成工具行，不要当正文。
  // 段挂在 h 上（每个标签各一份），所以后台标签的轨迹也写进它自己的容器，
  // 不再像以前那样要显式指定 h.tab 绕开 msgBox 这个"当前标签"代理。
  if (obj.trace) chatTrace(h, obj.trace);
  if (obj.reset_text !== undefined) chatResetText(h, obj.reset_text);
  // 工具行也走段模型：call 建一段，args / result 回填到同一个 id 那一段
  if (obj.tool) chatTool(h, obj.tool.id, obj.tool.name);
  if (obj.tool_args) chatToolArgs(h, obj.tool_args.id, obj.tool_args.args);
  if (obj.tool_result) {
    chatToolResult(h, obj.tool_result.id, obj.tool_result.ok,
                   obj.tool_result.summary, obj.tool_result.detail);
    // AI 刚写完文件：立刻问一次磁盘，别等 2 秒的轮询。写文件不走编辑器保存，
    // 这是编辑器能拿到的最及时的"该刷新了"的信号（按 mtime 判，没变就不动）。
    if (typeof editorWatchTick === "function") editorWatchTick();
  }
  // ask_user 的选项卡片：在工具还没返回时推过来，点了才让那一轮继续往下跑
  // 中途插话被这一轮吸收了：在气泡里留一行，让用户确认「我说的没白说」
  if (obj.inbox && obj.inbox.text) {
    addNotice(h, "已插入当前轮：" + obj.inbox.text);
  }
  // SSE 只写到**发起这条请求的那个 wfile**（见 web_agent 的 _sse_send 注释），
  // 所以这张卡天然属于 h.tab，不需要问来源。
  //
  // 但 emit 那一侧可能漏带 ws（后端补字段的改动落盘了、进程没重启时就是这样），
  // 那样卡片标题会退化成「未知空间询问」。既然归属由 h.tab 已经确定，就用它补上
  // —— 标错来源比不标更误导，而这里的来源是确定知道的。
  // 人工作业卡片：AI 派给人工做的事。它**不属于某一轮**（那一轮早就结束了
  // 也照样有效），点「完成」后端会自动续跑一轮 —— 这就是「人做完 AI 接着跑」。
  if (obj.handoff) renderHandoff(h, obj.handoff);
  if (obj.ask) {
    const at = (h && h.tab) || null;
    const a = obj.ask;
    // 进入即留痕：这是「事件到底有没有送到主窗口」的唯一分界点。
    // 排查时先搜 ask.sse —— 一条都没有说明 obj.ask 这分支压根没走到（流断了 /
    // 别的窗口接走了 / 后端 emit 到了别处）；有 ask.sse 却没有卡片，问题才在
    // 下面的归属判断或 renderAsk 的早退（那两边各有 ask.skip 留痕）。
    // 为什么带 tabWs：归属对不上是最常见的静默吞卡，两个 ws 并排才看得出。
    rtLog("ask.sse", "收到", {
      id: String(a.id || "").slice(0, 6),
      ws: (a.ws === undefined) ? "(undefined)" : String(a.ws),
      sid: (a.sid === undefined) ? "(undefined)" : String(a.sid),
      opts: (a.options || []).length,
      tabWs: (at && at.ws) || "",
      tabSid: (at && at.sid) || "",
    });
    // 归属：后端送的是 `str(ws or "")`（见 agent_actions 的 emit 构造），
    // **ctx 里没有工作区时下发的是空串**，不是省略这个字段。
    //
    // 以前这里用 `=== undefined` 判"有没有带归属"，空串会整个漏过去：紧接着的
    // `activeNorm("") !== activeNorm(at.ws)` 恒成立 → 卡片被静默丢在这里，而后端
    // `_ask_wait` 照样阻塞 600 秒。界面上只剩「生成中」，用户以为卡死了。
    // 空串和 undefined 一样当成"不知道"，用 h.tab.ws 兜 —— 那份是发送时绑定的，
    // 来源确定（理由同下面 handoff 那段注释）。
    if (at && at.ws && !a.ws) a.ws = at.ws;
    if (at && at.ws && a.ws && activeNorm(a.ws) !== activeNorm(at.ws)) {
      // 对不上就是后端把别的会话的题推过来了：不画，别在 A 的窗口里摆 B 的题
      askSkip("ws-mismatch", a, { tabWs: at.ws });
    } else {
      renderAsk(h, a);
    }
  }
  if (obj.stats) addStatRow(h, obj.stats);
  // 待办要进**发起这次请求的那个标签**的常驻面板：用户可能已经切走了，
  // 写 curTab() 会把 A 的清单画到 B 头上。h.tab 是发送时绑定的（见 send）。
  if (obj.todo) renderTodo((h && h.tab) || curTab(), obj.todo.items);
  if (obj.compact) {
    // 后端 info 里给的是 before_tokens / after_tokens（都是估算值），
    // 以前这里读 saved_tokens —— 那个字段根本不存在，所以「省下约 N tokens」
    // 从来没显示过，只剩干巴巴的「上下文已压缩」。
    let saved = 0;
    if (obj.compact.before_tokens && obj.compact.after_tokens) {
      saved = Math.max(0, obj.compact.before_tokens - obj.compact.after_tokens);
    } else if (obj.compact.compact_saved) {
      saved = obj.compact.compact_saved;
    }
    addNotice(h, "上下文已压缩" + (saved ? "，省下约 " + fmtNum(saved) + " tokens" : ""));
  }
  if (obj.notice) addNotice(h, obj.notice);
  if (obj.usage) refreshUsage(obj.usage);
  if (obj.error) {
    h.error = true;
    // busy：后端压根没接收这条消息（没进会话），send() 收尾时要把文字还给输入框，
    // 否则用户得重新打一遍 —— 截图里那次就是这样丢的。
    if (obj.busy) h.busyError = true;
    // 错误文案并进末尾那段正文：只改 DOM 不行 —— 收尾的 chatFlush 会按段模型
    // 再定稿一次，把那句「错误：…」抹掉（以前就丢过，用户只看到半截正文，
    // 以为是自己看错）。现在上游中断会先出一张「已中断」卡片、再报错，更不能丢。
    chatError(h, obj.error);
  }
  // 作业卡钉在消息区末尾：这条事件可能刚往 box 里加过行（正文段 / 工具行 /
  // 统计行都直接 append），加完把还在待办的卡挪回末尾，别让它被新内容压过去。
  handoffRestick(h);
}

function refreshUsage(u) {
  if (!u) return;
  S.usage = u;
  const pct = u.context_tokens ? Math.min(100, Math.round((u.estimated_tokens || 0) / u.context_tokens * 100)) : 0;
  // 压缩按钮在任务台发送条上排（主界面那场 DOM 已经删了），百分比是「当前会话」的
  const el = document.getElementById("dtCompact");
  if (!el) return;
  el.textContent = "压缩 " + pct + "%";
  el.title = [
    "当前上下文约 " + fmtNum(u.estimated_tokens) + " tokens",
    "窗口上限：" + fmtNum(u.context_tokens) + " tokens（" + humanSize(u.context_tokens) + "）" +
      (u.model ? " · " + u.model : ""),
    "消息条数：" + u.messages,
    u.total_tokens
      ? "本会话累计：" + fmtNum(u.total_tokens) + " tokens（缓存命中 " + fmtNum(u.total_cache_hit) + "）· " + fmtMs(u.total_elapsed_ms)
      : "",
    u.compact_count
      ? "已压缩 " + u.compact_count + " 次，累计省下约 " + fmtNum(u.compact_saved) + " tokens"
      : "尚未压缩",
    // 输出上限也放进 tooltip：它决定长回答会不会被切成半句，
    // 出问题时第一眼要看的就是这个数（不是窗口大小）。
    u.max_output ? "单次输出上限：" + fmtNum(u.max_output) + " tokens" : "",
    "右键点击可修改窗口 / 输出上限",
  ].filter(Boolean).join("\n");
  el.classList.toggle("on", pct >= 80);
}

/**
 * 压缩会话上下文。
 *
 * sid / ws 由调用方给（任务台的压缩按钮传本窗口正在看的会话），不传则退到
 * 当前标签页 —— 压缩必须落在**用户看着的那个会话**上，否则后端压的是全局
 * active 会话，可能是另一个窗口正在跑的那条。
 */
async function doCompact(sid, ws) {
  const t = curTab();
  sid = sid || (t ? t.sid : "");
  ws = ws || (t ? t.ws : (S.workspace || ""));
  const btn = document.getElementById("dtCompact");
  const oldText = btn ? btn.textContent : "";
  // 压缩要等一次模型摘要，几十秒很正常：禁用按钮并写明状态，
  // 否则用户会以为没点上，再点一次 = 再烧一次摘要 token。
  if (btn) { btn.disabled = true; btn.textContent = "压缩中…"; }
  try {
    // 带 sid：否则后端压缩的是全局 active 会话，可能是另一个标签页的
    // 带 ws：两个工作区并行时，压缩要落到**这个标签所属**的那个 .ai
    // timeout：压缩接口是**同步**等模型摘要（后端 _compact → maybe_compact），
    // 历史长时摘要最多分 12 块、一块就是一次上游请求，几十秒到几分钟都可能。
    // 默认 15s 的 api 超时必然先 abort —— 界面报「请求超时（15s）」，
    // 后端其实还在压、压完照样写回历史，用户重试就是白烧一遍 token。
    const r = await api("/api/session/compact", { sid, ws },
                        { ws, timeout: 600000 });
    if (r.compacted) {
      toast("已压缩");
      // 压缩之后历史被重写过，任务台的 #bdChat 要重新铺一遍。
      // 用 dtLoadHistory 而不是 reloadBoardChat：带着刚压的 sid/ws 回来核对，
      // 这期间用户切走也不会把别人的正文画到这个窗口里。
      if (typeof dtLoadHistory === "function") dtLoadHistory(sid, ws);
      else reloadBoardChat(t);
      refreshUsage(r.usage);
    } else {
      toast(r.message || "没有可压缩的内容");
      refreshUsage(r.usage);
    }
  } catch (e) { toast("压缩失败：" + e.message, true); }
  finally {
    if (btn) {
      btn.disabled = false;
      // 成功/失败都已经有 refreshUsage 写回百分比了，只有还停在
      // 「压缩中…」时才需要还原（异常路径可能一个字都没刷过）
      if (btn.textContent === "压缩中…") btn.textContent = oldText;
    }
  }
}

// ---------------------------------------------------------------------------
// 智能体（模式）
// ---------------------------------------------------------------------------
// 清单来自后端 `src/modes/*.json`（GET /api/modes）：前端不认识任何具体模式名，
// 加一个模式 = 往那个目录丢一个 json，刷新页面就多一个按钮。
//
// 选择是**会话级**的：存在 tab.agent 里，发送时带给后端，后端再写进会话文件
// （sessions/<sid>.json 的 agent 字段）。所以切标签各用各的、刷新回来还是
// 原来那个。切模式时顺手把「设计」勾选拨到这个模式的默认值 —— 勾选本身仍然
// 是消息级开关，用户可以再手改，只影响下一条消息。
function modeById(id) {
  return (S.agents || []).find((m) => m.id === id) || null;
}

function modeDefault() {
  const m = modeById(S.agentDefault) || (S.agents || [])[0];
  return m ? m.id : "";
}

// 当前标签用哪个模式；没选过（老会话 / 刚新建）就用默认。
function currentAgent() {
  const t = typeof activeTab === "function" ? activeTab() : null;
  return (t && t.agent) || modeDefault();
}

function renderModeBar() {
  const bar = document.getElementById("modeBar");
  if (!bar) return;
  // 清单没变就只同步高亮，不重建 DOM。
  // 切回窗口时后台会补拉一次清单（见 loadAgents 下面那段），每次都重建会让
  // 按钮闪一下、还会打断正悬停 / 刚聚焦的那个按钮 —— 而绝大多数补拉的结果
  // 跟原来一模一样，重建纯属白干。
  const ids = (S.agents || []).map((m) => m.id).join(",");
  if (bar.dataset.ids === ids && bar.children.length) {
    syncModeBar();
    return;
  }
  bar.dataset.ids = ids;
  bar.innerHTML = "";
  for (const m of S.agents || []) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "modebtn";
    b.dataset.id = m.id;
    // 多步流程的智能体把步骤数和顺序写在悬停提示里：不点下去也能看出
    // "这个助手会先摸边界再动手"，而不是发起之后才发现要等三步。
    const steps = Array.isArray(m.stages) && m.stages.length
      ? "\n流程：" + m.stages.map((s, i) => (i + 1) + ". " + (s.name || s.id)).join(" → ")
      : "";
    b.title = (m.desc || m.name) + steps + "\n对应文件：src/modes/" + m.id + ".json";
    if (m.icon) {
      const i = document.createElement("span");
      i.className = "mi";
      i.textContent = m.icon;
      b.appendChild(i);
    }
    const label = document.createElement("span");
    label.textContent = m.name;
    b.appendChild(label);
    b.addEventListener("click", () => setAgent(m.id));
    bar.appendChild(b);
  }
  syncModeBar();
}

function syncModeBar() {
  const bar = document.getElementById("modeBar");
  if (!bar) return;
  const cur = currentAgent();
  for (const b of bar.children) b.classList.toggle("on", b.dataset.id === cur);
}

// 切模式：只动当前会话，不新建、不清历史。
function setAgent(id) {
  const t = typeof activeTab === "function" ? activeTab() : null;
  if (!t) return;
  t.agent = id;
  syncModeBar();
  // 不在这里单独发请求落盘：下一轮发送时带上 agent，后端会写回会话文件。
  // 切一下模式就写盘的话，多标签并行时容易和别人的保存互相覆盖。
}

async function loadAgents(soft) {
  try {
    const r = await api("/api/modes");
    S.agents = (r && r.modes) || [];
    S.agentDefault = (r && r.default) || "";
  } catch (e) {
    // 拿不到就当没有模式：发送时不带 agent，后端用会话里存的 / 默认模式。
    //
    // soft=true 是后台补拉（切回窗口时触发）。这条路上**不能清空**：已经有了
    // 的按钮会被抹成空栏，用户看到的是"模式全没了"，比不更新更坏；网络抖一下、
    // token 过期一次都会走到这里。保留旧清单，等下次焦点变化再试。
    if (soft) return;
    S.agents = [];
    S.agentDefault = "";
  }
  renderModeBar();
}

// 往 src/modes/ 加一个 json 后，为什么按钮不出现、非得 F5：
// 后端是好的（agent_modes._reload_if_changed 每次请求都按目录指纹重扫，
// 改完连重启都不用），缺的只是**前端只在 enterApp 里拉一次**（10-login.js:155）。
// 页面生命周期里没有任何重拉时机，所以已开着的页面永远看不见新按钮。
//
// 这里补一个轻量补拉：切回窗口 / 标签页时再来一次。代价是一次几 KB 的
// GET /api/modes，且只在"可见 + 去抖到期"时才发。
(() => {
  if (typeof loadAgents !== "function") return;
  const MIN_GAP = 15000;   // 两次补拉的最小间隔
  let lastAt = 0;
  let pend = 0;
  const pull = () => {
    // 未登录 / 页面在后台时不打：那时 /api/modes 会 401 或者拉了也用不上。
    if (document.hidden || !S.token) return;
    const now = Date.now();
    if (now - lastAt < MIN_GAP) return;
    lastAt = now;
    loadAgents(true);
  };
  // 切标签页回来时 focus 和 visibilitychange 会一起到，合并成一次。
  const later = () => {
    if (pend) return;
    pend = setTimeout(() => { pend = 0; pull(); }, 300);
  };
  window.addEventListener("focus", later);
  document.addEventListener("visibilitychange", later);
})();

// 「新会话」勾选框：勾上后点发送 = 先建会话再发（发完自动取消）。
// 视觉状态和 checked 必须同步 —— 浏览器刷新后可能恢复勾选（bfcache /
// 表单恢复），那时不会触发 change，只绑 change 会让样式和实际状态对不上。
(() => {
  for (const [id, wrapId] of [["newSessChk", "newSessWrap"]]) {
    const chk = $(id);
    const wrap = $(wrapId);
    if (!chk || !wrap) continue;
    // 初始态同步一次：浏览器可能在刷新后恢复勾选（bfcache / 表单恢复），
    // 那时不会触发 change，只绑 change 会让视觉和实际状态对不上。
    wrap.classList.toggle("on", chk.checked);
    chk.addEventListener("change", () => wrap.classList.toggle("on", chk.checked));
  }
})();

/**
 * 本地留痕：把这个工作区 `.ai` 下都留了什么列出来，点一行就在资源管理器里定位。
 *
 * 为什么只给"看"不给"删"：会话删除是 `os.remove`，不进回收站、没有备份；
 * 而压缩归档 / 改动记录 / 命令审计**不会**跟着会话一起删。这些事只有让用户
 * 自己看得见、自己去文件夹动手，才不会被一个误点的按钮吞掉。
 */
async function openTraceModal() {
  let data;
  try {
    data = await api("/api/ai/traces");
  } catch (e) {
    toast("读取留痕失败：" + e.message, true);
    return;
  }
  const body = document.createElement("div");
  const head = document.createElement("div");
  head.style.cssText = "font-size:12px;color:var(--muted);line-height:1.7;" +
    "margin-bottom:8px;word-break:break-all;white-space:pre-wrap";
  head.textContent = "工作区：" + (data.workspace || S.workspace || "（未打开）")
    + "\n目录：" + (data.ai_dir || "（还没有 .ai）")
    + "\n这些都不会自动清理；界面不提供删除，要删请直接去文件夹（点一行即可定位）。";
  body.appendChild(head);

  for (const it of (data.items || [])) {
    const row = document.createElement("div");
    row.className = "node";
    row.style.cssText = "display:flex;gap:8px;align-items:baseline;padding:4px 6px;cursor:pointer";
    row.title = it.path + "\n" + it.hint;

    const ico = document.createElement("span");
    ico.textContent = it.is_dir ? "📁" : "📄";
    const nm = document.createElement("span");
    nm.style.cssText = "flex:1;min-width:0;white-space:normal;word-break:break-all";
    nm.textContent = it.label + "   .ai/" + it.rel;
    const sz = document.createElement("span");
    sz.style.cssText = "color:var(--muted);font-size:12px;white-space:nowrap";
    sz.textContent = !it.exists ? "不存在"
      : ((it.files ? it.files + " 个 · " : "") + humanSize(it.bytes) + "B");

    row.appendChild(ico);
    row.appendChild(nm);
    row.appendChild(sz);
    row.addEventListener("click", () => {
      api("/api/fs/reveal", { path: it.path })
        .catch((e) => toast("定位失败：" + e.message, true));
    });
    body.appendChild(row);
  }

  const foot = document.createElement("div");
  const sp = document.createElement("span");
  sp.className = "spacer";
  const open = document.createElement("button");
  open.className = "tbtn";
  open.textContent = "打开 .ai 目录";
  open.addEventListener("click", () => {
    if (!data.ai_dir) { toast("当前没有工作区"); return; }
    api("/api/fs/reveal", { path: data.ai_dir })
      .catch((e) => toast("打开失败：" + e.message, true));
  });
  const close = document.createElement("button");
  close.className = "tbtn";
  close.textContent = "关闭";
  close.addEventListener("click", () => closeModal());
  foot.appendChild(sp);
  foot.appendChild(open);
  foot.appendChild(close);
  openModal("本地留痕", body, foot);
}

$("traceBtn").addEventListener("click", openTraceModal);

// 一个「输入 + 保存」的小行，上下文窗口和输出上限共用（两处一模一样，
// 抄两遍以后改一处忘一处）。返回 input 元素，方便外面聚焦。
function addSetterRow(parent, opt) {
  const wrap = document.createElement("div");
  wrap.style.cssText = "padding:8px 10px;display:flex;flex-direction:column;gap:6px;" +
    "border-top:1px solid var(--line);";

  const label = document.createElement("div");
  label.style.cssText = "font-size:12px;color:var(--fg);font-weight:500;";
  label.textContent = opt.title;
  wrap.appendChild(label);

  const hint = document.createElement("div");
  hint.style.cssText = "font-size:12px;color:var(--muted);line-height:1.5;";
  hint.textContent = opt.cur > 0
    ? "当前：" + fmtNum(opt.cur) + " tokens（" + humanSize(opt.cur) + "）"
    : "当前未设置";
  wrap.appendChild(hint);

  const inp = document.createElement("input");
  inp.type = "text";
  inp.placeholder = opt.placeholder;
  inp.value = opt.cur > 0 ? humanSize(opt.cur) : "";
  inp.style.cssText = "font:inherit;font-size:14px;padding:6px 8px;border-radius:6px;" +
    "border:1px solid var(--line);background:var(--bg);color:var(--fg);width:100%;box-sizing:border-box;";
  wrap.appendChild(inp);

  const tip = document.createElement("div");
  tip.style.cssText = "font-size:11px;color:var(--muted);";
  tip.textContent = opt.tip;
  wrap.appendChild(tip);

  const btn = document.createElement("button");
  btn.textContent = "保存";
  btn.style.cssText = "font:inherit;padding:6px 10px;border-radius:6px;cursor:pointer;" +
    "border:1px solid var(--line);background:var(--accent);color:#fff;";
  btn.addEventListener("click", async () => {
    const v = inp.value.trim();
    // 清空是**合法**操作（= 回落到默认值），所以只有"不能为空"的字段才拦
    if (!v && !opt.allowEmpty) {
      tip.textContent = "不能为空"; tip.style.color = "var(--danger)"; return;
    }
    btn.disabled = true;
    btn.textContent = "保存中…";
    try {
      const r = await api(opt.apiPath, { tokens: v });
      toast(opt.onSaved(r));
      hideCtx();
      // 上下文窗口变了百分比要立刻重算（分母变了）；输出上限变了也要刷，
      // 界面上那个数字是按 usage 回显的。
      refreshUsage(r.usage);
    } catch (e) {
      tip.textContent = "保存失败：" + e.message;
      tip.style.color = "var(--danger)";
      btn.disabled = false;
      btn.textContent = "保存";
    }
  });
  // 回车直接保存：改一个数字还要挪鼠标点按钮太蠢
  inp.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); btn.click(); }
    if (e.key === "Escape") { hideCtx(); }
  });
  wrap.appendChild(btn);
  parent.appendChild(wrap);
  return inp;
}

function openContextMenuPos(x, y) {
  const u = S.usage || {};
  ctx.innerHTML = "";

  const title = document.createElement("div");
  title.className = "title";
  title.textContent = "上下文 / 输出 · " + (u.model || "当前模型");
  ctx.appendChild(title);

  const box = document.createElement("div");
  box.style.cssText = "display:flex;flex-direction:column;";
  ctx.appendChild(box);

  // ① 输入侧：这个模型能吃多少上下文（决定压缩什么时候触发）
  const inp = addSetterRow(box, {
    title: "上下文窗口上限",
    cur: u.context_tokens,
    placeholder: "如 1M / 200K / 128000",
    tip: "支持 M / K 单位，写回 agent_config.json 的 model_context",
    apiPath: "/api/config/context",
    allowEmpty: false,
    onSaved: (r) => "已改为 " + r.human + "（" + fmtNum(r.tokens) + " tokens）",
  });

  // ② 输出侧：单次回复能吐多少（决定长回答会不会被切成半句）
  addSetterRow(box, {
    title: "单次输出上限",
    cur: u.max_output,
    placeholder: "如 8K / 65536，留空 = 默认 65536",
    tip: "超过这个长度回答会被截断（finish_reason=length）；" +
      "写回 model_output，留空 = 回落全局默认。别超过网关允许的上限。",
    apiPath: "/api/config/output",
    allowEmpty: true,          // 留空 = 清除，回落默认
    onSaved: (r) => "输出上限已改为 " + (r.tokens
      ? r.human + "（" + fmtNum(r.tokens) + " tokens）"
      : "默认（" + fmtNum(r.max_output) + " tokens）"),
  });

  ctx.classList.remove("hidden");
  // 先显示再量尺寸，否则 offsetWidth 是 0，贴边计算会失误
  const w = ctx.offsetWidth, h = ctx.offsetHeight;
  const maxX = window.innerWidth - w - 8;
  const maxY = window.innerHeight - h - 8;
  ctx.style.left = Math.max(8, Math.min(x, maxX)) + "px";
  ctx.style.top = Math.max(8, Math.min(y, maxY)) + "px";
  setTimeout(() => { inp.focus(); inp.select(); }, 0);
}

function humanSize(n) {
  n = Number(n) || 0;
  if (n >= 1000000) {
    const v = n / 1000000;
    return (v % 1 === 0 ? v : v.toFixed(1)) + "M";
  }
  if (n >= 1000) {
    const v = n / 1000;
    return (v % 1 === 0 ? v : v.toFixed(1)) + "K";
  }
  return String(n);
}

// ---------------------------------------------------------------------------
// 附件
// ---------------------------------------------------------------------------
// 四类附件：
//   { kind: "file",    path, name }        —— 整个文件，后端按路径读全文
//   { kind: "snippet", path, name, startLine, endLine, text }
//                                          —— 编辑器里选中的一段。文本直接从前端带过去
//                                             （取的是内存里的内容，未保存的改动也在），
//                                             后端只校验路径，不重读磁盘
//   { kind: "dir",     path, name }         —— 目录：**只给路径**，让模型自己用工具按需读
//   { kind: "image",   dataUrl, name }      —— 粘贴的截图，base64 内联进这一轮请求
function addAttachment(path, name) {
  // 独立任务台窗口开着就转过去，否则加在本地（判据见 boardRouteAttach）。
  // 返回 true 表示已经转走，这里不能再加第二份。
  if (typeof boardRouteAttach === "function"
      && boardRouteAttach({ kind: "file", path, name: name || baseName(path) })) return;
  if (S.attachments.some((a) => a.kind === "file" && a.path === path)) {
    toast("已在对话中： " + (name || baseName(path))); return;
  }
  S.attachments.push({ kind: "file", path, name: name || baseName(path) });
  renderAttachments();
  toast("已加入对话：" + (name || baseName(path)));
}

function addDirAttachment(path, name) {
  if (typeof boardRouteAttach === "function"
      && boardRouteAttach({ kind: "dir", path, name: name || baseName(path) })) return;
  if (S.attachments.some((a) => a.kind === "dir" && a.path === path)) {
    toast("已在对话中：" + (name || baseName(path))); return;
  }
  S.attachments.push({ kind: "dir", path, name: name || baseName(path) });
  renderAttachments();
  toast("已加入目录（只传路径）：" + (name || baseName(path)));
}

function addSnippetAttachment(path, name, startLine, endLine, text) {
  if (typeof boardRouteAttach === "function"
      && boardRouteAttach({
        kind: "snippet", path, name: name || baseName(path),
        startLine, endLine, text,
      })) return;
  S.attachments.push({
    kind: "snippet", path, name: name || baseName(path),
    startLine, endLine, text,
  });
  renderAttachments();
  toast(`已加入 ${baseName(path)}:${startLine}-${endLine}`);
}

function addImageAttachment(dataUrl, name) {
  if (typeof boardRouteAttach === "function"
      && boardRouteAttach({ kind: "image", dataUrl, name })) return;
  S.attachments.push({ kind: "image", dataUrl, name });
  renderAttachments();
  toast("已加入图片：" + name);
}

// chip 的名字、渲染、粘贴截图、上传循环都在 00-core.js —— 任务台用的是同一份，
// 两个窗口只差"画进哪个容器"。这里只留主界面这一个容器和它的重画回调。

/** chip 行：内嵌态画进任务台输入框上方的 #dtAttn，老布局退回 #attn。 */
function renderAttachments() {
  if (typeof dtRenderAttn === "function" && document.getElementById("dtAttn")) {
    dtRenderAttn();          // 主界面会话区就是内嵌任务台，两处是同一个 S.attachments
    return;
  }
  paintAttachChips(document.getElementById("attn"), S.attachments, (i) => {
    S.attachments.splice(i, 1);
    renderAttachments();
  });
}

// 粘贴截图（剪贴板取图、canvas 缩放编码）在 00-core.js 的 pasteImageFiles /
// fileToScaledDataUrl，任务台调的是同一个函数。

/** 输入框里 Ctrl+V：剪贴板带图片就吃掉，纯文本照常走浏览器默认行为。 */
function onComposerPaste(e) {
  return pasteImageFiles(e, (dataUrl, name) => addImageAttachment(dataUrl, name));
}

// 同 :2360 那三处：`#input` 已从 index.html 移除，这里对着 null 绑 paste
// 会抛 TypeError，把本文件顶层**后面剩下的所有语句**一起截断（4507 之后
// 还有 chip 拖拽、trace 弹窗、配置面板的初始化）。粘贴截图这条路现在只剩
// 任务台 .dt-composer 在用，它走的是 00-core.js 的 pasteImageFiles。
// 主界面恢复输入区时，把下面这行放进 `if (input) { … }` 里。
// input.addEventListener("paste", onComposerPaste);

// ---------------------------------------------------------------------------
// 把系统文件拖进聊天框
//
// 拦路的问题：浏览器**拿不到**拖进来文件的真实路径（安全边界，Chromium 早把
// File.path 删了，webUtils.getPathForFile 只有 Electron 里有）。所以做不到
// "只是引用一下原文件"，只能上传复制一份到工作区，再从副本路径给模型。
//
// 放哪里：工作区的 .ai/uploads/ 下。理由 —— 这是"发给 AI 看的一次性附件"，
// 不是用户主动要存到项目里的文件；放项目根目录会污染工程，放系统临时目录
// 又会被模型读不到（fs_roots 只认工作区）。
//
// 图片走粘贴那条路（缩放后内联 base64），不走上传：截图动辄几 MB，
// 传上去再让后端读一遍纯属绕远，直接内联进当轮请求更快。
// ---------------------------------------------------------------------------

/** 拖到聊天区域的落点高亮。用计数器是因为 dragleave 会在子元素间反复触发。 */
let CHAT_DRAG_DEPTH = 0;

// 落点 = 当前标签页的聊天容器。**不能写 $("messages")** —— 那个 id 从来不存在，
// 聊天区是每个标签页自己 createElement 出来的（见 curBox()：t.box）。
// 写死 id 的结果是恒返回 null，拖拽高亮的样式永远挂不上去。
function chatDropZone() { return curBox(); }

/** 拖拽高亮。加在整个会话面板上（和 bindChatDrop 的落点范围一致），
 *  否则拖到输入框上方时"接得住却没有任何反馈"。 */
function chatDragHint(on) {
  const z = $("chatPanel") || chatDropZone();
  if (!z) return;
  z.classList.toggle("drop-into", !!on);
}

/** 从 DataTransfer 里收集文件（含目录展开后的一层文件）。 */
async function collectDropFiles(dt) {
  const out = [];
  const items = dt.items ? Array.from(dt.items) : [];
  const entries = items
    .map((it) => (it.kind === "file" && it.webkitGetAsEntry ? it.webkitGetAsEntry() : null))
    .filter(Boolean);

  if (entries.length) {
    // 有 entry 就优先用它：目录能递归，普通文件也一样取
    for (const en of entries) {
      await collectFromEntry(en, out, 0);
    }
  } else if (dt.files) {
    for (const f of Array.from(dt.files)) out.push(f);
  }
  return out;
}

/** 目录最多往下走 4 层，防止有人拖进来一个超大目录把浏览器卡死。 */
async function collectFromEntry(entry, out, depth) {
  if (!entry) return;
  if (entry.isFile) {
    try {
      const f = await entryFile(entry);
      if (f) out.push(f);
    } catch (e) {}
    return;
  }
  if (entry.isDirectory && depth < 4) {
    const reader = entry.createReader();
    // readEntries 一次只返回一批（Chrome 是 100 条），得反复读直到空
    while (true) {
      const batch = await new Promise((res) => {
        reader.readEntries((list) => res(list || []), () => res([]));
      });
      if (!batch.length) break;
      for (const en of batch) await collectFromEntry(en, out, depth + 1);
    }
  }
}

/** 从文件树拖过来的（内部拖拽）：dataTransfer 里只有 text/plain 路径，没有 File 对象。
 *  这条路不需要上传——文件本来就在工作区里，直接把路径挂成附件更省事（不占磁盘、不改内容）。
 *
 *  坑：30-chat.js 比 40-tree.js 先加载，而 TREE_DRAG 是 40-tree 里的顶层 `let`。
 *  对「已声明但未初始化」的 let，typeof 会抛 ReferenceError（TDZ），
 *  不是返回 "undefined"（那只对完全没声明过的名字成立）。所以必须包 try。*/
function treeDragItem(dt) {
  if (!dt) return null;
  try {
    if (TREE_DRAG && TREE_DRAG.path) return TREE_DRAG;
  } catch (e) { /* TDZ 或未定义，忽略 */ }
  try {
    const p = dt.getData("text/plain");
    // 系统文件拖进来时 text/plain 是空的；只有内部拖拽才有路径。
    // 但编辑器里拖一段选中的文字也是 text/plain —— 那种不该当文件，
    // 所以这里必须确认它像一条路径（含分隔符或以盘符开头），
    // 否则拖文字进聊天框会被误当成附件。
    if (p && p.trim()) {
      const path = p.trim();
      if (!/^[A-Za-z]:[\\/]|\\/.test(path)) return null;
      // 目录：树节点拖拽带 isDir；从 text/plain 兜底时靠尾分隔符判断
      const isDir = /[\\/]$/.test(path);
      return { path, name: baseName(path.replace(/[\\/]+$/, "")), isDir };
    }
  } catch (e) { /* getData 在 dragover 阶段可能受限 */ }
  return null;
}

/** 一次拖拽的完整处理。 */
async function onChatDrop(ev) {
  // 内部拖拽（文件树条目）：直接挂附件，不走上传
  const inner = treeDragItem(ev.dataTransfer);
  if (inner) {
    if (inner.isDir) addDirAttachment(inner.path, inner.name);
    else addAttachment(inner.path, inner.name);
    return;
  }

  const files = await collectDropFiles(ev.dataTransfer);
  if (!files.length) {
    // 以前这里是静默 return：用户只看到"拖进去没反应"，分不清是没读到文件、
    // 还是读了但上传失败、还是根本没进这段代码。给一句话，下次能直接说症状。
    toast("没读到文件：拖拽可能被系统拦截，或拖的不是文件", true);
    return;
  }

  // 图片缩放、上传落点、进度条全在 00-core.js 的 attachFilesToChat（任务台共用）
  await attachFilesToChat(files);
}

// 绑定到消息区。用 depth 计数是因为子元素之间移动会连续触发 leave/enter，
// 直接用布尔量会让高亮疯狂闪。
//
// 监听挂在 document 上，不是挂在聊天容器上 —— 这个坑很隐蔽：
// 本文件在 <script> 里是同步加载的，执行到这一行时 S.activeSid 还是 ""、
// S.tabs 还是 {}（它们要等 workspace API 回调才被赋值，容器要等建标签才 createElement），
// 所以那一刻 chatDropZone() 恒为 null，`if (!z) return` 会让**整段监听从未绑定**。
// 表现：拖文件到聊天区毫无反应，连「浏览器导航过去」都不挡（真正的落点其实是
// window 上那个只 preventDefault 的兜底）。文件树有自己那份监听，所以只有聊天区是死的。
// 改成委托：事件发生时才判定落点，新开标签 / 切标签自动生效，不用去 25-tabs.js 补调用。
(function bindChatDrop() {
  // 落点范围 = 整个会话面板 `#chatPanel`（消息区 + 标签栏 + 底部输入框都算），
  // **不是**只认消息区 `.sess-panel`。
  //
  // 为什么：用户拖文件的动作通常是"往输入框那边扔"，而输入框是兄弟节点
  // （`.composer` 不在 `.sess-panel` 里 —— 见 index.html:399-418）。只认消息区时，
  // 拖到输入框上方既不接文件、又不 preventDefault，浏览器默认行为是把文件路径
  // 当纯文本插进 <textarea>：看起来就是"拖进去什么都没发生，输入框多了一行路径"。
  const area = () => $("chatPanel");
  const inZone = (ev) => {
    const a = area();
    const t = ev && ev.target;
    if (!a || !t || typeof a.contains !== "function") return null;
    return (t === a || a.contains(t)) ? a : null;
  };

  // 系统文件（带 Files）和文件树内部拖拽（只有 text/plain）都要接，
  // 所以判断从 hasForeignFiles 放宽。
  // 注意：dragover 阶段浏览器禁止读数据（getData 一律返回空），
  // 所以这里只能看 types，不能调 treeDragItem。
  const canDrop = (ev) => {
    if (hasForeignFiles(ev)) return true;
    const dt = ev && ev.dataTransfer;
    if (!dt) return false;
    try {
      const types = Array.from(dt.types || []);
      // 内部拖拽（文件树条目）带 text/plain；但编辑器里拖选中的文字也是 text/plain。
      // dragover 阶段浏览器禁止 getData，没法看内容，只能先都放行，
      // 真正的过滤在 onChatDrop 里用 treeDragItem 做。
      return types.indexOf("text/plain") >= 0;
    } catch (e) {
      return false;
    }
  };

  document.addEventListener("dragenter", (ev) => {
    if (!inZone(ev) || !canDrop(ev)) return;
    ev.preventDefault();
    CHAT_DRAG_DEPTH++;
    chatDragHint(true);
  });

  document.addEventListener("dragover", (ev) => {
    if (!inZone(ev) || !canDrop(ev)) return;
    ev.preventDefault();             // 不挡的话浏览器会导航过去
    ev.dataTransfer.dropEffect = "copy";
    if (!CHAT_DRAG_DEPTH) chatDragHint(true);
  });

  document.addEventListener("dragleave", (ev) => {
    if (!inZone(ev) || !canDrop(ev)) return;
    CHAT_DRAG_DEPTH = Math.max(0, CHAT_DRAG_DEPTH - 1);
    if (!CHAT_DRAG_DEPTH) chatDragHint(false);
  });

  document.addEventListener("drop", async (ev) => {
    if (!inZone(ev) || !canDrop(ev)) return;
    ev.preventDefault();
    ev.stopPropagation();            // 别再触发 window 那个"防止导航"的兜底
    CHAT_DRAG_DEPTH = 0;
    chatDragHint(false);
    await onChatDrop(ev);
  });
})();



/* ===== 以下为 2026-12-10 误删后从 svn BASE 恢复：它们仍被 send / handleEvent / readSSE 链调用 ===== */
/**
 * 「思考过程」块：模型这一轮的 reasoning（上游的 reasoning_content）。
 *
 * 为什么要单独一块：以前这些增量**整段丢在前端之外**，界面上就是从"工具行"
 * 直接跳到"结论摘要"，看起来像结果把过程盖掉了。它只给界面看 —— 不进 content、
 * 不进历史、不发上游。
 */
function thinkBlock(h) {
  if (h.think) return h.think;
  const d = document.createElement("div");
  d.className = "think";
  d.innerHTML = '<div class="think-h"></div><pre class="think-body"></pre>';
  // 永远排在这个气泡的最上面（正文和工具行都往下推）
  h.inner.insertBefore(d, h.inner.firstChild);
  // 滚轮 / 拖动条由块自己接管，别再冒泡给会话面板（见 thinkBindScroll）
  thinkBindScroll(d);
  // 点标题切展开 / 收起。**只认用户这一下** —— 自动展开那套已经去掉了
  // （reasoning 动辄几千字，默认铺开就把答案挤到屏幕外）。
  d.querySelector(".think-h").addEventListener("click", () => {
    d.classList.toggle("open");
    // 展开即贴到最新（不再限定"还在流"）：用户点开就是想看现在写到哪了，
    // 停在第 1 行等于让他自己往下拖。这一刻恢复自动跟随；之后他自己滚一下，
    // thinkBindScroll 把 _follow 置 false，就不会再被拽回去。
    if (d.classList.contains("open")) thinkScrollEnd(d);
    else d._follow = false;   // 折叠时先停跟随，下次展开重新贴底
    paintThinking(h, d);
  });
  h.think = d;
  h.reasoning = h.reasoning || "";
  return d;
}

/** 这一轮还在思考吗：没结束、正文也还没开始。 */
function thinkLive(h) {
  return !h.thinkDone && !(h.text || "").trim();
}

/**
 * 把思考块内部滚到最新。
 *
 * 注意滚的是 `.think-body` 自己（它有 max-height:320px + overflow:auto），
 * 不是页面 —— 页面那边由 scrollToBottom 管，两者互不相干。
 */
function thinkScrollEnd(d) {
  const b = d && d.querySelector(".think-body");
  if (!b) return;
  b.scrollTop = b.scrollHeight;
  d._follow = true;
}

/**
 * 接管思考块上的滚轮。
 *
 * 为什么必须有：`.think-body` 只有 max-height:320px，正文不足一屏或已经滚到头
 * 时，滚轮会冒泡给 `.sess-panel` —— 于是"用户在读思考过程"变成"会话被滚走"；
 * 会话一滚，25-tabs.js 的 scroll 监听就把 `tab.autoScroll` 置 false，
 * 观感上就是"刚展开的思维块自己塌回去了"（用户报的就是这个）。
 *
 * 所以只要块是展开的，滚轮一律由块自己消化，不再往上传；顺便把 _follow
 * 关掉 —— 用户动手了，就别再每 120ms 把他拽回底部。
 */
function thinkBindScroll(d) {
  if (!d || d._scrollBound) return;
  d._scrollBound = true;
  // passive:false 才能 preventDefault；Ctrl+滚轮是整页缩放（见 00-core.js），放行
  d.addEventListener("wheel", (ev) => {
    if (ev.ctrlKey || !ev.deltaY || !d.classList.contains("open")) return;
    const b = d.querySelector(".think-body");
    if (!b) return;
    // deltaMode：0=像素 1=行 2=页；浏览器和系统设置不一致，换算一下再滚
    const line = 16, page = Math.max(40, b.clientHeight - 40);
    let px = ev.deltaY;
    if (ev.deltaMode === 1) px *= line;
    else if (ev.deltaMode === 2) px *= page;
    // 块内部还有余量 → 照旧由块自己吃掉；已经到头 → 把这一下让给会话。
    //
    // 以前无条件 preventDefault：滚到顶 / 滚到底也不外溢（CSS 还给 .think-body
    // 加了 overscroll-behavior: contain），指针停在展开的思考块上时整页就滚不动，
    // 用户读长思考时"想往上翻会话"完全没反应。现在只在块真的还有空间时接管。
    // 找不到所属标签（块刚被搬走 / 历史回放）就维持原样，由块自己吃掉。
    const max = Math.max(0, b.scrollHeight - b.clientHeight);
    // 块内还有空间、而且是往上滚 → 用户在读旧内容，停跟随。
    // 已经在底部时别置 false：往下滚没有 scroll 事件来把它恢复回来。
    if (px < 0 && max > 0) d._follow = false;
    const atEdge = (px < 0 && b.scrollTop <= 0) || (px > 0 && b.scrollTop >= max - 1);
    // 用户读到这里想翻会话：只在能确定它属于主界面会话时才外溢。
    // 判据是有没有 `_thinkH`（只有本文件的 thinkDockApply 会设它）：任务台的块
    // （37-detached.js 的 dtThinkBlock）和历史回放的块都没有，这里退化成原来的
    // "块自己吃掉"。**不能无条件兜底 curTab()** —— 那会拿任务台里的一下滚轮
    // 去滚主界面的会话容器。
    const th = d._thinkH;
    const tab = atEdge && th ? (th.tab || curTab()) : null;
    if (tab && tab.box && tab.box.isConnected) {
      ev.preventDefault();
      const box = tab.box;
      const gap = box.scrollHeight - box.scrollTop - box.clientHeight;
      // 认成用户滚动：这一下由本函数自己搬到会话上，会话的 scroll 监听看不到
      // 前置的 wheel（已被拦下），不手写这两笔，跟随开关就不会跟着变。
      tab._userScrollAt = nowMs();
      // 会话的贴底也得认出这一下是手操作（同 25-tabs.js 的 wheel 打点）：
      // 少了它，`pinBoxBottom` 下一帧就把视口写回底，等于这次外溢没发生。
      box._userSeq = (box._userSeq || 0) + 1;
      if (px < 0) tab.autoScroll = false;                 // 往上翻会话 → 停跟随
      else if (gap - px < 80) tab.autoScroll = true;      // 往下滚到底 → 重新跟随
      setBoxTop(box, box.scrollTop + px, "thinkEdge");
      return;
    }
    b.scrollTop += px;
    ev.preventDefault();      // 不传给 .sess-panel
    ev.stopPropagation();
  }, { passive: false });
  // 拖滚动条 / 触摸滚动没有 wheel 事件，靠 scroll 认人手
  const body = d.querySelector(".think-body");
  if (!body) return;
  body.addEventListener("scroll", () => {
    // 块自己的跟随开关也只认几何：贴到底就开始跟，往上翻就停。
    // 不再用 `_progTop` 值握手 —— 程序性赋值（thinkScrollEnd 贴底、非跟随态
    // 恢复位置）落到底部时本来就该保持跟随，落在中间本来就该是"用户在读旧内容"。
    d._follow = body.scrollHeight - body.scrollTop - body.clientHeight < 8;
  }, { passive: true });
}

/**
 * 决定这一块现在住哪：思考中 → 停靠位（钉在输入框上方，不跟消息列表滚）；
 * 思考结束 → 归位到它那条消息的最上面。返回是否刚搬家（搬完要重设滚动，
 * 节点的 scrollTop 会被重新插入重置）。
 */
function thinkDockApply(h, d, live) {
  const dock = document.getElementById("thinkDock");
  if (!dock) return false;
  // 这一行已经不在文档里了（切会话 / 重载历史时被 clearMessages 清掉）：
  // 块留在停靠位就再也等不到「思考结束」，标题会永远停在「思考中…」，
  // 看上去就是会话界面卡住了 —— 直接扔掉。
  if (!h.inner || !h.inner.isConnected) {
    d.remove();
    dock.classList.toggle("hidden", !dock.children.length);
    return false;
  }
  const inDock = d.parentNode === dock;
  let moved = false;
  if (live && !inDock) {
    // 只有当前会话的块能占这个停靠位。别的标签的流不会因为切走而停，后台再来一包
    // reasoning 就走到这里 —— 无条件 append 会让几条「思考中…」在同一个 #thinkDock
    // 里并排堆着，界面上就是"串"了。留在自己那一行里照样能刷标题（它那一行已经
    // 滚出视口，看不见，但状态是对的），只是不钉在输入框上方。
    // h.tab 缺失时不拦：那是历史回放 / 还没绑标签的块，没有归属可比。
    if (h.tab && h.tab !== curTab()) return false;
    d._thinkH = h;
    dock.appendChild(d);
    moved = true;
  } else if (!live && inDock) {
    h.inner.insertBefore(d, h.inner.firstChild);
    moved = true;
  }
  dock.classList.toggle("hidden", !dock.children.length);
  return moved;
}

/** 真正写 DOM 的那一步。 */
function paintThinking(h, d) {
  if (!d) return;
  // appendThinking 的定时器可能在切会话之后才回来：那一行已经没了，别再画
  if (!h.inner || !h.inner.isConnected) { d.remove(); return; }
  const live = thinkLive(h);
  const moved = thinkDockApply(h, d, live);
  const body = d.querySelector(".think-body");
  const open = d.classList.contains("open");
  if (body.textContent !== h.reasoning) {
    // 跟随状态（_follow）由用户动作决定：展开时置 true，他滚一下就置 false。
    // 不能再用"是否已经贴近底部"来猜 —— 整体重写 textContent 会把 scrollTop
    // 打回 0，非跟随态就停在开头，看着像块自己塌回去了。
    // 所以：非跟随时先记住位置，写完原样恢复；跟随时才贴到最新。
    const keep = open && !d._follow ? body.scrollTop : 0;
    body.textContent = h.reasoning;
    if (open) {
      if (d._follow) thinkScrollEnd(d);
      // 非跟随态：把位置原样恢复。`.think-body` 是独立滚动容器，不归 setBoxTop
      // 管，裸写就行 —— 恢复到底部还是中部，由 scroll 监听的几何判定
      // （`scrollHeight - scrollTop - clientHeight < 8`）自己收敛，不需要标记。
      else body.scrollTop = keep;
    }
  }
  // 刚搬进停靠位的块：重新插入会把内部滚动清零，跟随态的话再贴回最新一次
  if (moved && open && d._follow) thinkScrollEnd(d);
  const n = fmtNum(h.reasoning.length);
  const head = d.querySelector(".think-h");
  // 折叠态才是默认：思考时只留一行「思考中…」，用户点开才铺开原文。
  // 「思考中」的判据是"这一轮还没吐正文/工具"（h.thinkDone 由 handleEvent
  // 在收到正文、工具行、阶段事件时置位），不是字数在涨 —— reasoning 的
  // 增量是分包到达的，靠"最近有没有变化"判断会一闪一闪。
  head.classList.toggle("live", live);
  head.textContent = live
    ? "思考中…（" + n + " 字，" + (open ? "点这里折叠）" : "点开看）")
    : "思考过程（" + n + " 字，" + (open ? "点这里折叠）" : "点这里展开）");
}

/**
 * 把思考增量写进块里。
 *
 * 思考是**逐 token 流**出来的，几千个小片段；每片都整体重写 textContent 会让
 * 长回答明显卡顿。这里按 120ms 合并一次，最后一片靠定时器兜底一定会落上去。
 */
function appendThinking(h, text) {
  if (!text) return;
  const d = thinkBlock(h);
  // 又来了新的思考（工具调用之后的下一轮也会走这里）：标题切回「思考中…」。
  h.thinkDone = false;
  h.reasoning += text;
  const now = Date.now();
  if (!d._t && now - (d._last || 0) < 120) {
    d._t = setTimeout(() => { d._t = 0; d._last = Date.now(); paintThinking(h, d); }, 130);
    return;
  }
  clearTimeout(d._t);
  d._t = 0;
  d._last = now;
  paintThinking(h, d);
}

/**
 * 思考结束：标题从「思考中…」切回「思考过程（N 字）」。
 *
 * 判据用事件而不是计时器：正文 / 工具行 / 阶段事件任一到来说明这一轮已经
 * 说过话或动过手了，思考阶段结束。幂等 —— 每个事件都会调，第二次直接返回。
 */
function finishThinking(h) {
  const d = h && h.think;
  if (!d || h.thinkDone) return;
  h.thinkDone = true;
  paintThinking(h, d);
}

function scrollCardIntoView(tab, card) {
  const t = tab || curTab();
  const b = (t && t.box) || curBox();
  if (!b || !card) return;
  // 必须先确认「容器真的在布局上」再算位置。
  // 交付那一刻标签可能刚被切走，或面板刚从 display:none 变 flex 还没重排 ——
  // 此时所有 getBoundingClientRect() 都是 0、clientHeight 也是 0，
  // 算出来的 top = 0 - 0 + scrollTop，目标值变成 `scrollTop - 0 + 8`、
  // 再被 max(0, min(scrollHeight, …)) 一夹就是 0 附近 —— 视口直接掀到很老的地方。
  // 宁可不滚（回头切进来本来就会 forceScrollToBottom），也不能把人甩走。
  const laidOut = () => {
    if (!card.isConnected) return false;
    if (!b.clientHeight) return false;
    if (!b.getBoundingClientRect().height) return false;
    if (!card.getBoundingClientRect().height) return false;
    return true;
  };
  const go = () => {
    if (!laidOut()) return;
    const from = b.scrollTop;
    const top = card.getBoundingClientRect().top
      - b.getBoundingClientRect().top + from;
    const want = top - b.clientHeight + CARD_PEEK;
    // 合理性保险丝：这一步只该动「一段」距离（贴底时是 CARD_PEEK 量级，
    // 上翻历史后最多也就是把卡片整张推进视口）。算出来的目标离当前位置超过
    // 一屏（往回）或超过卡片高度（往前），说明这一帧量到的是过期 rect
    // —— 与其把人甩到几屏之外，不如这一帧不动，等下一帧重量。
    const cardH = card.getBoundingClientRect().height;
    if (want < from - b.clientHeight || want > from + cardH + CARD_PEEK + 8) return;
    // 走统一入口：夹逼 + 布局守卫 + 给 scroll 监听打招呼，一处都不漏。
    setBoxTop(b, want, "card");
  };
  if (typeof requestAnimationFrame !== "function") { setTimeout(go, 0); return; }
  requestAnimationFrame(() => {
    go();                 // 帧 1：压掉同一帧里那次「滚到底」（后写的赢）
    requestAnimationFrame(go);   // 帧 2：表格 / 图片把高度撑开后再校一次
  });
}

function forceScrollToBottom(tab, keepScroll) {
  const t = tab || curTab();
  if (!t || !t.box) return;
  if (keepScroll) return;          // 调用方明确要求保持当前位置
  t.autoScroll = true;             // 切过去视为「跟随最新」，用户再手动上翻才会关掉
  // 完整档：切过来时整屏行都是刚铺上的新节点，还没被记住高度，按
  // contain-intrinsic-size 估出来的 scrollHeight 偏小，两帧贴不到真底部。
  scrollBoxToEnd(t.box, true);

  // 内容高度变化就补滚。只在「仍处于跟随状态」时补 —— 用户一旦手动上翻，
  // 75 行的 scroll 监听会把 autoScroll 置 false，这里就自动不生效了。
  if (typeof ResizeObserver === "function" && !t._ro) {
    let pending = false;
    t._ro = new ResizeObserver(() => {
      if (pending || t.autoScroll === false) return;
      pending = true;
      requestAnimationFrame(() => { pending = false; scrollBoxToEnd(t.box); });
    });
    // 观察**最后一个**子元素：新内容都追加在末尾，长高的就是它。
    // 以前观察 firstElementChild（会话最老那一行）—— 长会话里那一行的尺寸永不变化，
    // 等于这个 ResizeObserver 从来没生效过，交付卡片一长出来就没人补滚。
    // 短会话只有一行时「第一行」恰好等于「最后一行」，所以看着是好的，长会话必现。
    //
    // 局限（如实记账）：target 只在**本函数被调用时**对齐，调用点只有三处
    // （renderMessages 铺完历史、加载更多之后、switchTab），`addRow` 追加新行时
    // 不会更新它。所以「切标签之后在同一会话里新交付的卡片」这个观察器依然看不到，
    // 那种情形靠的是 handleEvent 里 reset_text 分支的**同步 paint**
    // （内容一次到位，双 rAF 的第一帧读到的 scrollHeight 就是最终值）。
    // 这里改 last 解决的是另一半：切标签/翻历史那一瞬间尾部还有图片、表格在撑高。
    const target = t.box.lastElementChild || t.box;
    try { t._ro.observe(target); } catch (e) { }
    // 追加新行 / 内容整体被替换（切会话重铺历史）时 lastElementChild 都会换人，重建观察
    t._roTarget = target;
  } else if (t._ro) {
    const target = t.box.lastElementChild || t.box;
    if (t._roTarget !== target) {
      try { t._ro.disconnect(); t._ro.observe(target); } catch (e) { }
      t._roTarget = target;
    }
  }
}

/** 比气泡内容用：空白折叠再比（Markdown 渲染后的空白与源文本不一一对应）。 */
function squashSpace(s) {
  return String(s || "").replace(/\s+/g, " ").trim();
}

/**
 * 铺整个消息区。
 *
 * `tab` 显式传进来时，清空和铺设都只作用于**那个标签的容器**，不再依赖
 * "当前活动标签"这个全局状态 —— 以前切工作区 / 切标签的同时铺历史，两步之间
 * 全局活动标签可能已经被别的异步流程改掉，结果 A 会话的历史被画进 B 的面板
 * （看起来就是"p60 的对话串到 jv"）。
 */
function renderMessages(history, tab) {
  // 不 clearMessages：行引擎按消息 key 做增量复用，面板清空等于把它的账本全废掉
  //（复用失效 → 每轮全量重建，那正是以前"交付那一下卡死"的主因）。
  // 清 inject / 摘实时行 / 补已收尾的选择题卡片 / 粘底，全部在 paint(true) 里做。
  paintRecords(history, tab || null, false);
}

/**
 * 一条历史消息在消息区里算哪种行：`handoff` / `skip` / `user` / `bot`。
 *
 * 主界面的 `paintRecords` 和任务台的 `dtHistRow` 共用这一份判据。外壳（`.row` 与
 * `.dt-msg`、`.bubble` 与 `.dt-body`）必须各写各的，但**「这条算哪种、画不画」只能
 * 有一份** —— 以前两边各写一遍四个分支，任务台那份就漏了 inbox：同一句「中途补充」
 * 在主界面回放时被跳过，在任务台却多冒出一个气泡（内容还是那段带前缀的机器文本）。
 */
function histKind(m) {
  if (!m) return "skip";
  // 人工作业回执是**框架事件**（人把哪件活做完了），不是用户说的话。
  // 以前它当 user 消息入库，界面就冒出一条带机器指令的用户气泡 ——
  // 用户看到"自己没发过的提问"。见后端 Session.append(kind=)。
  if (m.kind === "handoff") return "handoff";
  // 用户中途补充：当轮已经画过一条 .inject 气泡（见 30-chat 的插入回收），
  // 后端又把它落进历史（Session.append(kind="inbox")，为的是多步流程下一步
  // 还能看到）—— 回放时跳过，否则同一句话出现两个气泡。
  if (m.kind === "inbox") return "skip";
  return m.role === "user" ? "user" : "bot";
}

/**
 * 一个会话标签的消息区账本 + **行引擎**。
 *
 * 主界面和任务台现在走同一条路：历史行由 02-segs-paint 的行引擎建、增量复用、
 * 摘除、粘底（任务台的配置见 37-detached.js 的 dtPainter），差异只剩「行外壳
 * 长什么样」—— 那由 makeRow 交给 mkHistRow 决定。
 *
 * st 是**面板级**。live 那几个字段（segs / trace / toolRows…）主界面不用：
 * 实时那条消息的段仍走 chatSt(holders) 的行级小引擎，这里只借 liveEl / liveBody
 * 记下"哪条是实时行"，好让重铺时把它摘掉（否则会和新铺的历史行并排显示两遍）。
 */
function chatTabSt(tab) {
  if (tab.st) return tab.st;
  tab.st = {
    history: [], histKeys: [], histEls: [], histSid: "", histMore: null,
    live: "", segs: [], trace: "", busy: "", running: false,
    liveEl: null, liveBody: null, segKeys: [], segEls: [], segMoreEl: null,
    toolRows: [], toolCap: 0, traceSig: "", anchorH: 0,
    paintedSid: "", forceBottom: false,
  };
  tab.painter = segsPainter({
    st: tab.st,
    getLog: () => tab.box,
    curKey: () => String(tab.sid || ""),
    // 行
    makeRow: (m) => mkHistRow(m, tab),
    makeMore: (log, old) => mkLoadMore(tab, log, old),
    clearTransient: (log) => clearNonHistory(tab, log),
    afterHistory: () => askReplayTab(tab),
    makeLiveRow: () => {
      const shell = rowShell("bot");
      return { shell, body: shell._inner };
    },
    // 段渲染的契约位：面板级 segs 恒空（实时段走行级小引擎），正常走不到这几支。
    makeTraceRow: () => document.createElement("div"),
    parseTrace: () => [],
    mdInto: (node, raw) => { node.textContent = String(raw == null ? "" : raw); },
    // 滚动
    nearBottom: () => nearBottom(tab),
    pinHook: () => {},
    pinBottom: () => scrollToBottomTo(tab),
    restoreView: (log, snap) => {
      if (!log || !snap || typeof snap.top !== "number") return;
      // 用户在重铺这段时间里自己动过就不抢。打点写在 tab 上（25-tabs.js 的
      // markUserScroll），不在 log 上 —— 以前读 log 拿到的一直是 undefined，
      // 这条守卫等于不存在。
      const ua = snap.tab && snap.tab._userScrollAt;
      if (ua && ua > (snap.at || 0)) return;
      log.scrollTop = Math.max(0, snap.top);
    },
    // 「加载更早」是一整页：平移量要容得下 20 条
    msgShift: UI_PAGE_MESSAGES * 2,
  });
  return tab.st;
}

/**
 * 一条历史消息 → 行节点。
 *
 * 外壳（.row.user / .row.bot）和任务台的 .dt-msg 不同，但「这条算哪种」共用
 * histKind；落位、增量复用、摘除、粘底全交给行引擎，这里只管造节点。
 */
function mkHistRow(m, tab) {
  const kind = histKind(m);
  if (kind === "handoff") return buildHandoffRow(m.content || "");
  if (kind === "skip") {
    // 引擎要求一条消息对应一个节点（histEls / histKeys 必须一一对齐），
    // 跳过的那种给一个不占位的空壳。
    const d = document.createElement("div");
    d.className = "row-skip";
    d.hidden = true;
    return d;
  }
  if (kind === "user") return buildUserRow(m.content || "");
  const row = buildBotRow();
  row._h.tab = tab;
  paintAssistant(row._h, m);
  return row;
}

/**
 * 重铺前摘掉所有「不属于历史」的节点：实时行、刚发的用户气泡、inject、错误行。
 * 以前靠 clearMessages 把整块清空 —— 那样行引擎的账本就废了（复用失效）。
 */
function clearNonHistory(tab, log) {
  const st = tab && tab.st;
  const keep = new Set((st && st.histEls) || []);
  if (st && st.histMore) keep.add(st.histMore);
  // 正在写的那条（流式输出中往回翻页）也不许摘
  if (st && st.keepLive && st.liveEl) keep.add(st.liveEl);
  for (const n of Array.from(log.children)) {
    if (!keep.has(n)) log.removeChild(n);
  }
}

/**
 * 把一批界面记录铺成 DOM。
 *
 * prepend=true 是「往回加载更早的消息」：插到顶部、倒着插（每行都插到第一个
 * 子节点前面，顺着插会整段反序），并且不裁不滚 —— 见 addRow。
 */
function paintRecords(history, tab, prepend) {
  const all = history || [];
  const t = tab || curTab();
  if (!t || !t.box) return 0;
  let start = 0;
  if (!prepend) {
    // 只铺最近 MSG_MAX_ROWS 条：更早的还在界面文件里，全铺进来 DOM 会越积越大
    start = Math.max(0, all.length - MSG_MAX_ROWS);
    // 别从半轮对话开始：往回挪到最近的一条用户消息
    while (start > 0 && all[start].role !== "user") start -= 1;
  }
  const st = chatTabSt(t);
  if (prepend) {
    // 加载更早：拼到现有历史的头部。锚点记「动之前的整高」，引擎按差量补
    // scrollTop —— 以前是自己取一次 scrollHeight - scrollTop 再补，行一多就不准。
    st.anchorH = t.box.scrollHeight;
    st.forceBottom = false;
    // 流式输出中往回翻页：保留正在写的那条（keepLive），重铺只往头部拼一页。
    st.keepLive = !!st.running;
    st.history = all.concat(st.history);
  } else {
    st.history = all.slice(start);
    st.keepLive = false;
  }
  // 面板级从不铺实时段（实时段走行级小引擎 chatSt），running 一律收掉：
  // 留着的话引擎会在历史后面再建一条空的实时行。
  st.running = false;
  t.painter.paint(true);
  st.keepLive = false;
  return start;
}

/**
 * 一条 assistant 记录 → 一个 .row.bot。
 *
 * 有两种形状：
 *   · 新记录有 `segs`：这一轮**真实画过的段**（旁白 / 工具行按到达顺序交错），
 *     照它铺就能 1:1 还原当时的样子 —— 这是界面文件存在的理由；
 *   · 老记录只有 `trace` + 正文：退回以前的铺法（工具全堆开头 + 一段正文）。
 */
function paintAssistant(h, m) {
  // 这一轮的「思考过程」：刷新后照样能看到，不然历史里只剩结论和工具行
  if (m.reasoning) {
    const d = thinkBlock(h);
    h.reasoning = String(m.reasoning);
    h.thinkDone = true;          // 历史里的思考早就结束了，别再显示「思考中…」
    d.querySelector(".think-body").textContent = h.reasoning;
    paintThinking(h, d);         // 默认折叠：标题写「点这里展开」
  }
  const st = chatSt(h);
  st.segs = messageSegs(m);
  st.running = false;            // 历史是定稿：正文直接落地，不走逐字防抖
  chatPaintNow(h);
  // 这一轮的用量（耗时 / tokens / 缓存命中）跟着记录存在界面文件里，
  // 刷新后照样把那行统计画回去 —— 以前只有流式那一刻能看到。
  if (m.stats) addStatRow(h, m.stats);
}

function chatSt(h) {
  if (h.st) return h.st;
  h.st = {
    history: [], histKeys: [], histEls: [], histSid: "", histMore: null,
    live: "", segs: [], trace: "", busy: "", running: true,
    liveEl: h.inner, segKeys: [], segEls: [], segMoreEl: null,
    toolRows: [], toolCap: 0, traceSig: "", anchorH: 0,
    paintedSid: "", forceBottom: false,
  };
  h.painter = segsPainter({
    st: h.st,
    // 段直接铺在 .inner 里（和以前的 .tools / .bubble 同级），不套中间层
    getLog: () => h.inner,
    curKey: () => (h.tab ? (h.tab.key || "") : "") + "|" + (h.segId || ""),
    // 主界面从来不调 paint(true)：历史行走自己的 renderMessages / paintAssistant，
    // 引擎的 reset 分支在这条链上不会执行，makeRow / makeMore 只是必填占位。
    makeRow: () => document.createElement("div"),
    makeMore: () => null,
    // 实时行就是 .inner 本身（不套中间层）；引擎认得这种注入，不会 appendChild 自环。
    makeLiveRow: () => h.inner,
    makeTraceRow: (t) => makeTraceRow({ name: t.name || "", args: t.args || "",
                                       result: t.result || "", run: t.run,
                                       dur: t.dur }),
    makeStageLine: (s) => buildStageDone({
      kind: s.kind || "stage_done", name: s.name || "",
      conclusion: s.text || "", auto: !!s.auto, final: !!s.final, flow: s.flow || "",
    }),
    parseTrace: (s) => parseTrace(s),
    mdInto: (node, raw) => chatSegMd(h, node, raw),
    // 往回铺历史（prepend）时不许把视口拽到底：那是用户正在翻的地方
    nearBottom: () => !h.noScroll && nearBottom(h.tab),
    pinHook: () => {},
    // 引擎的第二参 light：true = 同一会话内的重铺（两帧够了），false = 切会话 /
    // 首次打开 / 这一轮收尾（屏外行还没记住高度，必须完整档）。
    // 以前这里把它丢掉、一律走 scrollToBottomTo 的轻量档，于是「收尾摘掉 live 类
    // 之后那次行高回填」没人补滚，屏内就留一片空白。
    pinBottom: (log, light) => {
      if (h.noScroll || !h.tab || !h.tab.box) return;
      scrollBoxToEnd(h.tab.box, light === false);
    },
    // restoreViewport 要 {box, top, at, tab} 才认（少一个就静默 return）。
    // 引擎给的快照里 box 已经有了：补上 tab，_userScrollAt 那段"用户自己动过就不抢"才生效。
    restoreView: (log, snap) => restoreViewport({
      box: snap.box || log, top: snap.top, at: snap.at, tab: h.tab || null,
    }),
    // 主界面的工具行从来不折（历史里也全列出来）：同一块界面别出现两种折叠规矩
    maxTools: 1000000,
    bodyClass: "bubble",
    bodySel: ".bubble",
    // 实时这行的**外层 .row** 要标 live：style.css 的 `.sess-panel > .row.live`
    // 拿它把 content-visibility 关掉。段本身铺在 .inner 里、没有"实时行"这个新
    // 节点，但 02-segs-paint.js 会往上 closest(".sess-panel > .row") 找到外层行 ——
    // 传空串会把那条路整条挡掉，CSS 规则永远不会命中。
    liveClass: "live",
  });
  return h.st;
}

/**
 * 某一段正文落地：末尾那段走 90ms 防抖（逐字流不跳），其余同步定稿。
 *
 * 防抖那一条是主界面独有的要求 —— 任务台是拉快照，主界面是吃 delta；
 * 半截表格语法跳来跳去、每秒一次整篇重排都得靠它挡。
 */
function chatSegMd(h, node, raw) {
  const st = h.st;
  const els = st ? st.segEls : [];
  const tail = els.length ? els[els.length - 1] : null;
  const streaming = !!(st && st.running && tail && tail.el === node);
  renderBubble(node, raw, !streaming);
}

function chatPaint(h) {
  if (!h) return;
  if (!h.painter) chatSt(h);
  // 一段都还没有：别让引擎走兜底分支建出那个空气泡（界面上就是个空框）
  if (!h.st || !h.st.segs.length) return;
  // 合成到一帧一次：主界面吃的是 delta（一秒几十包），每包都按段数查一遍 DOM
  // 是白烧；任务台那边是 1 秒一拍，所以它不需要这一层。
  if (h._paintQueued) return;
  h._paintQueued = true;
  const run = () => {
    h._paintQueued = false;
    if (h.st && h.st.segs.length && h.painter) h.painter.paint(false);
  };
  if (typeof requestAnimationFrame === "function") requestAnimationFrame(run);
  else setTimeout(run, 16);
}

/** 立即重铺：reset / 错误行这类「这一下就得看到结果」的场合用。 */
function chatPaintNow(h) {
  if (!h) return;
  if (!h.painter) chatSt(h);
  if (!h.st || !h.st.segs.length) return;
  h._paintQueued = false;
  h.painter.paint(false);
}

/** 这一轮最后一个正文段（工具行 / 阶段行不算）。 */
function segTailText(st) {
  for (let i = st.segs.length - 1; i >= 0; i--) {
    const s = st.segs[i];
    if (s && s.kind === "text") return s;
  }
  return null;
}

/** 封段：下一个 delta 另起一个 text 段。 */
function sealSegment(h) {
  h.segOpen = false;
  h.text = "";
}

/** 正文增量：连续正文并进同一段，中间夹了工具行就自然另起一段。 */
function chatDelta(h, s) {
  const st = chatSt(h);
  let last = st.segs[st.segs.length - 1];
  if (!h.segOpen || !last || last.kind !== "text") {
    last = { kind: "text", text: "" };
    st.segs.push(last);
    h.segOpen = true;
  }
  last.text += s;
  h.text += s;
  chatPaint(h);
  // 统计行永远是最后一行（stats 比正文晚到，但收尾重跑时可能反过来）：
  // 新的正文段是 append 到 .inner 末尾的，不挪一下统计行就夹到正文前面去了。
  if (h.stat && h.stat.parentNode === h.inner) h.inner.appendChild(h.stat);
}

/** 工具调用：建一段。参数 / 结果稍后回填到同一个 id 上（同 `_chat_live_tool`）。 */
function chatTool(h, id, name) {
  const st = chatSt(h);
  sealSegment(h);
  // run：这一行还在跑（绿色），拿到结果 / 这一轮收尾后置 false（蓝色）。
  // 只进内存段模型，不进 messageSegs —— 历史里的工具行天然是完成态。
  const seg = { kind: "tool", id: String(id || ""), name: String(name || ""),
                args: "", result: "", ok: true, run: true };
  st.segs.push(seg);
  chatPaint(h);
  // 秒表：后端执行期间一条事件都不发，没有这一行「跑 20 秒的搜索」和「卡死」
  // 在界面上完全一样（用户报的就是这个）。直接改节点而不走段模型：它每秒一跳，
  // 走模型等于每秒重铺一次；而这段时间本来就没有事件，引擎不会来抢这一行。
  // 写的是 .tt 而不是 .tr：结果列会被每帧的重铺按 s.result 重置。
  const t0 = Date.now();
  seg._t0 = t0;
  // run_script 的进度（每 2 秒问一次「最后一行输出是什么」、写进结果列）在
  // 02-segs-paint.js 的 segsProbeRunLine 里：任务台那条渲染路径也要用，只留一份。
  const tick = () => {
    const el = chatToolNode(h, seg);
    const tt = el ? el.querySelector(".tt") : null;
    // 没节点只是这一刻没铺上（被折 / 正在重铺），下一跳再来，别把表停了
    if (!tt) return;
    tt.textContent = fmtToolDur(Date.now() - t0);
    // 兜底补色：凡是有秒表的行就一定在跑，不管段模型是从哪条路径铺出来的
    // （任务台的快照、主界面的 SSE 都在这条链上），一秒内必定绿。
    el.classList.toggle("running", !!seg.run);
    segsProbeRunLine(el, seg);
  };
  tick();
  seg._tick = setInterval(tick, 1000);
}

function chatToolFind(h, id) {
  const st = h && h.st;
  if (!st) return null;
  const tid = String(id || "");
  for (let i = st.segs.length - 1; i >= 0; i--) {
    const s = st.segs[i];
    if (s && s.kind === "tool" && String(s.id || "") === tid) return s;
  }
  return null;
}

/** 参数到了：压成一行短串（全文留在 title 里，见 toolArgsBrief）。 */
function chatToolArgs(h, id, args) {
  const seg = chatToolFind(h, id);
  if (!seg) return;
  seg.args = (typeof args === "string") ? args : toolArgsBrief(seg.name, args);
  chatPaint(h);
}

function chatToolResult(h, id, ok, summary, detail) {
  const seg = chatToolFind(h, id);
  if (!seg) return;
  if (seg._tick) { clearInterval(seg._tick); seg._tick = 0; }
  // 定格总耗时：留在段上，重铺（换标签 / 展开触发重建）时 makeTraceRow 还能
  // 带上它 —— 用户要的就是事后也能看出这条工具花了多久。
  if (seg._t0) seg.dur = Date.now() - seg._t0;
  // 失败时后端多给一段 detail（真正的报错原文，见 agent_llm.py 的 _result_detail）：
  // 以前只存 summary，卡片上就只剩「退出码 1（远程 …）」这种一句话，看不出为什么。
  // 换行由 CSS 放开（style.css 的 .tool-row.failed 是 pre-wrap）。
  const det = String(detail || "").trim();
  seg.result = det ? (String(summary || "") + "\n" + det) : String(summary || "");
  seg.ok = ok !== false;
  seg.run = false;
  chatPaint(h);
  // 当场把「运行中」的读数换成定格值：重铺走的是增量更新，不碰 .tt
  const el = chatToolNode(h, seg);
  const tt = (el && seg.dur) ? el.querySelector(".tt") : null;
  if (tt) tt.textContent = fmtToolDur(seg.dur);
  // 运行期间写进结果列的那行进度也得在这里换掉：增量重铺同样不碰 .tr，
  // 不清就会一直挂着「… tick 3（0.1s 前）」，跟真结果混在一起。
  const tr = el ? el.querySelector(".tr") : null;
  if (tr) tr.textContent = seg.result;
}

/** 把这一轮挂着的秒表全停掉（chatFlush 调用），顺手摘掉还亮着的运行态。 */
function chatTicksStop(st) {
  const segs = st && st.segs;
  if (!segs) return;
  for (const s of segs) if (s && s._tick) {
    clearInterval(s._tick);
    s._tick = 0;
    if (s._t0) s.dur = Date.now() - s._t0;   // 结果丢了也要留下「跑了多久」
  }
  // 结果事件丢了（断流 / id 对不上）的工具段收不到 chatToolResult，run 会一直挂着。
  // 这里一并置回完成态，节点同改 —— 不指望后面还有一次重绘来纠正。
  segs.forEach((s, i) => {
    if (!s || !s.run) return;
    s.run = false;
    const n = st.segEls && st.segEls[i];
    if (!n || !n.el) return;
    n.el.classList.remove("running");
    const tt = s.dur ? n.el.querySelector(".tt") : null;
    if (tt) tt.textContent = fmtToolDur(s.dur);
    // 进度那一行也要撤掉：run 已经置回完成态，还挂着「… tick 3（0.1s 前）」
    // 会让人以为它还在跑。
    const tr = n.el.querySelector(".tr");
    if (tr && !s.result) tr.textContent = "";
  });
}

/** 轨迹文本：拆成工具行，同一条轨迹重复下发（补发 / 重放）只画一次。 */
function chatTrace(h, raw) {
  const st = chatSt(h);
  if (!h.traceRows) h.traceRows = new Set();
  let add = 0;
  for (const t of parseTrace(raw)) {
    const key = t.name + "|" + t.args;
    if (h.traceRows.has(key)) continue;
    h.traceRows.add(key);
    st.segs.push({ kind: "tool", name: t.name || "", args: t.args || "",
                   result: t.result || "", ok: t.ok !== false });
    add++;
  }
  if (!add) return;
  sealSegment(h);
  chatPaint(h);
}

/** 流程某一步开始（只占一行标题，正文不占）。 */
function chatStage(h, s) {
  const st = chatSt(h);
  sealSegment(h);
  st.segs.push({ kind: "stage", name: String((s && (s.name || s.label)) || "") });
  chatPaint(h);
}

/** 流程某一步的结论。 */
function chatStageDone(h, d) {
  const st = chatSt(h);
  sealSegment(h);
  st.segs.push({
    kind: "stage_done", name: String((d && d.name) || ""),
    text: String((d && d.conclusion) || ""), auto: !!(d && d.auto),
    final: !!(d && d.final), flow: (d && d.flow) || "",
  });
  chatPaint(h);
}

/**
 * reset_text：交卷卡片 / 抹掉正文里手写的调用标记 / 打回清屏。
 *
 * 段操作照抄后端的 `_chat_live_reset`：**只替换末尾那段正文**，前面画过的段和
 * 工具行留着。以前这里是整块 DOM 重建（remove 气泡再画、或 innerHTML 重画整段），
 * 用户看到的是「结果把过程盖掉了」加上交付那一下整篇 markdown 重算。
 */
function chatResetText(h, raw) {
  const st = chatSt(h);
  const next = String(raw || "");
  const tail = segTailText(st);
  const prose = (tail && tail.text) || "";
  const isCard = /^\s*\*\*(工具调用|已停止|已中断)\*\*/.test(next);
  // 打回：后端发的是真空串，而这一轮确实说过话 —— 那段正是被驳回的原因，
  // 留下来，重跑另起一段（以前跟着「清理型」一起删，上一轮正文当场消失）。
  const isBack = !next && !!prose.trim()
    && /打回|驳回/.test(h.inner ? h.inner.textContent : "");
  if (isCard && cardHasSummary(next) && prose.trim()) {
    // 交付卡片：过程留着（它就是这一轮说的话），卡片去掉重复的「总结」段另起一段
    h.segOpen = false;
    const cardSeg = { kind: "text", text: stripCardSummary(next) };
    st.segs.push(cardSeg);
    h.segOpen = true;
    h.text = next;
    chatPaintNow(h);
    // 卡片不滚到底：它是追加在正文下方的，滚到底会把正文整体顶出屏幕上沿，
    // 而正文（卡片「总结」段那段话）才是用户在读的。只在原本就贴底时动。
    const n = st.segEls.length ? st.segEls[st.segEls.length - 1] : null;
    if (n && n.el) {
      // 卡片是一次性到齐的、不是流式：立刻定稿。走 90ms 防抖的话这一刻卡片还是
      // 空白，下面「滚到卡片顶边」量到的高度是 0，等于不滚（交付就跳到底了）。
      renderBubble(n.el, cardSeg.text, true);
      if (!h.tab || h.tab.autoScroll !== false) scrollCardIntoView(h.tab, n.el);
    }
    return;
  }
  h.segOpen = false;
  if (isBack || !next) {
    // 纯清屏（打回 / 正文里 XML 标记的清理）：界面上本来就没有多余内容
    h.text = "";
    return;
  }
  // 已停止 / 已中断的卡片、以及清理型 reset：换掉末尾那段正文
  if (tail) {
    if (tail.text === next) { h.text = next; return; }   // 源没变：DOM 一个字都不动
    tail.text = next;
  } else {
    st.segs.push({ kind: "text", text: next });
  }
  h.segOpen = true;
  h.text = next;
  chatPaint(h);
}

/** 收尾：把防抖里那次重绘立刻定稿，本轮不再当「流式」。 */
function chatFlush(h) {
  const st = h && h.st;
  if (!st) return;
  st.running = false;
  // 秒表必须在这一刻全收：工具段的「运行中 Ns」定时器平时只在 chatToolResult 里清，
  // 结果事件丢了（断流 / id 对不上）就一直跳，而且会跨轮累积 —— 段还留在 st.segs 里，
  // 每秒写一次 textContent，白白让页面永远醒着。
  chatTicksStop(st);
  const seg = segTailText(st);
  if (!seg) return;
  const n = st.segEls[st.segs.indexOf(seg)];
  if (!n || !n.el) return;
  if (n.el._mdTimer) { clearTimeout(n.el._mdTimer); n.el._mdTimer = 0; }
  renderBubble(n.el, seg.text || "", true);
}

/** 末尾补一段提示（断流 / 熄屏 / 已停止）：不覆盖已经画过的段。 */
function chatNote(h, text) {
  const st = chatSt(h);
  h.segOpen = false;
  st.segs.push({ kind: "text", text: String(text || "") });
  chatPaint(h);
}

/** 错误行并进末尾那段正文，并把这一段标红。 */
function chatError(h, msg) {
  const st = chatSt(h);
  const tail = segTailText(st);
  h.text = (h.text ? h.text + "\n\n" : "") + "（错误：" + msg + "）";
  if (tail) tail.text = h.text;
  else st.segs.push({ kind: "text", text: h.text });
  h.segOpen = true;
  chatPaintNow(h);
  const n = st.segEls.length ? st.segEls[st.segEls.length - 1] : null;
  if (n && n.el) n.el.classList.add("error");
}

/** 工具段对应的行节点；还没铺上 / 被折叠掉时返回 null。 */
function chatToolNode(h, seg) {
  const i = h && h.st ? h.st.segs.indexOf(seg) : -1;
  const n = i >= 0 ? h.st.segEls[i] : null;
  return n && n.el ? n.el : null;
}

function makeTraceRow(t) {
  const d = document.createElement("div");
  // 工具名配色：运行中绿（.running），跑完 / 历史还原回默认蓝。
  // 历史调用不带 run 字段，天然是完成态。
  // 失败行（ok 明确为 false）加 .failed：名字和结果转红，并且放开单行裁剪 ——
  // 不改的话行里只有「→ 失败」三个字，后面「plans 必须是数组」这种真正的原因
  // 被省略号吃掉，用户只知道失败了不知道为什么。判定口径和段引擎
  // （02-segs-paint.js:549）一致：历史里没有 ok 字段的一律按成功。
  const bad = t.ok === false;
  d.className = "tool-row" + (t.run ? " running" : "") + (bad ? " failed" : "");
  // .tt 是耗时位，独立于 .tr：结果列每帧按 s.result 重铺，而运行期间
  // s.result 一直是空的，秒表写进 .tr 会被下一帧抹掉。
  d.innerHTML = '<span class="tn"></span> <span class="ta"></span>'
    + ' <span class="tr"></span> <span class="tt"></span>';
  d.querySelector(".tn").textContent = t.name;
  d.querySelector(".ta").textContent = t.args ? "(" + t.args + ")" : "";
  const tr = d.querySelector(".tr");
  tr.textContent = t.result ? "\u2192 " + t.result : "";
  if (bad) tr.classList.add("bad");
  // dur 只在段模型里定格过才有（运行中由 chatTool 直接写节点）
  if (t.dur) d.querySelector(".tt").textContent = fmtToolDur(t.dur);
  d._tip = t.name + (t.args ? "(" + t.args + ")" : "")
           + (t.result ? " \u2192 " + t.result : "");
  d.title = d._tip;
  d.addEventListener("click", () => {
    d.classList.toggle("expanded");
    d.title = d.classList.contains("expanded") ? "点击收起" : (d._tip || "");
  });
  return d;
}

/**
 * 毫秒 → 一行短串：`8s` / `1m20s` / `1h05m`。
 *
 * 工具行是等宽窄行，耗时要能一眼扫到又别占地方，所以超过一分钟才进位。
 * 不叫 fmtDur：35-task.js 已有一个同名函数（中文「12 秒」），同页面加载
 * 会互相覆盖，谁在后谁生效。
 */
function fmtToolDur(ms) {
  const sec = Math.max(0, Math.round((Number(ms) || 0) / 1000));
  if (sec < 60) return sec + "s";
  const m = Math.floor(sec / 60);
  const r = sec % 60;
  if (m < 60) return r ? m + "m" + (r < 10 ? "0" : "") + r + "s" : m + "m";
  return Math.floor(m / 60) + "h" + (m % 60) + "m";
}

function toolBase(p) {
  const s = String(p == null ? "" : p);
  const i = Math.max(s.lastIndexOf("/"), s.lastIndexOf("\\"));
  return i >= 0 ? s.slice(i + 1) : s;
}

function toolCut(s, n) {
  const t = String(s == null ? "" : s);
  return t.length > n ? t.slice(0, n) + "…" : t;
}

function toolArgsBrief(name, args) {
  if (!args || typeof args !== "object") return "";
  const g = (k) => (args[k] == null ? "" : String(args[k]));
  switch (name) {
    case "read_file":
      return toolBase(g("path")) + ":" + (g("offset") || "1") + "+" + (g("limit") || "500");
    case "search_text": {
      const out = [toolCut(g("pattern"), 60)];
      if (g("path")) out.push("@ " + g("path"));
      if (g("glob")) out.push("[" + g("glob") + "]");
      return out.join(" ");
    }
    case "find_files":
      return g("name") + " @ " + g("path");
    case "outline":
      return g("path");
    case "recent_files":
      return (g("minutes") || "120") + " 分钟 @ " + (g("path") || "工作区");
    case "list_dir":
      return g("path") + (args.recursive ? "（递归 " + (g("depth") || "3") + " 层）" : "");
    case "edit_file":
    case "write_file":
      return toolBase(g("path"));
    case "run_command":
      return toolCut(g("cmd"), 80);
    case "web_search":
      return toolCut(g("query"), 60);
    case "fetch_url":
      return toolCut(g("url"), 80);
    default:
      return toolCut(JSON.stringify(args), 120);
  }
}


/* ===== 同上，从 svn BASE 恢复 ===== */
/**
 * 日志区顶部那条「加载更早」。
 *
 * `existing` 是上一次建的那颗：增量重铺时就地改文案、不换节点 —— 用户可能正压
 * 在它上面，或正在等这一页的回包。
 */
function mkLoadMore(tab, log, existing) {
  if (!log) return null;
  const left = Math.max(0, tab.uiStart || 0);
  if (!left) {
    if (existing && existing.parentNode === log) existing.remove();
    if (tab.loadMore === existing) tab.loadMore = null;
    return null;
  }
  let row = existing;
  if (!row) {
    row = document.createElement("div");
    row.className = "row load-more";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.addEventListener("click", () => loadOlder(tab));
    row.appendChild(btn);
    row._btn = btn;
    log.insertBefore(row, log.firstChild);
  }
  const btn = row._btn || row.querySelector("button");
  const txt = "加载更早的 " + Math.min(UI_PAGE_MESSAGES, left) + " 条（还有 " + left + " 条）";
  if (btn && btn.textContent !== txt) btn.textContent = txt;
  if (btn) btn.disabled = false;
  tab.loadMore = row;
  return row;
}

function restoreViewport(snap) {
  if (!snap || !snap.box || !snap.box.isConnected) return;
  const b = snap.box;
  if (!b.clientHeight) return;                 // 还没布局上，量了也没意义
  // 用户自己动手了：不抢他的位置（打点在动 DOM 之后也要算，宁可多让）
  const ua = snap.tab && snap.tab._userScrollAt;
  const drift = b.scrollTop - snap.top;
  // 取证：把两个时钟的原始值一起记下来。`ua` 来自 performance.now（约 1e6），
  // `snap.at` 来自 Date.now（约 1.7e12）—— 真按这个比，守卫恒为假。
  if (ua != null && ua >= snap.at - 16) {
    rtScroll("scroll.restore", "守卫拦下：用户动过", {
      path: "skip", drift: Math.round(drift), ua: Math.round(ua), at: snap.at,
    });
    return;
  }
  if (Math.abs(drift) <= b.clientHeight) return;   // 一屏内属正常重排，别动
  rtScroll("scroll.restore", "按回快照", {
    path: "apply", drift: Math.round(drift), ch: b.clientHeight,
    ua: ua == null ? -1 : Math.round(ua), at: snap.at,
  });
  setBoxTop(b, snap.top, "restore");
}


/* ===== 同上，从 svn BASE 恢复 ===== */
/** 往回翻一页。游标是后端的**绝对下标**（tab.uiStart），追加新消息也不会错位。 */
async function loadOlder(tab) {
  if (!tab || !tab.box || tab.uiLoading) return;
  const before = tab.uiStart || 0;
  if (!before) return;
  tab.uiLoading = true;
  const btn = tab.loadMore && tab.loadMore.querySelector("button");
  if (btn) { btn.disabled = true; btn.textContent = "加载中…"; }
  try {
    const r = await api("/api/session?sid=" + encodeURIComponent(tab.sid)
      + "&before=" + before + "&tail=" + UI_PAGE_MESSAGES, undefined, { ws: tab.ws });
    // 拼到历史头部，保位交给行引擎：它记下动之前的整高（anchorH），按差量补
    // scrollTop —— 比手写「离底多远」准，行高变化也算得进去，而且不用裸写
    // scrollTop（以前那写法会被 scroll 监听当成用户上翻，把自动跟随关掉）。
    paintRecords((r && r.history) || [], tab, true);
    tab.uiStart = (r && r.ui && r.ui.start) || 0;
    tab.uiTotal = (r && r.ui && r.ui.total) || tab.uiTotal;
    paintLoadMore(tab);
  } catch (e) {
    if (typeof toast === "function") toast("加载更早的消息失败：" + e.message, true);
    paintLoadMore(tab);
  } finally {
    tab.uiLoading = false;
  }
}

/** 顶部那条「加载更早的 N 条」：只在还有更旧的时才出现（节点由行引擎的 makeMore 管）。 */
function paintLoadMore(tab) {
  if (!tab || !tab.box) return;
  const st = chatTabSt(tab);
  st.histMore = mkLoadMore(tab, tab.box, st.histMore);
}

// ---------------------------------------------------------------------------
// 卡顿归因：handleEvent 是每个流式事件都进的同步主循环，一次处理几十条事件
// 就能跑出几秒。包一层，不改函数体（它 return 点多，逐个插一定会漏）。
// ---------------------------------------------------------------------------
(function () {
  const raw = handleEvent;
  handleEvent = function (h, obj) {
    const self = this, args = arguments;
    return rtCur("eve", function () { return raw.apply(self, args); });
  };
})();
