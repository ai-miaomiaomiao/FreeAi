// 多标签页会话
// ---------------------------------------------------------------------------
// 每个会话一个独立面板（消息区 + 输入框 + 发送按钮 + 压缩按钮）。
// 切换标签只是 display 切换，**不重建 DOM**，所以：
//   · A 标签正在流式生成，切到 B 发消息，A 的流不会断
//   · 每个标签有自己的 AbortController，「停止」只停自己那个
//   · 后台标签生成完，切回去内容就在那儿
//
// 与「多个浏览器标签页」的区别：那是不同进程、互不知情；这里是同一页面内
// 的多个会话视图，共用 token 和 WebSocket/SSE 通道。
//
// 后端要点：发消息必须带 sid（见 web_agent._sess_for），否则全写进全局
// active 会话，两个标签会互相覆盖。

// 标签栏容器（index.html 里 composer 上方那个 div）
function tabBarEl() {
  return $("sessTabs");
}

/**
 * 「会滚消息区的按键」名单（25-tabs.js 的 scroll 监听用它判断真实输入）。
 *
 * 只收真的能让容器滚动的键：翻页、行移、Home/End、空格（焦点不在输入框时）。
 * 不收的方向键上下 —— 焦点在消息区里的链接/按钮上时它也会滚，但更多时候
 * 是在别处按的，误当「用户上翻」会把自动跟随打死。宁可少收。
 */
const SCROLL_KEYS = new Set([
  "PageUp", "PageDown", "Home", "End", " ", "Spacebar",
]);

// 面板堆叠容器：所有会话面板都在这里，只显示当前那个
function panelsEl() {
  return $("sessPanels");
}

// 会话在当前工作区里的唯一键。会话是**按工作区**存的，不同工作区里
// 都会出现 s1 / s2 这种编号，只拿 sid 当 key 会让两个面板互相覆盖。
function tabKey(sid, ws) {
  return (sid || "") + "@" + (ws || S.workspace || "");
}

// 取当前活动标签
function activeTab() {
  return S.tabs[S.activeSid] || null;
}

// 「↓ 回到底部」的显隐。真源只有 t.autoScroll：false（人手上翻）才露出来。
// 别在这里再量一次 scrollHeight —— 那正是 ensureTab 里
// 「一帧最多量一次」要避免的强制同步布局，而同一个结论下面已经算过了。
function paintSessDown(t) {
  if (!t || !t.downBtn) return;
  t.downBtn.classList.toggle("hidden", t.autoScroll !== false);
}

// 确保某个会话有面板。返回 tab 对象。
// 刻意不预先创建全部会话的面板：会话可能几十个，每个都要建 DOM 太浪费。
function ensureTab(sid, title, ws) {
  if (!sid) return null;
  ws = ws || S.workspace || "";
  const key = tabKey(sid, ws);
  let t = S.tabs[key];
  if (t) return t;

  const panels = panelsEl();
  if (!panels) return null;

  const box = document.createElement("div");
  box.className = "sess-panel";
  box.dataset.sid = sid;
  box.dataset.ws = ws;

  // 只建消息区，不建输入框：底部共用 index.html 里那一套 composer。
  // 早先的版本给每个标签各建一套简化输入区，代价是附件/截图/复制这些按钮
  // 全丢了，而且底部一长条输入框占掉了消息区高度。输入区跟会话无关，
  // 共用一套、按钮作用于当前标签就够。
  const panel = document.createElement("div");
  panel.className = "sess-body";

  // 待办清单常驻在消息区**上方**：它必须一直在视野里 ——
  // 以前做成聊天流里的一张卡片，任务跑上十几轮就滚出屏幕了，
  // 而"还剩什么没做"恰恰是那时最想看的。
  // 不放进 box（box 是滚动容器），所以不会跟消息一起滚走。
  const dock = document.createElement("div");
  dock.className = "todo-dock hidden";
  panel.appendChild(dock);

  panel.appendChild(box);

  // 「↓ 回到底部」：和任务台 #dtDown（37-detached.js:1254）同一套 —— 贴底时藏着，
  // 往上翻离开底部才露出来，点它跳回最新并把跟随重新打开。
  // 挂 sess-body 而不是 box：box 是滚动容器，按钮会跟着消息一起滚走。
  const down = document.createElement("button");
  down.className = "sess-down hidden";
  down.title = "跳到最新（恢复自动跟随）";
  down.textContent = "↓";
  down.addEventListener("click", () => {
    // force=true：无条件置 autoScroll=true（见 30-chat.js 的 scrollToBottomTo）
    scrollToBottomTo(t, true);
    paintSessDown(t);
    // 和任务台一致：跳完把焦点还给输入框，接着就能打字
    const ip = document.getElementById("input");
    if (ip) ip.focus();
  });
  panel.appendChild(down);

  panels.appendChild(panel);

  t = {
    sid, ws, key, title: title || sid,
    box, panelEl: panel, downBtn: down,
    // 待办：元素、当前条目、展开状态（每个标签各一份，互不干扰）
    todoEl: dock, todoItems: [], todoOpen: true,
    // 输入区统一取 index.html 的全局元素（见 30-chat.js 的 document.getElementById("input")）
    input: null, sendBtn: null,
    running: false, controller: null, autoScroll: true,
    // 历史只铺一次：rendered 标记「这个面板里已经有内容了」，
    // loading 防止同一会话被并发拉两遍（快速连点两个标签时会撞上）。
    // lazy = 这个标签的历史还没被要求加载（默认不开，右键「加载会话历史」才开）。
    // 刷新页面时一堆会话全部拉历史会卡十几秒，所以默认惰性：
    // 打开就显示一个「点右键加载」的占位，想看哪个点哪个。
    rendered: false, loading: false, lazy: true,
    // hidden = 不属于当前工作区，标签栏不画（见 hideTabsOfOtherWs）。
    // 新建的面板一定属于当前工作区，所以初始为 false。
    hidden: (ws || "") !== (S.workspace || ""),
    // 这个会话用的智能体（modes/*.json 的 id）。空 = 用默认模式，
    // 真正的值以会话文件为准（loadHistoryNow 拿到后端返回后会填）。
    agent: "",
  };
  S.tabs[key] = t;
  // 容器反查标签：`scrollBoxToEnd` 排的两帧 rAF 要在这两帧之间读一次
  // 「用户这期间上翻了吗」（见 30-chat.js 的 go），只有容器在手，没有标签。
  box._tab = t;
  if (!S.tabOrder.includes(key)) S.tabOrder.push(key);
  if ((ws || "") === (S.workspace || "")) persistOpenTabs();   // 开着的标签变了 → 记盘

  // 跟随开关 `t.autoScroll` 只有这几个写入点，**不再反推「这一脚是谁踢的」**：
  //
  //   ① 人手上翻 → 关：本文件的 scroll 监听（有真实输入，且 top 变小到
  //      「离底 8px 以上」或「比程序自己写过的位置更靠上」）
  //   ② 人手滚回底部（离底 < 80px）→ 开
  //   ③ 切会话（30-chat.js 的 forceScrollToBottom）→ 无条件置 true
  //   ④ 贴底每帧发现视口已经被拉上去（30-chat.js 的 `pinBoxBottom`）→ 关。
  //      补的是「delta 先于 scroll 事件到」那一帧：那一帧不关，写回底就把人的
  //      滚动吞掉了，人看到的是"往上翻又被拽回来"。
  //
  // 程序性滚动（贴底补齐、ResizeObserver 补滚、视野还原）**完全不参与判定**，
  // 它只让 `_lastTop` 跟着走；方向永远由「真实输入之后的那次 scroll」量出来。
  // 以前靠 `_progTop` 值握手 + `_progAt` 400ms 时间窗去猜谁踢的这一脚 ——
  // 猜漏一脚就永久丢跟随，而且思考期间时间窗被 reasoning 增量反复续期，
  // 用户的滚轮压根进不到主判据（症状：思考中怎么滚都上不去）。
  //
  // 往上翻要求「真实输入」：wheel / touchmove / 翻页键打过序号（不会像时间窗那样
  // 被主线程阻塞冲淡，见 `markUserScroll`），或者刚按过鼠标（拖滚动条）；
  // 往下到底则是无条件的 —— 见下面 scroll 监听两条判据。
  // 只剩 pointerdown（拖滚动条）用：wheel / 触摸 / 翻页键走 `_userSeq` 序号，
  // 不看时间窗。拖拽只有按下那一次打点，没有序号可加（见上面那段）。
  const USER_SCROLL_WINDOW = 250;
  const nowP = () => (typeof performance !== "undefined" && performance.now)
    ? performance.now() : Date.now();

  // `dy`：这次输入本身知不知道方向 —— -1 上、1 下、0 不知道（触摸 / 拖滚动条
  // 只打点，方向等紧随其后的 scroll 事件里量）。
  //
  // 上滚要**当场**关跟随：wheel 先于 scroll 触发，同一帧里 30-chat.js 的贴底
  // 可能排在本次 scroll 之前，等 scroll 才关就还是会拽回去一下。
  // 已经在底部时不当场关 —— 那里没有可滚空间，滚不出 scroll 事件，
  // 没人能把这个 false 恢复回来，一关就是永久的。
  const markUserScroll = (dy) => {
    t._userScrollAt = nowP();
    // 序号版打点，给「人手上翻」用：`_userScrollAt` 是时刻，主线程被后台会话的
    // 流式占住超过窗口就过期，判据随之失效。序号只增，由真正读它的那一侧
    // （30-chat.js 的 `userPulledUp`、下面 scroll 监听）把 `_pinSeq` 追平来"用掉"。
    box._userSeq = (box._userSeq || 0) + 1;
    if (dy !== -1) return;
    if (t.autoScroll === false) return;   // 已经停了就不再量（wheel 是高频事件）
    if (box.scrollHeight - box.scrollTop - box.clientHeight >= 80) {
      t.autoScroll = false;
      // 当场露按钮：wheel 先于 scroll 触发，等下一次 scroll 再刷就慢半拍，
      // 人要往上翻完才看见入口。
      paintSessDown(t);
    }
  };
  box.addEventListener("wheel", (ev) => {
    // deltaY > 0 = 往下滚（看更新），< 0 = 往上滚；横向滚轮只打点不判方向
    markUserScroll(!ev.deltaY ? 0 : (ev.deltaY < 0 ? -1 : 1));
  }, { passive: true });
  box.addEventListener("touchmove", () => markUserScroll(0), { passive: true });
  // 桌面端拖滚动条不产生 wheel / touchmove，只有 pointerdown。
  // **只记位置、不碰 `_userScrollAt`**：点一下空白处（选文字、点按钮）不该打开
  // 「用户上翻」的 250ms 窗口 —— 开着的话，紧接着内容变矮（md 从半截表格变完整、
  // trimMessages 裁剪）让浏览器夹小 scrollTop，那次 `dy<0` 就被判成人手上翻，
  // 跟随被永久关掉，之后内容再长、视口不动 = 用户说的「往上滚、钉不住底」。
  // 真拖滚动条时由下面 ② 的 `_pointerAt` 认，效果不变。
  box.addEventListener("pointerdown", () => { box._pointerAt = nowP(); }, { passive: true });
  box.addEventListener("keydown", (ev) => {
    // 只有这几类键真的会滚；其它按键（含输入法）一律不算。
    // 输入框不在 box 里（共用 composer），所以这里的 keydown 一定是消息区上的。
    if (!SCROLL_KEYS.has(ev.key)) return;
    markUserScroll(ev.key === "PageUp" || ev.key === "Home" ? -1 : 1);
  });

  // 方向判定。rAF 合并 + 一帧最多量一次：一次滚动会连发十几个 scroll 事件，
  // 每个都读 scrollHeight/clientHeight 是强制同步布局，连续划动就一顿一顿。
  let scrollTick = false;
  box.addEventListener("scroll", () => {
    if (scrollTick) return;
    scrollTick = true;
    requestAnimationFrame(() => {
      scrollTick = false;
      const top = box.scrollTop;
      const prev = box._lastTop == null ? top : box._lastTop;
      box._lastTop = top;        // 程序性滚动也更新：方向只跟"上一帧在哪"有关
      const dy = top - prev;
      if (!dy) return;
      const gap = box.scrollHeight - top - box.clientHeight;
      // ① 往下滚到了底 → 无条件开跟随。不看人手打点：程序滚到底只发生在
      //    autoScroll 已经为 true 的时候，这条等于没变化；而触摸惯性（fling）
      //    常常滚过 250ms 窗口才到底，要求打点就会「滚到底了却不跟随」。
      if (dy > 0) {
        if (gap < 80 && t.autoScroll !== true) {
          t.autoScroll = true;
          // 恢复跟随这一下才清「程序写到哪」的记账：关跟随期间内容可能变短了，
          // 旧落点比新落点更靠下，留着会让 `pinBoxBottom` 立刻把这次"滚到底"
          // 误判成人手上翻（见 userPulledUp）。流式中每帧写底也会 dy>0，
          // 那种情况不能清 —— 清了判据就隔一帧瞎一次。
          box._pinTop = null;
          paintSessDown(t);
        }
        return;
      }
      // ② 往上滚 → 关跟随，但**必须**是真实输入触发的：内容变矮（交付时清正文、
      //    删气泡）会让浏览器把 scrollTop 夹小，那也是一次 dy<0，当成"用户上翻"
      //    就会把跟随永久关掉。
      // 真实输入：滚轮 / 触摸 / 翻页键打过的序号还没被贴底那边追平，或者刚按过
      // 鼠标（拖滚动条 —— 它只打 `_pointerAt` 不进序号，见上面 pointerdown 那段）。
      // 序号这里读过就追平：这次 dy<0 不是人手上翻的话（内容变矮被夹），别把打点
      // 留到下一次 clamp 里冒名。
      const pa = box._pointerAt;
      const byPointer = pa != null && nowP() - pa <= USER_SCROLL_WINDOW;
      const bySeq = (box._userSeq || 0) > (box._pinSeq || 0);
      box._pinSeq = box._userSeq || 0;
      const byInput = byPointer || bySeq;
      // 没有真实输入就不是人手上翻：内容变矮被浏览器夹小 scrollTop（交付时清正文、
      // trimMessages 裁剪）、pinBoxBottom 每帧校正、ResizeObserver 补滚，都会让
      // top 变小，这些都不算。
      if (!byInput) return;
      // 有真实输入时**不看 `_progAt`**：贴底跟随期间 `setBoxTop` 每写一次就把它刷成
      // 「刚刚」（间隔≈0ms），拿它早退等于流式中把滚轮一律吞掉 —— 人往上翻、下一帧
      // 又被写回底。delta 间隔超过 120ms（等工具、长停顿）时才偶尔进得来，所以症状
      // 是「有时候能滚、有时候滚不动」。
      //
      // 贴底时上滚没有可滚空间，无条件关会让人轻轻动一下就永久失去跟随；
      // 可贴底状态的 gap≈0，只认 `gap >= 80` 等于这个开关在流式中永远关不掉。
      // 所以再加一条：确实被拉到程序自己写的位置（`_pinTop`，由 `setBoxTop` 记账）
      // 上方去了，也算人手上翻。
      const pin = box._pinTop;
      const pulledUp = pin != null && top < pin - 4;
      // 取证：人手这一下被认成什么样。ptr/seq 说明「有没有认出是人」，
      // pulled 说明「有没有认成上翻」，auto 是这一刻的跟随开关 ——
      // 三者一对就能分清是判据没认出人，还是认出来了又被贴底写回底。
      rtScroll("scroll.human", "人手滚动", {
        path: "human", dy: Math.round(dy), gap: Math.round(gap),
        ptr: byPointer ? 1 : 0, seq: bySeq ? 1 : 0, pulled: pulledUp ? 1 : 0,
        auto: t.autoScroll !== false ? 1 : 0,
        leave: (box._userSeq || 0) - (box._pinSeq || 0),
      });
      if ((gap >= 8 || pulledUp) && t.autoScroll !== false) {
        t.autoScroll = false;
        paintSessDown(t);
      }
    });
  }, { passive: true });

  updateTabBar();
  return t;
}

// 用户**主动**切会话时用这个，别直接调 switchTab：
// 左侧视图一律回到文件树（"切会话进 file"），让人一眼看到这个会话对着的代码。
//
// 为什么只包入口、不写进 switchTab 本体：switchTab 还被一堆**程序化**路径调用
// —— closeTab 关标签后自动选下一个（:226）、openAllTabs 挑目标（:642）、
// 首屏恢复（10-login.js:251）、切工作区（20-workspace.js 的 applyWorkspace）。
// 那些地方切视图会当场把用户/存档里的现场冲掉：在 Logcat 面板关掉一个标签，
// 面板自己跳回文件树，就是这类越权的典型症状。
//
// 刻意**不写盘**（不调 rememberView）：save.json 的 view 仍然只记用户最后点
// 活动栏那一格，所以首屏与切工作区照旧恢复上次的视图，只有"切会话"这一下
// 临时落到文件树。两者语义不同，别合并。
//
// 独立窗口（?detached=log / board）没有活动栏，切视图无意义，直接放过 ——
// 与 00-core.js 的写闸、10-login.js 首屏的判断同源。
//
// 这里**不要**判 `VIEW_META.files`：VIEW_META 是 50-views.js 的 `let`，本文件
// 更早加载，`typeof` 在 TDZ 里一样抛 ReferenceError（check_frontend.js 的 ③ 能
// 抓到）。而且没必要 —— switchView 自己第一行就是 `if (!VIEW_META[name]) return;`，
// 名字没注册时它静默返回，比在调用方猜一遍更准。
function switchTabByUser(key) {
  if (typeof switchView === "function"
      && !(typeof DETACHED_LOG !== "undefined" && DETACHED_LOG)
      && !(typeof DETACHED_BOARD !== "undefined" && DETACHED_BOARD)) {
    // switchView 会碰 $("activity")：DOM 还没就绪时宁可只切会话，也不能让
    // 点击直接抛异常变成"点了没反应"。
    try { switchView("files"); } catch (e) { console.warn("切会话时切文件树失败", e); }
  }
  // 用户"主动点开一个会话"（标签栏 / 会话弹窗 / 待办跳转 / 任务台）和任务台左栏
  // 点会话要同一个体感。任务台在 dtOpenSession 里置 `DT.chat.forceBottom = true`
  // （37-detached.js:2966 —— 置位后 dtLoadHistory 只要最新一页、dtPaintChat 强制
  // 贴底，铺完即清），主界面这里对应两件事：
  //
  //   ① 清 lazy → 让 switchTab 命中 `needPaint && !t.lazy` → loadTabHistory →
  //      paintHistoryInto 自己拉历史（条数是同一口径：UI_TAIL_MESSAGES = 20，
  //      37-detached.js 的 DT_PAGE = 20）。只对没渲染过的清：渲染过的清不清都走
  //      同一条分支，白多一次请求。新建会话（newSessionInWorkspace）是
  //      rendered = true，靠这个判断顺带避开「新会话明明没历史还要多拉一次」。
  //   ② 置 autoScroll = true → 无条件恢复跟随。这一条才是「点一下就回到底」的
  //      来源：switchTab 尾部那次贴底判的是 `t.autoScroll !== false`，上翻过的
  //      标签（autoScroll = false）切回来会停在原位、↓ 按钮还亮着，用户看到的就是
  //      「点了没回到底」。任务台的 forceBottom 同样不看用户此前翻到哪。
  //
  // 只作用于**用户点到的那个标签**：程序性切换（openAllTabs / applyWorkspace /
  // loadCurrentSession）不走本函数，所以后台标签各自翻到的位置不会被抹掉。
  if (key) {
    const t = S.tabs[key] || S.tabs[tabKey(key, S.workspace)];
    if (t) {
      if (!t.rendered) t.lazy = false;
      t.autoScroll = true;
    }
  }
  return switchTab(key);
}

// 切到某个会话。不重建，只切 display。
// key 是 tabKey(sid, ws) —— 调用方可以只给 sid（等价于当前工作区那个），
// 也可以直接给 key。
// 第二个形参 keepScroll 已于 2026-12-09 删掉：它唯一的消费者是下面那次「切过去
// 滚到底」，而那处现在改成只在自己跟随态下跳一次。5 个调用点从来都是单参调用。
function switchTab(key) {
  if (!key) return;
  const t = S.tabs[key] || S.tabs[tabKey(key, S.workspace)];
  if (!t) return;
  key = t.key;
  const sid = key;

  // 这个标签属于别的工作区 → 先把页面活动根静默切过去（文件树、终端、
  // 插件面板跟着走），否则在 B 的会话里干活，右侧树还显示 A 的文件。
  // 用 async 但不 await：切根要读盘，不能卡住点击；面板显示立刻生效。
  // 抑制标志：applyWorkspace 内部会用 switchTab 选标签，那时千万别再折回来，
  // 否则「切根 → 选标签 → 又切根」无限套娃。
  if (!S.wsSwitching && t.ws && S.workspace && t.ws !== S.workspace
      && typeof syncWorkspace === "function") {
    syncWorkspace(t.ws);
  }

  S.activeSid = sid;
  // 思考框的停靠位是所有标签共用的一条：把切走的那个标签的块先归位回它
  // 自己的消息行，否则会显示成「这个会话在思考」。当前这块留着，别闪
  //（见 30-chat.js 的 dockClear）。
  if (typeof dockClear === "function") dockClear(t);
  // 切标签时把排队条换成这个会话自己的（见 30-chat.js 的「发送排队」）
  if (typeof renderQueue === "function") {
    try { renderQueue(); } catch (e) { /* 忽略 */ }
  }

  // 面板显示：只留一个（这段不能因为 prev === sid 就跳过，
  // 否则 loadCurrentSession / openAllTabs 那条路径下永远没人设 active 类）。
  //
  // 只切一个类名，**不碰 display / visibility**：那两者会让隐藏期间的行不参与渲染，
  // 切回来时 scrollHeight 是估高的假值，贴底就贴到假底部再被校正一次（「从第一行
  // 闪到底」）。CSS 里用 z-index 叠放 + 不透明背景把非当前面板盖住（style.css 的
  // .sess-body）。同理，这里也不写任何「归零补偿」——下面 forceScrollToBottom /
  // paintHistoryInto 的既有滚动就够了。
  for (const id of S.tabOrder) {
    const tt = S.tabs[id];
    if (!tt || !tt.panelEl) continue;
    const on = id === sid;
    tt.panelEl.classList.toggle("active", on);
    // 被盖住那层别让 Tab 键走进去（点击已由 pointer-events:none 挡住）。
    // inert 只影响交互，不影响渲染/布局，所以不会把行变成「跳过渲染」。
    try { tt.panelEl.inert = !on; } catch (e) { /* 老浏览器没有就算了 */ }
  }
  updateTabBar();
  // 智能体选择器、待办带都跟着会话走，但它们是**独立面板**的重画：放在首屏
  // 的下一帧做就够了 —— 点下去那一刻标签已经高亮，这两块晚一帧没人看得出来，
  // 省的却是同一帧里的两次整块重排（这帧还要隐藏所有面板、把目标面板显示出来）。
  // 带子上「当前会话默认展开、别的会话折叠」，所以要重画一次，不然要等下一拍
  // 轮询（PD_MS=2s）才更新；pdForget 作废人手动点过的展开/折叠，必须排在最前。
  afterFrame(() => {
    if (S.activeSid !== sid) return;     // 这一帧里又切走了，别去重画别人的面板
    if (typeof pdForget === "function") pdForget();
    if (typeof syncModeBar === "function") syncModeBar();
    if (typeof pdKick === "function") pdKick();
  });

  // ---- 滚动到底 ----
  // 切过去只「一帧到位」：以前这里是 forceScrollToBottom(t, keepScroll)，它走完整档
  // 的 rAF 循环（最多 300ms 每帧校正一次）—— 从一个翻了很久历史的标签切回来，
  // 看到的是内容连续往上掠，而不是一下子到位；它还会把 t.autoScroll 强置 true，
  // 把「这个标签本来上翻着」也一并抹掉。现在主界面的贴底已经全是一次写到位
  // （scrollBoxToEnd 不再分档），这里更不需要循环。
  //
  // 现在只看它自己的跟随状态：跟随才贴，一次写完。而「用户点了这个标签」这个
  // 情形由 switchTabByUser 提前置 `t.autoScroll = true`（见那个函数里 ② 那段
  // 注释），所以点一下必然落到「跟随」这一侧 —— 下面这道判据真正保护的只是
  // **程序性**切换（openAllTabs / applyWorkspace / loadCurrentSession）：那些
  // 不该把后台标签各自翻到的位置抹掉。
  //
  // 首屏那两条路径（paintHistoryInto / paintTail）仍用 forceScrollToBottom ——
  // 那里铺完历史就该在底部，且需要完整档兜「图片、表格晚一拍撑高」。
  const needPaint = !t.rendered && !t.loading;
  if (needPaint && !t.lazy) {
    loadTabHistory(t);      // 铺完历史后 paintHistoryInto 会自己滚
  } else {
    // 惰性标签：不自动拉历史，显示一个占位（点它 / 右键「加载会话历史」才拉）
    if (t.lazy && !t.rendered) showLazyHint(t);
    // 已经铺过历史的标签：把可能残留的占位摘掉（旧版本遗留 / 异步铺完后没清）
    if (t.rendered) hideLazyHint(t);
    // jumpBoxBottom 是无条件写 scrollTop = scrollHeight、内部不看 autoScroll，
    // 所以「跟随态才贴」这条判据必须留在这里：漏掉就会把上翻过的标签也拽到底，
    // ↓ 按钮和它自己的位置就都没了。
    if (t.autoScroll !== false && t.box && typeof jumpBoxBottom === "function") {
      jumpBoxBottom(t.box);
    }
  }
  // 切过来的这个标签可能本来就「停在上翻位置」（在 A 里翻了历史，切到 B 再切回来）：
  // 按钮要按它自己的 autoScroll 立刻归位，不能等下一次滚动才出现。
  paintSessDown(t);
  // 切回来时把底部共用按钮/输入框刷成这个标签的状态：
  // 后台标签跑完时 setBtnRunning 只在「就是当前标签」时才动 UI，
  // 所以切过来的这一刻必须补一次，否则会残留「停止」。
  //
  // 顺序要紧：先 syncComposerEnabled 定「能不能输入」（没工作区就置灰），
  // 再叠「正在生成」的占位文字 —— 反过来的话占位会被 syncComposerEnabled
  // 覆盖成"说点什么…"，看上去像空闲，其实正在生成。
  if (typeof syncComposerEnabled === "function") syncComposerEnabled();
  const sb = document.getElementById("sendBtn"), ip = document.getElementById("input");
  if (sb) {
    sb.classList.toggle("stop", !!t.running);
    sb.textContent = t.running ? "停止" : "发送";
  }
  if (ip) {
    if (t.running && S.workspace) {
      ip.placeholder = "正在生成…（点「停止」可中断）";
    }
    try { ip.focus(); } catch (e) { }
  }

  // 会话区已经是任务台界面（`.board.in-panel`，见 37-detached.js 的 dtEmbedInto）：
  // 点标签就等于让 #bdChat 重铺成那个会话。#sessPanels 已经藏了，不切的话
  // 右栏还停在上一会话 —— 用户点的动作看上去完全没生效。
  if (typeof dtSelect === "function" && t.sid) {
    const bd = $("board");
    if (bd && bd.classList.contains("in-panel")) {
      try {
        const p = dtSelect({ kind: "chat", ws: t.ws, id: t.sid });
        if (p && p.catch) p.catch(() => { /* 切不过去就保持原样 */ });
      } catch (e) { /* 同上 */ }
    }
  }
}

// 关闭标签（只关视图，不删会话）。参数是 tabKey。
function closeTab(key) {
  const t = S.tabs[key];
  if (!t) return;
  key = t.key;

  // 先算好"当前工作区里看得见的标签"，**关之前**的相邻关系才有意义。
  //
  // 这里必须过滤 hidden：S.tabOrder 里还留着别的工作区的标签（会话没销毁，
  // 只是不画出来，见 hideTabsOfOtherWs）。以前直接从 tabOrder 里挑下一个，
  // 就会挑中别的项目的隐藏标签 → switchTab 发现 t.ws 不一样 → syncWorkspace
  // 把整个页面切过去 —— 用户看到的就是"在 A 关掉一个会话，页面自己跳到 B 了"。
  const visible = S.tabOrder.filter((k) => S.tabs[k] && !S.tabs[k].hidden);
  const vi = visible.indexOf(key);

  if (t.running) {
    // 还在生成：先停掉，否则流会往一个已经移除的节点里写
    if (t.controller) { try { t.controller.abort(); } catch (e) { } t.controller = null; }
  }
  if (t.panelEl && t.panelEl.parentNode) t.panelEl.parentNode.removeChild(t.panelEl);
  delete S.tabs[key];
  const i = S.tabOrder.indexOf(key);
  if (i >= 0) S.tabOrder.splice(i, 1);

  if (S.activeSid === key) {
    // 只在同一工作区的可见标签里切；一个都没有就留空（标签栏会显示
    // 「＋ 新建会话」），绝不能因为隔壁项目还有标签就跳过去。
    const rest = visible.filter((k) => k !== key);
    const next = rest[Math.max(0, vi - 1)] || rest[0] || "";
    S.activeSid = "";
    if (next) switchTab(next); else renderTabBar();
  } else {
    updateTabBar();
  }
  persistOpenTabs(true);   // 关掉就是关掉：**立即**写回（防抖会让它在刷新后冒回来）
}

// 重画标签栏
function updateTabBar() { renderTabBar(); }

// 会话标签现在该显示的名字。
//
// 为什么不能直接用 t.title：那是 ensureTab 时**快照**下来的，之后永不更新；
// 而后端的会话名跟着「最新一条用户消息」走，每发一句就刷新一次（见
// agent_llm.Session.append）。不实时取的话同一个会话会同时存在两个名字 ——
// 标签栏还叫「会话 3」，任务台左栏已经是「帮我看看这个 so」。
function tabLiveTitle(t) {
  const s = (S.sessions || []).find((x) => x.id === t.sid);
  return (s && s.title) || t.title || t.sid;
}

// 从后端把**这一个标签**的会话名拉回来（后端每 append 一条用户消息就刷新 title）。
//
// 为什么不直接 loadSessions()：那个会把 S.activeSid 也按后端 active 覆盖掉，
// 而发送途中用户很可能已经切到别的标签了 —— 一次改名不该顺手把活动标签换回去。
async function refreshTabTitle(t) {
  if (!t || !t.sid) return;
  try {
    const r = await api("/api/sessions", undefined, { ws: t.ws || S.workspace || "" });
    for (const s of (r.sessions || [])) {
      const it = (S.sessions || []).find((x) => x.id === s.id);
      // 只改已有的条目：凭空 push 一条缺 messages/tokens 的会把列表页画花
      if (it) it.title = s.title;
    }
    updateTabBar();
  } catch (e) { /* 拉不到就沿用旧名，不影响这一轮 */ }
}

/**
 * 一条会话标签的外壳。**只建一次**，之后由 paintSessTab 改文字和 class。
 *
 * 以前 renderTabBar 是 `bar.innerHTML = ""` 全量重建：十几个标签就是上百个
 * 节点拆了再建，而这行跑在点击之后、历史请求回来之前 —— 切会话那一下的
 * 卡顿主要来自这里（任务台左栏早就是增量改 class 的，所以它顺）。
 * 子节点顺序固定（待答「!」→ 模式图标 → 名字 → 时长 → 停止 → 关闭），有无靠
 * display 切，不增删节点，浏览器也就不会重排整排。时长和停止只在生成中出现，
 * 口径跟任务台左栏的 .bd-time / .bd-stop 一致。
 */
function makeSessTab(key) {
  const d = document.createElement("div");
  d.className = "sess-tab";
  const q = document.createElement("span");
  q.className = "sess-ask";
  q.textContent = "!";
  q.title = "这个会话在等你答题";
  q.style.display = "none";
  // 模式清单还没拿到（/api/modes 慢或失败）就不画：否则一排标签前全挂 💬，
  // 看着像每个会话都跑在同一个模式上，比不画更容易误导
  const ic = document.createElement("span");
  ic.className = "ico";
  ic.style.display = "none";
  const nm = document.createElement("span");
  nm.className = "nm";
  // 已跑多久：只在生成中显示，文本由 paintSessTabTime 按 runT0 算。
  // 节点先建好、之后只改 textContent（理由同上：增删节点会让整排重排）
  const tm = document.createElement("span");
  tm.className = "tm";
  tm.style.display = "none";
  // 停止：停的是**这个标签自己的**会话（stop 的第二参），不是当前前台那个 ——
  // 后台标签还在跑时才最需要它，那时前台根本不是它
  const st = document.createElement("span");
  st.className = "st";
  st.textContent = "■";
  st.title = "停止这个会话";
  st.style.display = "none";
  st.addEventListener("click", (e) => {
    e.stopPropagation();            // 别顺带把这个标签切到前台
    const tt = S.tabs[key];
    if (tt) stop("tab", tt);
  });
  const x = document.createElement("span");
  x.className = "x";
  x.textContent = "×";
  x.title = "关闭这个标签（不影响会话内容）";
  x.addEventListener("click", (e) => { e.stopPropagation(); closeTab(key); });
  d.appendChild(q);
  d.appendChild(ic);
  d.appendChild(nm);
  d.appendChild(tm);
  d.appendChild(st);
  d.appendChild(x);
  d._ask = q;
  d._ico = ic;
  d._nm = nm;
  d._tm = tm;
  d._st = st;
  d.addEventListener("click", () => switchTabByUser(key));
  d.addEventListener("auxclick", (e) => { if (e.button === 1) closeTab(key); });  // 中键关闭
  // 右键菜单：加载历史 / 关闭
  d.addEventListener("contextmenu", (e) => openSessTabMenu(e, key));
  return d;
}

/** 把一条标签的数据刷到它已经存在的节点上。写法上只碰值变了的字段。 */
function paintSessTab(d, key, t) {
  const active = key === S.activeSid;
  if (d.classList.contains("active") !== active) d.classList.toggle("active", active);
  // 名字 / 模式 / 在跑 / 在等人答题：判据与弹窗、任务台共用一份（00-core.js sessMeta）
  const meta = sessMeta({
    id: t.sid,
    title: tabLiveTitle(t),
    agent: t.agent,
    running: t.running,
    ask: !!(S.asks && S.asks.has(sessAskKey(t.sid, t.ws))),
  });
  // 并行工作区：不同工作区的会话并排显示，悬停能看到属于哪个项目
  const tip = meta.name + (meta.mode.name ? " · " + meta.mode.name + "模式" : "") +
    (t.ws ? "\n" + t.ws : "");
  if (d.title !== tip) d.title = tip;

  // 模型在等用户答题：标一颗「!」。以前只有任务台左栏看得出来，用户坐在这排
  // 标签上根本不知道别的会话在等他，只能干等到超时
  const askShow = meta.ask ? "" : "none";
  if (d._ask.style.display !== askShow) d._ask.style.display = askShow;

  const icShow = meta.mode.name ? "" : "none";
  if (d._ico.style.display !== icShow) d._ico.style.display = icShow;
  if (meta.mode.name) {
    const ch = meta.mode.icon || "💬";
    if (d._ico.textContent !== ch) d._ico.textContent = ch;
    const it = meta.mode.name + "模式";
    if (d._ico.title !== it) d._ico.title = it;
  }

  // 后台标签还在生成 → 名字前加个转圈提示，否则用户不知道它没结束
  const nm = (meta.running ? "● " : "") + meta.name;
  if (d._nm.textContent !== nm) d._nm.textContent = nm;

  // 生成中才显示时长与停止（口径同任务台左栏：running 为假就一起收起）。
  // 显隐这一下必须在这里做：settle 之后没人会再调 paintSessTab，
  // 只靠节拍的话按钮会留在屏幕上直到下一次重画
  const show = meta.running ? "" : "none";
  if (d._tm.style.display !== show) d._tm.style.display = show;
  if (d._st.style.display !== show) d._st.style.display = show;
  if (meta.running) paintSessTabTime(d, t);
}

/** 把「这一轮跑了多久」写到标签上。起点由 setBtnRunning 按 running 边沿维护。 */
function paintSessTabTime(d, t) {
  if (!d || !d._tm) return;
  const s = fmtDur(Math.max(0, Date.now() - (t.runT0 || Date.now())));
  if (d._tm.textContent !== s) d._tm.textContent = s;
}

// 生成中的标签逐秒走时长。**一条**定时器扫账本，只改 textContent 和已有节点的
// 显隐，不重建、不重排；没有正在跑的标签时第一圈就返回（绝大多数时间都这样）。
let TAB_TIME_TIMER = 0;
function tickTabTimes() {
  const bar = tabBarEl();
  const els = bar && bar._tabEls;
  if (!els || !els.size) return;
  for (const pair of els) {
    const key = pair[0], d = pair[1];
    const t = S.tabs[key];
    if (!t || !t.running) continue;   // 空闲标签连 fmtDur 都不调
    paintSessTabTime(d, t);
  }
}
function ensureTabTimeTimer() {
  if (TAB_TIME_TIMER) return;
  TAB_TIME_TIMER = setInterval(tickTabTimes, 1000);
}
ensureTabTimeTimer();

function renderTabBar() {
  const bar = tabBarEl();
  if (!bar) return;
  // key → 节点，存在容器上：这是"上次画成什么样"的账本，也是增量的依据。
  const els = bar._tabEls || (bar._tabEls = new Map());
  const seen = new Set();
  let prev = null;
  for (const key of S.tabOrder) {
    const t = S.tabs[key];
    if (!t) continue;
    // 别的工作区来的标签只在它自己的项目里显示（见 hideTabsOfOtherWs）：
    // 会话本身还在后台跑，这里只是不画出来
    if (t.hidden) continue;
    seen.add(key);
    let d = els.get(key);
    if (!d) { d = makeSessTab(key); els.set(key, d); }
    paintSessTab(d, key, t);
    // 位置对不上才动 DOM（顺序由 S.tabOrder 决定，拖拽/切工作区会变）
    const want = prev ? prev.nextSibling : bar.firstChild;
    if (d !== want) bar.insertBefore(d, want || null);
    prev = d;
  }
  // 关掉的、被 hidden 掉的：从账本和 DOM 里一起摘
  for (const pair of Array.from(els)) {
    const key = pair[0], d = pair[1];
    if (seen.has(key)) continue;
    els.delete(key);
    if (d.parentNode === bar) bar.removeChild(d);
  }

  // 这里以前挂过一颗「全部关闭」：标签一多就占地方，还容易误点把整排关光。
  // 批量关的入口在右键菜单里 —— 「关闭」/「关闭其他」两下就到，且作用范围
  // 同样是当前工作区可见的标签（见 openSessTabMenu）。

  // 一个标签都没画出来（全关光了 / 只剩别的项目的隐藏标签）→ 给一个「＋ 新建会话」。
  // 以前这种情况标签栏是**一片空白**：用户得先点顶部「会话」，再点弹窗里的 ＋，
  // 才知道怎么开新会话。标签栏空着就该自带出口。
  const add = bar.querySelector(".sess-tab-add");
  if (!seen.size) {
    if (!add) {
      const a = document.createElement("div");
      a.className = "sess-tab sess-tab-add";
      a.textContent = "＋ 新建会话";
      a.title = "在当前工作区新建一个会话";
      a.addEventListener("click", () => { newSessionInWorkspace(); });
      bar.appendChild(a);
    }
  } else if (add) {
    add.parentNode.removeChild(add);
  }
}

// 在**当前工作区**新建一个会话并开成标签。
// 会话弹窗的「＋」和标签栏空状态那个按钮共用这一份 —— 两边各写一遍迟早跑偏
// （弹窗那份就是漏了 ws，多工作区时把会话建到了别的工作区）。
// 关键：请求带上 S.workspace（见 00-core.js api 的 opts.ws），后端把它建在
// 这个工作区的 .ai/ 里；回包里的 ws 才是标签的真实归属（别拿 S.workspace 猜）。
async function newSessionInWorkspace() {
  const ws = S.workspace || "";
  if (!ws) { toast("还没有工作区，先在顶部选一个目录", true); return null; }
  let r;
  try {
    // 显式传 ws：请求可能因为用户手快而在切工作区途中发出，
    // 只靠 api() 的默认值会落到"当时的活动根"上。
    r = await api("/api/sessions/new", { ws }, { ws });
  } catch (e) {
    toast("新建失败：" + e.message, true);
    return null;
  }
  const targetWs = r.ws || ws;
  // 回包里的 sessions 是**后端建会话那个工作区**的列表。若它跟当前活动根
  // 不是同一个（切工作区的竞态），别拿它覆盖当前列表，否则会话列表会串。
  if (targetWs === (S.workspace || "")) S.sessions = r.sessions || S.sessions;
  const t = ensureTab(r.id, tabTitleFor(r.id), targetWs);
  if (t) {
    // 新会话继承当前选的模式："切成聊天后连开三个会话"不用每次重选。
    if (typeof currentAgent === "function") t.agent = currentAgent();
    S.activeSid = t.key;
    // 新会话本来就没有历史：别让 loadTabHistory 再去拉一次
    t.box.innerHTML = "";
    t.rendered = true;
    t.lazy = false;
    if (typeof hideLazyHint === "function") hideLazyHint(t);
    t.running = false;
    t.controller = null;
    // 请求期间用户可能已经切到别的工作区（切根要读盘，有几百毫秒窗口）：
    // 那就把它留着但隐藏 —— 不能把 A 新建的标签画到 C 的标签栏里，
    // 更不该为了显示它把整个页面拽回 A。
    t.hidden = targetWs !== (S.workspace || "");
    if (t.hidden) {
      S.activeSid = "";
    } else {
      switchTabByUser(t.key);
      setBtnRunning(false, t);
    }
  }
  persistOpenTabs();
  // 标签栏可能正处在"全关光、只剩一颗 ＋ 新建会话"的状态：
  // switchTab 只切面板显示，标签没重画的话那颗 ＋ 还在，用户会以为点了没反应。
  renderTabBar();
  return t;
}

// 销毁某个工作区的全部标签面板（只清自己那批，别的项目的一个不动）。
// 退出工作区 / 重登时用；切工作区**不用**它 —— 真并行要求两个项目的
// 会话面板同时活着（否则切回去历史全丢、还在跑的流也断了）。
function resetTabsOfWs(ws) {
  for (const key of S.tabOrder.slice()) {
    const t = S.tabs[key];
    if (!t || (t.ws || "") !== (ws || "")) continue;
    if (t.controller) { try { t.controller.abort(); } catch (e) { } }
    if (t.panelEl && t.panelEl.parentNode) t.panelEl.parentNode.removeChild(t.panelEl);
    delete S.tabs[key];
    const i = S.tabOrder.indexOf(key);
    if (i >= 0) S.tabOrder.splice(i, 1);
  }
  if (S.activeSid && !S.tabs[S.activeSid]) S.activeSid = "";
  renderTabBar();
  // 只清当前工作区的存档：别的项目那边的 openTabs 不该被这次退出连带抹掉。
  if ((ws || "") === (S.workspace || "")) persistOpenTabs();
}

// 销毁所有标签面板。只有"整个会话体系换掉"时才该用（登录、换账号）。
// 切工作区以前调它，结果 A 的面板连带流一起没了 —— 现在改用 resetTabsOfWs。
function resetAllTabs() {
  for (const key of S.tabOrder.slice()) {
    const t = S.tabs[key];
    if (t && t.controller) { try { t.controller.abort(); } catch (e) { } }
    if (t && t.panelEl && t.panelEl.parentNode) t.panelEl.parentNode.removeChild(t.panelEl);
  }
  S.tabs = {};
  S.tabOrder = [];
  S.activeSid = "";
  renderTabBar();
}

// 把某个标签的历史铺进它自己的消息区。
//
// 为什么要这一步：以前不管在哪个标签点「切过去」，都是先 switchTab（面板立刻
// display:flex）再 renderMessages —— 铺历史的这几十上百毫秒里，用户看到的是
// 一个刚展开、还空着的面板，紧接着内容"啪"地全出来。体感就是"切会话很卡"。
// 现在改成先在这个（还隐藏着的）面板里把历史渲染完，再切显示，中间态看不见。
//
// 注意 renderMessages 是同步的：它操作的是"当前活动容器"（msgBox 这个 Proxy），
// 所以必须临时把 S.activeSid 指过去、渲染完再还原，绝不能 await 夹在中间 ——
// 一旦让出主线程，别的代码（后台标签的流事件、用户再点一次）就会把消息写错地方。
function loadTabHistory(tab) {
  if (!tab || tab.rendered || tab.loading) return;
  // 历史由 #bdChat 自己拉：会话区已内嵌任务台（见 37-detached.js 的 dtEmbedInto），
  // 真正铺消息的是 dtSelect → dtLoadHistory。这里只把标记翻转过来，表示"这个标签
  // 已经交给任务台了"，别再去铺 #sessPanels 里那套已经藏掉的面板。
  // 以前这里是 paintHistoryInto(tab)：那套 DOM 现在仍能工作，但没有任何人看得见，
  // 白铺一屏节点还会跟 #bdChat 抢同一个会话的渲染顺序。
  tab.loading = true;
  tab.rendered = true;
  tab.lazy = false;
  hideLazyHint(tab);
  tab.loading = false;
}

// 惰性标签的占位：告诉用户历史没加载、怎么加载。
// 只放一次（lazyHint 标记），避免每次切过来都重新插一个。
function showLazyHint(t) {
  if (!t || !t.box || t.lazyHint) return;
  t.lazyHint = true;
  const d = document.createElement("div");
  d.className = "lazy-hint";
  d.innerHTML = "会话历史未加载<br>" +
    "<span class=\"dim\">点击这里加载（或右键标签 →「加载会话历史」）</span>";
  // 单击就能加载：以前只绑了 dblclick，而提示文字写的是"右键"，
  // 用户第一反应就是点这个框 —— 结果什么都没发生，以为功能坏了。
  d.addEventListener("click", (e) => { e.stopPropagation(); loadHistoryNow(t); });
  d.title = "点击加载会话历史";
  t.box.appendChild(d);
}

// 把某个标签里的「未加载」占位摘掉。
// 为什么单独抽出来：paintHistoryInto 铺完历史后只置 rendered/lazy 两个标记，
// 并不会动 DOM —— 于是只要不是走 loadHistoryNow 这条路（比如从会话弹窗打开、
// 或者 switchTab 判定不用立刻铺、之后才异步铺完），占位节点就一直留在那儿，
// 叠在已经加载好的消息上面，看起来就是"明明加载了却还说没加载"。
function hideLazyHint(t) {
  if (!t) return;
  const old = t.box ? t.box.querySelector(".lazy-hint") : null;
  if (old && old.parentNode) old.parentNode.removeChild(old);
  t.lazyHint = false;
}

// 右键菜单里「加载会话历史」的实现
function loadHistoryNow(t) {
  if (!t) return;
  t.lazy = false;
  t.rendered = true;
  hideLazyHint(t);
  // 让 #bdChat 重新铺这个会话：走和点左栏一样的那条路，不另开一套。
  if (typeof dtSelect === "function" && t.sid) {
    const bd = $("board");
    if (bd && bd.classList.contains("in-panel")) {
      try {
        const p = dtSelect({ kind: "chat", ws: t.ws, id: t.sid });
        if (p && p.catch) p.catch(() => { /* 切不过去就保持原样 */ });
      } catch (e) { /* 同上 */ }
    }
  }
}

// 标签的右键菜单。
// 注意名字不能叫 openTabMenu —— 80-editor.js 里已经有一个（编辑器文件标签用），
// 脚本按序加载、后定义覆盖前面的，重名会让编辑器标签右键菜单整个失效。
//
// 菜单项不在这里手写：和任务台左栏共用 boardMenuItems（37-detached.js），
// 两个宿主差的只是"动作落到哪套对象上"（这里 noClose，关闭走下面的 closeTab）。
function openSessTabMenu(ev, key) {
  const t = S.tabs[key];
  if (!t) return;
  ev.preventDefault();
  ev.stopPropagation();

  const ws = t.ws || S.workspace || "";
  const items = (typeof boardMenuItems === "function") ? boardMenuItems({
    ws,
    item: { kind: "chat", id: t.sid, ws },
    title: tabLiveTitle(t),
    // 主界面没有终端面板：给了「新建终端」只会得到一个看不见的作业，
    // 点下去像"没反应"，比没有这一项更糟。
    allowTerm: false,
    // 「关闭会话」是任务台左栏那套（只从列表里拿掉）；主界面这边关掉标签就够了，
    // 菜单下面还有专门的「关闭 / 关闭其他」，两样同时出现只会让人犹豫点哪个。
    noClose: true,
    // 新建必须走主界面自己那套：会话列表、标签栏、面板要一起刷，
    // 不能只动任务台的 DT.items。
    onNewSession: () => { if (typeof newSessionInWorkspace === "function") newSessionInWorkspace(); },
  }) : [];

  // 标签专属（任务台那边没有"标签"这个概念）
  items.push({ sep: true });
  items.push({
    label: t.rendered ? "重新加载历史" : "加载会话历史",
    fn: () => {
      t.rendered = false;          // 允许重新拉
      loadHistoryNow(t);
    },
  });
  items.push({ label: "关闭", fn: () => closeTab(key) });
  items.push({
    label: "关闭其他",
    fn: () => {
      // 只关**当前工作区可见的**：S.tabOrder 里还挂着别的项目的隐藏标签，
      // 一起关掉等于在 A 里点一下，把 B 正在跑的会话连流带面板全干掉。
      for (const k of S.tabOrder.slice()) {
        const t2 = S.tabs[k];
        if (k !== key && t2 && !t2.hidden) closeTab(k);
      }
    },
  });

  // 插件项：会话标签的上下文（可以拿来做「导出这段对话」之类）。
  // 插件抛错不能连累整个菜单 —— 它挂了标签还得能关。
  try {
    menuRender("chat", { key, sid: t.sid, tab: t, title: tabLiveTitle(t) }, {
      item: (label, fn, danger) => items.push({ label, fn, danger }),
      sep: () => items.push({ sep: true }),
    });
  } catch (e) { /* 插件坏了就当没有插件项 */ }

  if (typeof dtMenu === "function") dtMenu(ev.clientX, ev.clientY, items);
}


// 当前工作区开着的会话 sid 列表（按标签栏顺序）。写进 save.json 的就是它。
function snapshotOpenTabs(ws) {
  ws = (ws === undefined || ws === null) ? (S.workspace || "") : ws;
  const out = [];
  for (const key of S.tabOrder) {
    const t = S.tabs[key];
    if (!t) continue;
    if ((t.ws || "") !== ws) continue;   // 别的项目各自存自己的
    out.push(t.sid);
  }
  return out;
}

// 把当前开着的标签写回 <工作区>/.ai/save.json 的 openTabs。
// 失败就吞掉：记不住"开了哪些标签"不该打断用户干活。
let _saveTabsTimer = 0;

/** 真正发请求的那一步（防抖和立即写都走它）。 */
function _flushOpenTabs() {
  // 没有工作区时**不能**发这个请求：api() 会把 ws 补成 ""，后端就会把
  // 一份空 openTabs 写到"当前活动根"上。恰好在切工作区的那几百毫秒里，
  // 这会把刚开好的标签从存档里抹掉 —— 表现为"新建会话点了没反应"。
  if (!S.workspace) return;
  try {
    api("/api/state", { openTabs: snapshotOpenTabs() }).catch(() => { });
    // 内存快照跟着改：切回这个工作区时标签栏要按刚才这组来（见 20-workspace.js
    // 的 WS_SNAP）。少了这一步，切走再切回来会看到"新开的标签又没了"。
    if (typeof wsSnapPatch === "function") wsSnapPatch({ openTabs: snapshotOpenTabs() });
  } catch (e) { /* 忽略 */ }
}

function persistOpenTabs(immediate) {
  clearTimeout(_saveTabsTimer);
  // 关闭标签必须 `immediate=true`：它是**减量**操作，而防抖有 400ms 窗口期，
  // 刷新 / 切工作区 / 关窗口一抢在前面，存档里就还留着那个会话 ——
  // 下次进界面它原封不动地回来，用户看到的就是"我明明叉掉了它怎么又开了"。
  // 连开连关那种噪音才交给防抖。
  if (immediate) {
    _flushOpenTabs();
    return;
  }
  _saveTabsTimer = setTimeout(_flushOpenTabs, 400);   // 防抖：连开连关时别写几十遍
}

// ai 从会话列表里挑「最近」的一个：用户最后点发送的时刻（sent）最大的那个。
// 同值（从没发过消息的新会话都是 0）时比 updated，再相同就取列表里靠前的
// （后端已按 sent 排过序）。为什么不用后端的 `active`：那是"后端最后操作的
// 那个"，切工作区 / 后台跑完一轮都会动它，跟"人最后用的是哪个"不是一回事。
function pickRecentSession(list) {
  let best = null;
  for (const s of (list || [])) {
    if (!s || !s.id) continue;
    if (!best) { best = s; continue; }
    const a = Number(s.sent || 0), b = Number(best.sent || 0);
    if (a > b) { best = s; continue; }
    if (a === b && Number(s.updated || 0) > Number(best.updated || 0)) best = s;
  }
  return best;
}

// ai 打开工作区（首屏刷新 / 切工作区）时这个工作区一个可见标签都没有 →
// 自动开一个：有会话就开最近那个，一个会话都没有就新建。
// 用户手动把标签全关光后也走这条（标签栏不留空白）。
//
// 只认「本工作区 + 可见」的标签：别的项目的标签是隐藏的，不算数。
// 新建要走一趟网络，所以按工作区记在途标记 —— 同一个工作区连点两下不会建出
// 两个会话，也不挡住别的工作区各自补自己的（它们各补各的，互不相干）。
const _fallbackBusy = new Set();
async function openSessionFallback() {
  // 独立窗口（?detached=log / board）不补：那里的标签栏整个是藏起来的，
  // 补一个只会白拉一趟历史 —— 这个工作区真有会话时甚至白建一个。
  if (typeof DETACHED_LOG !== "undefined" && DETACHED_LOG) return null;
  if (typeof DETACHED_BOARD !== "undefined" && DETACHED_BOARD) return null;
  const ws = S.workspace || "";
  if (!ws) return null;
  const mine = () => S.tabOrder.some((k) => {
    const t = S.tabs[k];
    return t && !t.hidden && (t.ws || "") === ws;
  });
  if (mine()) return null;              // 已经有标签：用户手快 / 上一轮刚补上
  // 会话列表在这里**同步**取：下面要 await，期间 S.sessions 可能换成别的工作区的
  const recent = pickRecentSession(S.sessions);
  if (recent) {
    const t = ensureTab(recent.id, tabTitleFor(recent.id), ws);
    if (!t) return null;
    switchTabByUser(t.key);             // 清 lazy → 铺历史，并切到文件树视图
    // 立即写盘（不等 400ms 防抖）：紧接着刷新页面时 openTabs 里已经有它了
    persistOpenTabs(true);
    renderTabBar();
    return t;
  }
  if (_fallbackBusy.has(ws)) return null;
  _fallbackBusy.add(ws);
  try {
    return await newSessionInWorkspace();
  } finally {
    _fallbackBusy.delete(ws);
  }
}

// 按「上次开着的标签」恢复标签栏（登录时调用）。
//
// 规则：
//   · 有 openTabs 就只恢复那些（叉掉过的不会自己冒回来）；
//   · 一个都没恢复出来（第一次用 / 用户关光了 / 会话被删光）→ 交给
//     openSessionFallback()：开最近那个会话，一个都没有就新建一个。
// 别的项目的面板仍然是隐藏而不销毁（见 hideTabsOfOtherWs）。
function openAllTabs(restored) {
  // restored 是 save.json 里读出来的 openTabs（10-login.js / 20-workspace.js 传）；
  // 不传就退回内存里的 S.openTabs。
  //
  // 空数组和字段缺失都只表示"这次没有要恢复的标签"，接下来由兜底决定开哪个
  // （以前刻意区分两者：空数组 = 用户关光了就留空，结果关光再刷新就是一片空白。
  //  现在关光也补一个，所以那个区分没有意义了）。
  const raw = Array.isArray(restored) ? restored : (S.openTabs || []);
  if (raw.length) {
    // meta 里有标题就用带条数的标题，没有就退回 sid
    const meta = {};
    for (const s of (S.sessions || [])) meta[s.id] = s;
    for (const sid of raw) {
      if (!sid) continue;
      const m = meta[sid];
      ensureTab(sid, m ? (m.title + " · " + m.messages + " 条") : "", S.workspace);
    }
  }

  // 兜底：一个标签都没恢复出来（第一次用 / 用户关光了 / 会话删光了）→
  // 自动开一个。有会话就开最近那个、一个都没有就新建（见 openSessionFallback）。
  // 以前这里是「显式空数组就留空」+「开后端 active 那个」：前者让标签栏一片
  // 空白等着用户自己找入口，后者打开的未必是用户最后用的那个。
  const noneMine = !S.tabOrder.some((k) => (S.tabs[k] || {}).ws === S.workspace);
  if (noneMine) openSessionFallback();
  S.openTabs = [];
  // 目标标签：优先原来那个，没有就用当前工作区的第一个。
  //
  // 必须要求 `!hidden`：切工作区的瞬间 `S.activeSid` 可能还指着**刚被隐藏的**
  // 上一个项目的标签（switchTab 是先设 activeSid、再异步 syncWorkspace）。
  // 只判 `S.tabs[key]` 存在的话会把那个隐藏标签选成目标，然后 switchTab 把它的
  // 面板 display 成 flex —— 结果就是"工作区已经切到 B，聊天区还显示 A 的会话"。
  const visible = (k) => !!S.tabs[k] && !S.tabs[k].hidden;
  let target = visible(S.activeSid) ? S.activeSid
           : (S.tabOrder.find(visible) || "");
  if (target) {
    // switchTab 在 prev === sid 时会直接返回，所以先清空让它真正执行，
    // 否则面板显示状态不会被设置（全都 display:flex 叠在一起）
    S.activeSid = "";
    switchTab(target);
  } else {
    S.activeSid = "";
    renderTabBar();
  }
}

// 切工作区后：把别的工作区的会话标签从标签栏摘掉，只留当前工作区的。
// 注意是「隐藏」不是「销毁」——
//   · 不 abort 它们的 AbortController：切走时正在生成的回复继续跑完；
//   · 不移除 DOM、也不把它 display:none：流事件还在往那些面板里写，而且
//     display:none 会让行不参与渲染、切回来时 scrollHeight 变成估高的假值
//     （见 style.css 的 .sess-body）。这里只摘掉 active 类，靠叠放盖住；
//   · 只是不显示、不进标签栏，切回那个工作区时自然又出现。
// 这一条和 resetTabsOfWs 的区别：那个是真销毁（退出/重登时用），这里是视图层过滤。
function hideTabsOfOtherWs(ws) {
  ws = ws || "";
  for (const key of S.tabOrder) {
    const t = S.tabs[key];
    if (!t) continue;
    const mine = (t.ws || "") === ws;
    if (t.panelEl) t.panelEl.classList.remove("active");   // 全部先收起，等下 switchTab 点亮当前那个
    if (!mine) t.hidden = true; else t.hidden = false;
  }
  // 当前活动标签如果属于别的工作区，就地清掉，让 openAllTabs 重新选一个
  if (S.activeSid && (S.tabs[S.activeSid] || {}).hidden) S.activeSid = "";
  openAllTabs();   // 这里消费 S.openTabs（调用方刚按新工作区从 save.json 读进来的）
}

// ---------------------------------------------------------------------------
// 卡顿归因：把「一次能建/铺几秒」的两个阶段套进 rtCur
//
// 在文件末尾统一包，而不是改函数体 —— 这两个函数都有多个 return，包一层不会
// 漏分支，也不会把原逻辑搅乱。包完改的是全局绑定，同文件里按名字调用一样走新值。
// ---------------------------------------------------------------------------
(function () {
  const rawEnsure = ensureTab;
  ensureTab = function (sid, title, ws) {
    const self = this, args = arguments;
    return rtCur("ensure", function () { return rawEnsure.apply(self, args); });
  };
  const rawHist = loadHistoryNow;
  loadHistoryNow = function (t) {
    const self = this, args = arguments;
    return rtCur("hist", function () { return rawHist.apply(self, args); });
  };
})();
