/**
 * 毫秒 → `8s` / `1m20s` / `1h05m`，和 `30-chat.js` 的 `fmtToolDur` 同一格式。
 *
 * 同页面加载时就复用那一份（格式只有一处实现）；只有独立页面没加载 30-chat.js
 * 时才走下面的兜底 —— 引擎不该因为少一个展示函数就整块渲染抛掉。
 */
function segRunDur(ms) {
  if (typeof fmtToolDur === "function") return fmtToolDur(ms);
  const sec = Math.max(0, Math.round((Number(ms) || 0) / 1000));
  if (sec < 60) return sec + "s";
  const m = Math.floor(sec / 60);
  const r = sec % 60;
  if (m < 60) return r ? m + "m" + (r < 10 ? "0" : "") + r + "s" : m + "m";
  return Math.floor(m / 60) + "h" + (m % 60) + "m";
}

// ---- run_script 运行期「最后一行」 ---------------------------------------
// 后端 launcher 跑脚本期间一条事件都不发，卡片上只有入参 —— 只有秒表在跳的话
// 「编译到一半」和「卡死」在界面上一模一样。主界面（30-chat.js 的 chatTool）
// 和任务台（下面 runTick 遍历 runRows）都调这里，只维护一份实现。
// 节流按行节点记（WeakMap）：节点被重铺换掉就自动清，不用手工维护。
// 写 .tr 是安全的：运行期间段的 result 恒为空，跑完由结果覆盖。
const segProbeAt = new WeakMap();
function segsProbeRunLine(el, s) {
  if (!el || !s || s.name !== "run_script" || !s.run) return;
  if (typeof api !== "function") return;      // 独立页面没加载 00-core.js
  const now = Date.now();
  if (now - (segProbeAt.get(el) || 0) < 2000) return;
  segProbeAt.set(el, now);
  api("/api/plugin/launcher/progress", {}).then((r) => {
    // `/api/plugin/<名>/<fn>` 的响应是 {ok, result}，插件的返回值在 result 里
    // （web_agent._handle_plugin_call）。直接读 r.running 恒 undefined，
    // 结果是这个函数安静地什么都不做。
    const p = (r && r.result) || {};
    // 这中间可能已经跑完 / 节点被重铺：两种情况都别再写，免得盖掉真结果
    if (!p.running || !s.run || !el.isConnected) return;
    const tr = el.querySelector(".tr");
    if (!tr) return;
    const line = String(p.line || "");
    // 一行都没出来也要有个数：那正是「卡住了」最可疑的样子，
    // 只显示省略号跟没做这件事一样。
    const age = Number(p.age) || 0;
    tr.textContent = line
      ? "\u2026 " + line + "（" + (age < 1 ? "刚刚" : Math.round(age) + "s 前") + "）"
      : "\u2026 还没输出（" + Math.round(Number(p.elapsed) || 0) + "s）";
  }).catch(() => {});
}

/**
 * 会话渲染引擎：把后端的 live 快照（`segs`）铺成 DOM。
 *
 * 主界面和任务台以前各写了一份：任务台是 `37-detached.js` 的 dtPaintChat（增量），
 * 主界面是 `30-chat.js` 的 liveMirrorPaint（整体重建），两份对同一份数据用了相反
 * 策略，各自踩过不同的坑、各自修。合并到这里之后，段身份 / 前缀增量 / 工具折叠 /
 * 阶段行 / 滚动跟随只维护一份；两边的差异（节点构造、滚动策略、兜底行、思考块）
 * 全部由 opts 注入，引擎不写死任何 `dt-` 前缀。
 *
 * 用法：
 *   const painter = segsPainter({ st: DT.chat, curKey: dtCurKey, ... });
 *   painter.paint(true);      // 重铺（换会话 / 收尾）
 *   painter.paint(false);     // 只更新尾部（流式 / 轮询）
 *
 * `st` 是调用方的状态对象，引擎直接读写这些字段（两边字段名保持一致）：
 *   history histKeys histEls histSid histMore total more start pages ws sid
 *   live segs trace busy reasoning running
 *   liveEl segKeys segEls segMoreEl toolRows toolCap traceSig
 *   anchorH paintedSid forceBottom
 *
 * opts 必须给的：
 *   st                    状态对象
 *   getLog()              日志区容器
 *   curKey()              当前会话键（不同工作区同名会话要能区分）
 *   makeRow(m)            一条历史消息 → 行节点
 *   makeMore(log, old)    顶部「加载更早」按钮
 *   makeLiveRow()         实时那条消息的外层节点
 *   makeTraceRow(t)       一行工具轨迹
 *   makeStageLine(s)      阶段分隔 / 结论
 *   parseTrace(str)       压缩轨迹文本 → [{name,args,result}]
 *   mdInto(node, raw)     把一段正文按 markdown 灌进节点（内部自带没变就跳过）
 *   nearBottom(log)       当前是否贴着底
 *   pinHook(log)          挂用户滚动打点（restoreView 要用）
 *   pinBottom(log, light) 钉到底
 *   restoreView(log, snap) 还原视口
 *
 * opts 可选：
 *   segKey(s,i) msgKey(m) maxTools msgShift pageSize
 *   bodyClass liveClass stageLabel(s)
 *   clearDock() clearTransient(log) afterHistory(log)
 *   afterLive(el, info) afterAll(log)
 */
/**
 * 某一段的稳定身份（`kind` + 工具 id + 下标）。
 *
 * 下标也要带上：后端 300 段上限是从**头部**删，删完同一位置换了内容，靠下标
 * 立刻能判出来（该重铺）；只比 kind + id 的话，前面被删掉几段后剩下的 id 还是
 * 对得上，会把旧节点当成新段的内容去更新，画出串位的轨迹。
 *
 * 放顶层导出：引擎自己用一份，任务台的 `dtMsgKey`（内容指纹，语义不同、
 * 不能合并）里也要拿「最后一段的身份」当指纹的一部分 —— 以前那边抄了一份
 * 逐字相同的 `dtSegKey`，改身份规则得动两个文件。
 */
function segKeyOf(s, i) {
  const k = (s && s.kind) ? s.kind : "text";
  const id = (s && s.id !== undefined && s.id !== null) ? String(s.id) : "";
  return i + ":" + k + ":" + id;
}

// 埋点用的秒表：performance.now 拿不到时退回 Date.now。
function _segNow() {
  return (typeof performance !== "undefined" && performance.now)
    ? performance.now() : Date.now();
}

function segsPainter(o) {
  const st = o.st;
  const maxTools = o.maxTools || 12;
  const msgShift = o.msgShift || 4;
  // 历史行的身份函数只有走 paint(true) 的调用方（任务台）需要。主界面不传、也走不到
  // 那条路 —— 但它的 st.history 一旦被谁填上，`hist.map(o.msgKey)` 会直接
  // TypeError（undefined is not a function）整次 paint 抛掉。给个兜底。
  const msgKey = o.msgKey || ((m, i) => String((m && (m.id || m.sid)) || i));

  // ---- 引擎侧秒表 --------------------------------------------------------
  // 带 t（起跑毫秒）的运行段由这里走字。任务台 / 独立窗口只轮询快照，paint 只在
  // 有新数据时才被调一次 —— 秒数得引擎自己数，否则那一行永远只有"在跑"，没有
  // "跑了多久"。只接管带 t 的段：主界面 SSE 路径的段没有 t，它有自己的 chatTool
  // 秒表，两边都写会每秒跳两下。
  const runRows = new Map();          // 行节点 → 段对象
  let runTimer = 0;

  function runTick() {
    const now = Date.now();
    for (const [el, s] of runRows) {
      // 整块重铺 / 被折掉之后节点已经不在文档里：从表里摘掉，别对着野节点写
      if (!el.isConnected) { runRows.delete(el); continue; }
      const tt = el.querySelector(".tt");
      if (tt) tt.textContent = segRunDur(now - (Number(s.t) || now));
      // 秒表只说明「进程还活着」，说明不了「跑到哪一行」。任务台只轮询快照、
      // 拿不到 SSE，不在这里补的话它永远只有秒表（主界面那条路径在 chatTool 里）。
      segsProbeRunLine(el, s);
    }
    // 一行运行中的都没有就把表停了，空转一秒一次没意义
    if (!runRows.size && runTimer) { clearInterval(runTimer); runTimer = 0; }
  }

  /** 登记一行由引擎计时的工具行（表第一次非空时才起定时器）。 */
  function runTrack(el, s) {
    if (!el || !s) return;
    runRows.set(el, s);
    if (!runTimer) {
      // 先写一笔再起表：否则登记之后要等满 1 秒才有数字，那一行会先空一拍
      runTick();
      runTimer = setInterval(runTick, 1000);
    }
  }

  /** 跑完 / 不归引擎管的段：摘掉，并把总耗时定格回段模型。 */
  function runUntrack(el, s) {
    if (el) runRows.delete(el);
    // 起跑时刻还在段里就顺手写回 dur：展开工具行（放开折叠上限）会整块重铺，
    // makeTraceRow 读的就是 s.dur —— 不留这一笔，重建出来的行就没有耗时。
    if (s && s.t && !s.dur) s.dur = Date.now() - Number(s.t);
    if (!runRows.size && runTimer) { clearInterval(runTimer); runTimer = 0; }
  }

  // 段身份默认走顶层的 segKeyOf，调用方要自定义就注入 o.segKey。
  // 以前这里自带一份实现、任务台的 dtSegKey 又抄了一份逐字相同的，
  // 改身份规则要动两个文件 —— 现在只有 segKeyOf 一处。
  const segKey = o.segKey || segKeyOf;

  /** 摘掉这一行里所有「段」元素（不碰思考块 / busy 行）。 */
  function segClear(el) {
    for (const n of (st.segEls || [])) {
      if (n && n.el && n.el.parentNode === el) el.removeChild(n.el);
    }
    st.segEls = [];
    st.segKeys = [];
    // 工具行账本必须一起清：被折掉的那几行早就不在 DOM 上了，segEls 里也是 null，
    // 只清 segEls 会让下一轮从头铺时把总数算多（折叠量偏大，露出行数不足）。
    st.toolRows = [];
    const b = st.segMoreEl;
    if (b) {
      if (b.parentNode) b.remove();
      st.segMoreEl = null;
    }
  }

  function paint(reset) {
    const log = o.getLog();
    if (!log) return;
    // 跟随与否要**在改动 DOM 之前**判断：这函数每秒都会被轮询叫一次，
    // 以前末尾无条件 `scrollTop = scrollHeight`，用户往上翻看历史时
    // 下一秒就被拽回底部 —— 表现出来就是"最新那个框一直钉在底部、不跟着我滚"。
    //
    // 重铺（reset）也分两种：
    //   · **换会话** → 必须落到底（新内容，用户要看开头）
    //   · **同一会话收尾 / 轮询重画** → 尊重当前位置，否则用户正翻着历史，
    //     这一轮一结束就被拽回最底下（就是"每次都自动滚动"的来源）
    // 用会话键比：两个工作区都有 s1，只比 sid 会把"同一个会话"判错（滚动位置乱跳）
    // 「加载更早」引起的重铺单独一档：用户正在往回看，必须强制不跟底。
    // 会话短的时候 scrollHeight ≈ clientHeight，nearBottom 会如实判成"贴底"，
    // 一跟底就把刚翻出来的内容甩到看不见的地方。
    const anchorH = st.anchorH || 0;
    const sameSid = (st.paintedSid === o.curKey());
    // forceBottom 排最前：用户刚刚切过来（点会话 / 新建 / 别处选中），这一下必须
    // 落到最新那条。排在后面的话，点**同一个**会话时 sameSid 为真、stick 退化成
    // nearBottom，用户上翻过就停在原处 —— 这就是「点一下没滚到最新」。
    const stick = st.forceBottom ? true
      : (anchorH ? false
        : (reset ? (!sameSid || o.nearBottom(log)) : o.nearBottom(log)));
    const keepTop = stick ? 0 : log.scrollTop;
    // 用户滚动的打点脚本无条件挂上：restoreView 要靠 log._userScrollAt 判断
    // "这段时间用户自己动过没有"，而它以前只在完整档钉底（切会话 / 首次打开）时才挂，
    // 同一会话收尾重铺那条路压根没人打点 —— 还原就会把用户刚滚到的位置拽回去。
    o.pinHook(log);
    if (reset) {
      // 停靠位不属于任何一轮：重铺（换会话）时清掉，否则上一个会话的
      // 「思考中…」会赖在输入框上方
      if (o.clearDock) o.clearDock();
      st.traceSig = "";
      // 折叠上限按会话重置：在上一个会话点过"展开"，不该让新会话也全铺出来
      st.toolCap = 0;
      // 这一轮已经结束：历史才是权威。live 缓冲是后端留下的"最后一份正文"，
      // 留着的话下面会照着它再画一条，与刚铺好的历史完全重复 —— 就是
      // "同一句话回了两遍"。只在 running 时保留（那才是"正在写"）。
      if (!st.running) {
        st.live = "";
        st.trace = "";
        st.segs = [];
        st.busy = "";
      }
      // ---- 历史：只重铺变化的那一段 ----
      // 每轮结束（running -> 不 running）都会走到这儿。以前是 `log.textContent=""`
      // 再照 history 全量重建：节点一换，挂在节点上的 _mdSrc 缓存全丢，一页 20 条
      // 里每段正文 / 每块阶段结论都要重跑 mdToHtml，一轮 150~300 次，翻过页之后
      // 按 pages 线性放大 —— 这就是"交付那一下卡死"的主因（R1）。
      // 视口快照要在动 DOM **之前**取（见 restoreView）：下面摘节点、换行高都会
      // 让浏览器把 scrollTop 夹小，那次钳位没有任何人能"握手"。
      const vsnap = stick ? null : { box: log, top: log.scrollTop, at: Date.now() };
      // ---- 对齐：按「旧列表整体挪了几格」找重叠段，不是从头或从尾硬对 ----
      // 历史永远是"最近 N 条"的滑动窗口，而交付那一刻**同时**发生两件事：
      // 末尾多了一条新消息、窗口前移一格把最老的一条挤出去。于是既不满足"前缀相等"
      // （oldKeys[0] 永远对不上 keys[0]，实测 same = 0/20），也不满足"后缀相等"
      // （最后一条是新消息）。以前按前缀判 → 每轮都判定"整块重铺"，增量分支形同
      // 虚设，交付那一刻照样重建 20 条 / 343 个工具段 / 6.7 万字 markdown。
      // 现在找平移量 shift：keys[i] === oldKeys[i + shift] 的最长连续段就是要复用的
      // 那批节点；它前面 / 后面的各自新建，段外的旧节点摘掉。
      // shift 在 ±msgShift 内搜（正常是 -1 或 +1，「加载更早」是一整页）。
      const hist = st.history || [];
      const keys = hist.map(msgKey);
      const curKey = o.curKey();
      // 跨会话一律整块重铺：两个会话的第一条消息很容易长得一样（都发一句"你好"），
      // 只比 key 会把上一个会话的行留下来。
      const sameSess = (st.histSid === curKey);
      const oldKeys = sameSess ? (st.histKeys || []) : [];
      const oldEls = sameSess ? (st.histEls || []) : [];
      let shift = 0, runLo = -1, runHi = -2;
      if (oldEls.length && oldKeys.length && keys.length) {
        const lim = Math.min(msgShift, oldKeys.length, keys.length);
        for (let d = -lim; d <= lim; d++) {
          let lo = -1;
          for (let i = 0; i <= keys.length; i++) {
            const j = i + d;
            const hit = i < keys.length && j >= 0 && j < oldKeys.length
              && oldKeys[j] === keys[i];
            if (hit) { if (lo < 0) lo = i; continue; }
            // 一段连续命中结束：比它更长就换掉
            if (lo >= 0) {
              if (runLo < 0 || (i - lo) > (runHi - runLo + 1)) {
                runLo = lo; runHi = i - 1; shift = d;
              }
              lo = -1;
            }
          }
        }
      }
      const canIncr = oldEls.length > 0 && runLo >= 0 && runHi >= runLo;
      // 旧节点里能复用的那一段（old 下标）→ 对应新下标 runLo..runHi
      const keepA = canIncr ? (runLo + shift) : 0;
      const keepB = canIncr ? (runHi + shift) : -1;
      if (!canIncr) {
        log.textContent = "";
        st.histEls = [];
        st.histMore = null;
        oldEls.length = 0;
      } else {
        // 复用段之外的旧节点全摘掉（窗口前移的头部、比新列表多出来的尾部）
        for (let i = 0; i < oldEls.length; i++) {
          if (i >= keepA && i <= keepB) continue;
          const e = oldEls[i];
          if (e && e.parentNode === log) log.removeChild(e);
        }
        // live 那一行、补画的选择题行、以及中途插入时临时贴的用户气泡都排在历史
        // 之后：一起摘掉，下面按新历史重排。不摘的话它们夹在中间，新追加的历史行
        // 会跑到它们后面去；而且插话本身已经作为一条 user 消息进了历史
        // （前缀「【用户中途补充 · 立即生效】」），留着这颗临时气泡就是同一句话
        // 显示两遍。
        const liveEl = st.liveEl;
        // keepLive：历史重铺时别摘「正在写」的那条 —— 主界面在流式输出中往回翻页
        // 会设它，那次重铺只是想往头部拼一页。
        if (!st.keepLive && liveEl && liveEl.parentNode === log) log.removeChild(liveEl);
        if (o.clearTransient) o.clearTransient(log);
      }
      // 实时行的账本跟着 liveEl 一起重来：节点摘了还留着引用，就会去更新一个
      // 已经不在文档里的节点（白跑一次 innerHTML）。
      if (!st.keepLive) {
        st.liveEl = null;
        st.liveBody = null;
      }
      st.segKeys = [];
      st.segEls = [];
      st.segMoreEl = null;
      st.toolRows = [];
      st.histMore = o.makeMore(log, st.histMore);   // 顶部「加载更早」
      if (!canIncr) {
        const els = [];
        for (let i = 0; i < keys.length; i++) {
          const row = o.makeRow(hist[i]);
          log.appendChild(row);
          els.push(row);
        }
        st.histEls = els;
      } else {
        // 复用的那批节点原地不动（它们的 _mdSrc / _mdHtml 缓存全在，不用重跑 markdown）
        const keep = oldEls.slice(keepA, keepB + 1);
        // 复用段之前的多出来的消息（窗口前移后新出现的更早那条）：插在复用段前面。
        // append 到末尾会跑到最新消息后面去，顺序就颠倒了。
        if (runLo > 0) {
          // 先把节点收进 added 再 appendChild：放进 fragment 之后子节点已经挂在
          // fragment 上，insertBefore/appendChild 会把它们**搬走**，此后再读
          // frag.childNodes 是空的 —— 用它 unshift 等于什么都没记。
          // 账本漏记的后果不是"多几个节点"：这批行既不在 keep 里（下次复用不到）、
          // 也不受后面 `for i < oldEls.length` 的摘除覆盖，下一次重铺会在
          // keep[0] 前面再建一遍 —— 同一行显示两遍。
          const added = [];
          for (let i = 0; i < runLo; i++) added.push(o.makeRow(hist[i]));
          const frag = document.createDocumentFragment();
          for (const row of added) frag.appendChild(row);
          const anchor = keep[0] || null;
          if (anchor && anchor.parentNode === log) log.insertBefore(frag, anchor);
          else log.appendChild(frag);
          keep.unshift(...added);
        }
        // 复用段之后的（这一轮刚收尾的新消息）：接在最后
        for (let i = runHi + 1; i < keys.length; i++) {
          const row = o.makeRow(hist[i]);
          log.appendChild(row);
          keep.push(row);
        }
        st.histEls = keep;
      }
      st.histKeys = keys;
      st.histSid = curKey;
      // 选择题卡片不在历史里（它属于某一步工具调用，历史里只留那条 ask_user 轨迹行）。
      // 不补的话，重铺一次那张「✓ 已选择：X」就没了 —— 用户以为没选上，再问一遍。
      if (o.afterHistory) o.afterHistory(log);
      // 换会话落到底；同一会话回到用户原来的位置。
      // 「加载更早」再叠一层高度差：头部长高了 N 像素，scrollTop 也得 +N，
      // 否则内容会整体上移，用户看着就像"跳到上面去了"。
      if (stick) {
        // 换会话 / 首次打开时，屏外行全是"没记住真实高度"的新行，一次 rAF 补不到底；
        // 同一会话内的重铺走轻量档，别把帧排长。
        // 切换过来的那次一定要完整档 —— 轻量档两帧撑不住估高回填。
        o.pinBottom(log, sameSid && !st.forceBottom);
      } else {
        log.scrollTop = anchorH ? keepTop + Math.max(0, log.scrollHeight - anchorH) : keepTop;
        if (typeof window !== "undefined" && window.__scrollTrace) {
          try {
            console.log("[scroll] anchor keep", keepTop, "anchorH", anchorH, "->", log.scrollTop);
          } catch (e) { }
        }
        // 上面那次赋值之后还有 afterHistory 补的行、以及屏外行按 contain-intrinsic
        // 回填真实高度，scrollHeight 会再变一轮。等布局稳下来量一次，跳了一屏以上
        // （= 被浏览器钳位）就还原。双 rAF 和主界面一个口径。
        if (vsnap && typeof o.restoreView === "function"
          && typeof requestAnimationFrame === "function") {
          const drop = () => o.restoreView(log, vsnap);
          requestAnimationFrame(() => requestAnimationFrame(drop));
        }
      }
      st.anchorH = 0;
      st.paintedSid = curKey;
      // 那一次"切过来必须落到底"已经兑现，后续轮询 / 收尾重画回到 nearBottom
      // 的常规判据（用户上翻时不该被拽回底部）。
      st.forceBottom = false;
    }
    const live = st.live || "";
    const segs = st.segs || [];
    if (!st.running && !live && !segs.length) {
      // 这一轮写完了：把 live 类摘掉，让这一行回到「记住高度、屏外可跳过」的常态
      if (st.liveOuter) {
        st.liveOuter.classList.remove(o.liveClass);
        st.liveOuter = null;
        // 摘类这一瞬这一行从 `content-visibility: visible` 回到 `auto`：没记过
        // 高度时先按 96px 估，随后真实高度再回填 —— 两次布局变化，中间没有任何
        // 人接管，于是底部留出「记住高度 - 实际内容」的空白、最后一行被裁在下面。
        // 补一次完整档（light=false）：任务台会给 `.dt-log` 加 cv-hold 拿真实高度；
        // 主界面已经不看这个参数（行恒 visible，贴底一次写到位）。
        if (o.pinBottom) o.pinBottom(log, false);
      }
      return;
    }
    if (!st.liveEl) {
      const row = o.makeLiveRow();
      // 调用方把「实时行」指到日志容器本身（两边现在都是这样：段直接铺在行里，
      // 不套中间层）。这时**不能** appendChild(log) —— 那是 HierarchyRequestError，
      // 整次 paint 抛出去。就地认下来即可，段照样铺进 log。
      // reset 分支会先把 liveEl 置 null 再走回这里，所以这条分支必须兜住。
      if (!row) return;
      if (row === log) {
        st.liveEl = log;
        st.liveBody = log;
      } else {
        // 允许返回 {shell, body}：段要铺进 body 而不是外壳。现在两边都返回单节点
        // （行本身就是内容容器），这条分支留给「外壳 ≠ 内容容器」的注入。
        st.liveEl = row.shell || row;
        st.liveBody = row.body || st.liveEl;
        // 显式传空串 = 不要类名。以前 `o.liveClass || "live"` 会把空串也改成 "live"。
        if (o.liveClass) st.liveEl.classList.add(o.liveClass);
        log.appendChild(st.liveEl);
      }
    }
    const el = st.liveBody || st.liveEl;

    // 实时这一行**外层**的 .row 不能参与 content-visibility 估高（配套规则见
    // style.css 的 `.sess-panel > .row.live`）：它每拍都在长高，按估算（或上次
    // 记住的）高度定位必然偏小，视口就停在半路 —— 屏内一大片空白、最后一行被
    // 裁在下面。两边都是「liveEl 就是行本身」，closest 会命中自身，所以这段
    // 放在新建分支之外，两条路都覆盖得到。
    if (o.liveClass && el.closest) {
      // 只要消息区那一层的行（`.sess-panel > .row`）：任务台的 dt-msg 也带
      // liveClass，别顺带给它套一层用不上的类。
      const outer = el.closest(".sess-panel > .row");
      if (outer && outer !== st.liveOuter) {
        if (st.liveOuter) st.liveOuter.classList.remove(o.liveClass);
        outer.classList.add(o.liveClass);
        st.liveOuter = outer;
      }
    }

    // 有 segs 就按它铺「工具→文字→工具→文字」，和主界面一样穿插；
    // 没有（后端还没更新 / 老数据）退回"工具全堆上面 + 一整段正文"。
    if (segs.length) {
      // ---- 结构：前缀没变就只追加 ----
      // 以前是一个拼起来的 sig：stage / stage_done / text 全映射成 "x"，只有工具
      // 带 id。于是"新来一段"（哪怕只是正文又长了一行）就让 sig 变 → 整行
      // `textContent=""` 重铺 → 旧元素上的 _mdSrc 缓存全丢 → 下面那段"文字没变就
      // 别重跑 markdown"整个失效，所有段每秒重算一遍。段数一多就是 O(n²)，交付那
      // 一步一次涌进上百段，全压在同一帧里跑完，界面就卡死了。
      const keys = segs.map(segKey);
      const old = st.segKeys || [];
      let same = 0;
      while (same < old.length && same < keys.length && old[same] === keys[same]) same++;
      if (same < old.length) {
        // 前缀对不上：只可能是后端 300 段上限删了头部（换会话走的是上面的 reset
        // 分支，那条已经清干净了）。把多出来的段摘掉就行，别整行清空 —— 这一行里
        // 还挂着思考块和 busy 行，一起清会把它们的展开态吞掉。
        for (let i = same; i < st.segEls.length; i++) {
          const n = st.segEls[i];
          if (n && n.el && n.el.parentNode === el) el.removeChild(n.el);
        }
        st.segEls.length = same;
        // 工具行账本跟着收缩：被摘掉的旧行不能还算在总数里，否则折叠量算多，
        // 本该露出的最新几条会被误删。按下标过滤就够 —— 后端是从**头部**删的，
        // 剩下的段整体前移，前缀一个都对不上（same=0），账本自然清空。
        st.toolRows = (st.toolRows || []).filter((r) => r && r.i < same);
      }
      // 工具行折叠：按 maxTools 收口，**折的是更早的那些**。
      // 露出最新的 cap 条 —— 任务台就是拿来看"刚跑了什么"的，折掉最新的等于把
      // 用户在等的那几行藏起来。
      //
      // 以前是"先全建、再把超额的头部摘掉"：一轮 300 段工具全建出来（每行 3 次
      // createElement + 几个文本节点），紧接着又摘掉 270 个 —— 白跑 270 次建 DOM
      // + 270 次 detach。后端交付前同步核对 3 秒不发事件，之后一口气涌进上百段，
      // 那一帧的峰值全压在这上面。
      // 现在先数一遍工具段总数，注定要被折掉的那些**根本不建节点**，账本里记一条
      // el=null 占位。
      //
      // 必须真删节点（或干脆不建），不能 display:none：节点留着等于没折。
      const cap = st.toolCap || maxTools;
      const start = st.segEls.length;
      // 工具段总数（已铺过的 + 新来的）。只读 .kind，比建 DOM 便宜两个数量级。
      // ti 顺带记下"已铺过几个工具段"，新段的序号从它接着数。
      let toolTotal = 0;
      let ti = 0;
      for (let i = 0; i < segs.length; i++) {
        if ((segs[i] || {}).kind !== "tool") continue;
        toolTotal++;
        if (i < start) ti++;
      }
      // 前 foldBefore 个工具段注定被折（它们是最早的那批）
      const foldBefore = Math.max(0, toolTotal - cap);
      for (let i = start; i < segs.length; i++) {
        const s = segs[i] || {};
        if (s.kind === "tool") {
          if (ti < foldBefore) {
            // 注定要折的早期行：不建节点，账本留一条 el=null（折叠量还要数它）
            st.segEls[i] = null;
            st.toolRows.push({ i: i, el: null });
          } else {
            const row = o.makeTraceRow({ name: s.name, args: s.args, result: s.result,
                                         run: s.run, dur: s.dur });
            if (s.ok === false) row.classList.add("failed");
            el.appendChild(row);
            // 三个文本节点在这里查一次存着：下面「内容逐段更新」每帧都会遍历全部
            // 段，段数上百时每帧 3×N 次 querySelector 是白烧（300 段 = 900 次/帧）。
            st.segEls[i] = { kind: "tool", el: row,
                             tn: row.querySelector(".tn"),
                             ta: row.querySelector(".ta"),
                             tr: row.querySelector(".tr") };
            st.toolRows.push({ i: i, el: row });
          }
          ti++;
        } else if (s.kind === "stage" || s.kind === "stage_done") {
          // 阶段分隔 / 结论：一行（点开看全文），不当正文铺
          const d = o.makeStageLine(s);
          el.appendChild(d);
          // 两个子节点先查好存着：下面「内容逐段更新」每拍都要用，段一多
          // 每拍 2×N 次 querySelector 是白烧（300 段 = 600 次/帧）
          st.segEls[i] = { kind: "stage", el: d,
                           sum: d.querySelector("summary"),
                           body: d.querySelector(".stage-done-body") };
        } else {
          // 每段正文一个气泡：和主界面「工具→文字→工具→文字」长得一样
          const d = document.createElement("div");
          d.className = o.bodyClass || "bubble";
          el.appendChild(d);
          st.segEls[i] = { kind: "text", el: d };
        }
      }
      st.segKeys = keys;
      const rowsAll = st.toolRows;
      // 预跳过管不了"以前露着、现在变成更早的"那批：新段进来后超出的部分还得摘。
      // 从最早的开始摘，el 已经是 null 的（预跳过的）直接跳过。
      let shown = 0;
      for (const r of rowsAll) if (r && r.el) shown++;
      let over = Math.max(0, shown - cap);
      if (over > 0) {
        for (const r of rowsAll) {
          if (over <= 0) break;
          if (!r || !r.el) continue;
          if (r.el.parentNode === el) el.removeChild(r.el);
          // 账本一起置空：下面「内容逐段更新」按 segEls[i] 找节点，留着引用就会去
          // 更新一个已经不在 DOM 上的节点（白跑一次 innerHTML）。
          if (st.segEls[r.i]) st.segEls[r.i] = null;
          r.el = null;               // 标记成"已折"，下面的 folded 数它
          over--;
        }
      }
      // 按钮上的数字 = 所有被折掉的（预跳过 + 事后摘），不只是这一帧摘的那几个
      let folded = 0;
      for (const r of rowsAll) if (!r || !r.el) folded++;
      // 被折掉的更早工具行给一颗展开按钮，插在**第一个还露着的工具行之前**：
      // append 到末尾会压在最新那几行下面，用户还是看不到最新执行了什么。
      // 点开就放开上限重铺这一行 —— 那是用户主动点的，一次性代价可以接受；
      // 不点就永远只建 maxTools 个节点。
      if (folded > 0) {
        if (!st.segMoreEl) {
          const b = document.createElement("button");
          b.className = o.moreClass || "dt-more";
          b.type = "button";
          b.addEventListener("click", () => {
            st.toolCap = 1000000;
            segClear(el);
            paint(false);
          });
          st.segMoreEl = b;
        }
        const b = st.segMoreEl;
        let anchor = null;
        for (const r of rowsAll) {
          if (r && r.el && r.el.parentNode === el) { anchor = r.el; break; }
        }
        if (anchor) el.insertBefore(b, anchor);
        else if (b.parentNode !== el) el.appendChild(b);
        b.textContent = "\u22ef 还有 " + folded + " 条更早的工具记录（点击展开）";
      } else if (st.segMoreEl) {
        if (st.segMoreEl.parentNode) st.segMoreEl.remove();
        st.segMoreEl = null;
      }
      // 内容逐段更新：段结构没变时只改文字，免得把展开的工具行收起来
      segs.forEach((s, i) => {
        const n = st.segEls[i];
        if (!n) return;
        if (s.kind === "tool") {
          // 账本里存了就不查；没存（早期建的老账本）补查一次并写回，下一帧起免查
          if (n.tn === undefined) {
            n.tn = n.el.querySelector(".tn");
            n.ta = n.el.querySelector(".ta");
            n.tr = n.el.querySelector(".tr");
          }
          const tn = n.tn, ta = n.ta, tr = n.tr;
          // 值没变就别写：`textContent=` 会先把子文本节点摘掉再建一个新的，
          // 每写一次就把这一行的布局判脏一次。工具行是全屏最长的几条
          // （args / result 动辄几 KB），几十行一起判脏，下一帧就得整块重排 ——
          // 而工具行的内容在 args / result 到达之后就再也不变了。
          const nm = s.name || "";
          if (tn && tn.textContent !== nm) tn.textContent = nm;
          const arg = s.args ? "(" + s.args + ")" : "";
          if (ta && ta.textContent !== arg) ta.textContent = arg;
          // 运行中的行不归这里管：主界面由 chatTool 的秒表写 .tt，任务台 / 独立
          // 窗口由下面引擎自己的秒表写。这里每帧照 s.result 重铺 —— 运行期间
          // s.result 恒为空，等于把「运行中 8s」抹成空白，跑完（run=false）才归这里管。
          const res = s.result ? "\u2192 " + s.result : "";
          if (!s.run && tr && tr.textContent !== res) tr.textContent = res;
          n.el.classList.toggle("failed", s.ok === false);
          // 必须走 toggle：段结构没变时这一支才更新状态，漏了它就永远停在绿色
          n.el.classList.toggle("running", !!s.run);
          // 秒表：带 t（起跑毫秒）的运行段交给引擎自己数 —— 任务台 / 独立窗口
          // 只轮询快照，paint 不是每秒都来；不带的立刻摘掉，主界面那一支有
          // chatTool 的 _tick，两边都写会每秒跳两下。
          if (s.run && s.t) runTrack(n.el, s);
          else runUntrack(n.el, s);
        } else if (n.kind === "stage") {
          const sum = n.sum || (n.sum = n.el.querySelector("summary"));
          const lb = o.stageLabel ? o.stageLabel(s) : "";
          if (sum && lb && sum.textContent !== lb) sum.textContent = lb;
          // 以前这里用 textContent 直接覆盖：把阶段行里 mdToHtml 渲染好的
          // .stage-done-body 打回纯文本，下一拍重铺又渲染回 md，再下一拍再被打回 ——
          // 长结论在两种形态之间来回切换，每切一次整块重排。
          // 改成和正文段同一套 _mdSrc/_mdHtml 缓存。
          const body = n.body || (n.body = n.el.querySelector(".stage-done-body"));
          if (body) o.mdInto(body, s.text || "");
        } else {
          // 这一段交给 worker 渲染：mdInto 内部按 _mdSrc 挡住没变的段
          o.mdInto(n.el, s.text || "");
        }
      });
    } else {
      // 兜底：整轮正文一段，工具行全放上面
      const trace = st.trace || "";
      if (trace !== st.traceSig) {
        st.traceSig = trace;
        let box = el.querySelector(".tools");
        if (!box) {
          box = document.createElement("div");
          box.className = "tools";
          el.insertBefore(box, el.firstChild);
        }
        box.textContent = "";
        for (const t of o.parseTrace(trace)) box.appendChild(o.makeTraceRow(t));
      }
      let body = el.querySelector(o.bodySel || ".seg-body");
      if (!body) {
        body = document.createElement("div");
        body.className = o.bodyClass || "bubble";
        el.appendChild(body);
      }
      // 同上：文字没变就别重跑 markdown（兜底分支只在没有 segs 的老服务端下走）
      o.mdInto(body, live);
    }

    if (o.afterLive) o.afterLive(el, { log: log, stick: stick, keepTop: keepTop });
    if (stick) o.pinBottom(log, true);   // 流式：只补两帧，够用且不排长帧
    if (o.afterAll) o.afterAll(log);
  }

  // 埋点：paint 是主线程上唯一的长耗时操作（重铺、增量、补滚全在这一个函数里），
  // 在出口包一层比在每个 return 前插一句省事，也不会漏分支。单次 ≥300ms 记一条，
  // 带上段数 / 历史条数 —— 对上 ui.stall 就能说清是「哪一类重铺」占满了主线程。
  const paintTimed = (reset) => {
    const t0 = _segNow();
    try {
      return rtCur("paint", () => paint(reset));
    } finally {
      const dt = _segNow() - t0;
      if (dt >= 300) {
        rtScroll("scroll.task", "段引擎 paint 慢", {
          path: "paint", ms: Math.round(dt), reset: reset ? 1 : 0,
          segs: (st.segs || []).length, hist: (st.history || []).length,
          live: String(st.live || "").length,
        });
      }
    }
  };
  return { paint: paintTimed, segClear: segClear, segKey: segKey };
}
