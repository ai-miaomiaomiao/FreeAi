// 操作时间线采集 —— 界面侧的「结束采集」按钮。
//
// 流程：AI 调 probe_start → 这里轮询发现 running=true → 输入框上方冒出
// 一条横幅（带计时和条数）→ 用户操作完（设备 / 模拟器 / 浏览器都算）→
// 点「结束采集」→ 停采集，顺手把「请分析时间线」递给 AI。
//
// 为什么按钮要做在界面上：采集是**等用户操作**的，只有用户知道什么时候
// 操作完了。让用户再打一句「好了」也行，但那句话本身没有信息量。
//
// 主窗口和任务台（detached=board）都挂一份：两边的输入区是两套 DOM，
// 用户可能在任意一边看着采集跑，按钮就得在任意一边都能点。
(function () {
  "use strict";

  if (typeof api !== "function") return;

  const IN_BOARD = (typeof DETACHED_BOARD !== "undefined") && DETACHED_BOARD;
  const POLL_MS = 2000;
  let bar = null;        // 卡片 DOM
  let bodyEl = null;     // 展开体（说明 + 按钮）
  let caretEl = null;    // ▸ / ▾
  let timerText = null;  // 摘要行里的「采集中 mm:ss · N 条」
  let hintText = null;   // 归属 / 提示文字
  let goBtn = null;      // 「去那个会话」
  let open = null;       // 展开态三态：null=跟着当前会话（跟 .pd-row 同一个规则），
                         // true / false = 人点过，听人的
  let curOwner = null;   // 最近一次轮询拿到的采集归属
  let busy = false;

  /** 我是谁：当前会话的身份，每次轮询都带上。
   *
   *  为什么必须带：采集器是进程级单例，横幅是**全页面共享**的。以前轮询
   *  只问「在采吗」，于是任何会话看到的都是同一条无主横幅 —— 用户根本分不清
   *  这次采集是哪个会话起的、操作完该切回哪里点「结束采集」。 */
  function whoami() {
    if (IN_BOARD) {
      const c = (typeof DT !== "undefined" && DT.chat) || {};
      const sid = c.sid || "";
      let title = "";
      for (const r of (typeof DT !== "undefined" && DT.items) || []) {
        if (r.kind === "chat" && r.id === sid) { title = r.name || ""; break; }
      }
      return { session_id: sid, ws: c.ws || "", owner_title: title };
    }
    const sid = (typeof S !== "undefined" && S.activeSid) || "";
    const t = (sid && S.tabs && S.tabs[sid]) || null;
    return {
      session_id: sid,
      ws: (t && t.ws) || (typeof S !== "undefined" && S.workspace) || "",
      owner_title: (t && t.title) || "",
    };
  }

  /** 横幅插在哪个容器里：固定待办带里的 `.pd-probe`（26-pending.js 建的稳定子节点）。
   *
   *  【AI改】原来插在输入区（主窗口 .composer-inner / 任务台 .dt-composer）。
   *  毛病和选择题卡片一样：输入区是"当前会话"的，可采集器是**进程级单例** ——
   *  用户换到别的会话就看不见横幅了，任务台那边更是两套输入区各画一份。
   *  摆到会话栏上方那条固定带子上，跟其它待办一起只有一处，换会话 / 刷新都在。 */
  function hostEl() {
    const dock = document.getElementById(IN_BOARD ? "dtPendDock" : "pendDock");
    if (!dock) return null;
    let host = dock.querySelector(".pd-probe");
    if (!host) {
      host = document.createElement("div");
      host.className = "pd-probe";
      dock.appendChild(host);
    }
    // 带子里没别的待办时它本来是 hidden 的，采集中要人能看见，先露出来
    dock.classList.remove("hidden");
    return host;
  }

  function inputEl() {
    return document.getElementById(IN_BOARD ? "dtInput" : "input");
  }

  function sendNow() {
    if (IN_BOARD) {
      if (typeof dtSendChat === "function") dtSendChat();
    } else if (typeof send === "function") {
      send();
    }
  }

  /** 两个会话身份是不是同一个：sid 必须相同，ws 再比一次（忽略大小写）。
   *
   *  为什么要抽出来：「卡片折叠不折叠」「文案说这是谁的采集」「goOwner 判断是不是
   *  已经在那边」三处必须同口径。分开各写一份的后果是真出现过的坑 —— 文案说
   *  「这次采集是你本会话起的」，卡片却是折叠的；或者点了「去那个会话」原地不动。
   *
   *  sid 是**每个工作区各自从 s1 递增**的，所以 A 工作区的 s3 和 B 工作区的 s3 会同时
   *  存在 —— 光比 sid 不够，ws 必须一起比。ws 忽略大小写：后端存的是注册时那份，
   *  前端读到的是用户输入那份。有一边不知道身份（没 sid）就算同一个、不硬切，
   *  跟卡片文案「按自己处理」保持一条线。 */
  function sameSession(a, b) {
    const x = a || {}, y = b || {};
    // 两种形状：whoami() 给的是 session_id，curOwner / 后端 owner 给的是 sid。
    // 只认一种的话另一方查出来是 undefined，会一路落到下面的「有一边不知道身份」
    // 分支 —— 看着不报错，实际恒判「同一个」，采集卡就永远展开、永远不折叠。
    const xsid = x.sid || x.session_id || "";
    const ysid = y.sid || y.session_id || "";
    if (!xsid || !ysid) return true;
    if (xsid !== ysid) return false;
    const p = String(x.ws || "").toLowerCase();
    const q = String(y.ws || "").toLowerCase();
    return !p || !q || p === q;
  }

  /** 这次采集是不是「我现在正看着的那个会话」起的。
   *
   *  【AI改】横幅是全页面共享的（采集器是进程级单例），而待办带上其它三类
   *  （选择题 / 清单卡 / 人工作业）的默认展开态都跟着当前会话走，这里比同一件事。 */
  function inOwnerSession() {
    return sameSession(curOwner, whoami());
  }

  /** 这一帧该不该展开：人点过听人的，没点过就跟着当前会话 ——
   *  当前会话的采集默认展开，别人的采集默认折叠（跟 .pd-row 的规则对齐）。 */
  function isOpen() {
    if (open === true || open === false) return open;
    return inOwnerSession();
  }

  function paintOpen() {
    const o = isOpen();
    if (bodyEl) bodyEl.style.display = o ? "flex" : "none";
    if (caretEl) caretEl.textContent = o ? "▾" : "▸";
  }

  /** 建（或复用）采集卡。形状跟待办带里的 .pd-row 一样：
   *  摘要行「● 采集中 00:12 · 5 条 ▸」，点开才是说明 + 去那个会话 + 结束采集。
   *
   *  【AI改】原来是一条平铺的长条（提示 / 计时 / 按钮全露在外面）：跟选择题、
   *  人工作业不是一个形状，还常年占着带子一整行。三类待办统一成折叠卡之后
   *  「点开 = 先切到它所属的会话」这条交互也就统一了 —— 展开采集卡会先切到
   *  发起这次采集的那个会话，接下来点「结束采集」，分析请求才落对地方。 */
  function ensureBar() {
    if (bar && bar.parentNode) return bar;
    const host = hostEl();
    if (!host) return null;

    bar = document.createElement("div");
    bar.id = "probeBar";
    bar.className = "pd-row pd-probe-row";
    bar.style.cssText = "border:1px solid var(--border);border-radius:8px;"
      + "background:rgba(61,158,255,.08);margin:0 0 4px;padding:2px 6px";

    const head = document.createElement("div");
    head.className = "pd-row-head";
    head.style.cssText = "display:flex;align-items:center;gap:6px;padding:2px 0;"
      + "cursor:pointer;font-size:12px;line-height:1.6";

    const dot = document.createElement("span");
    dot.textContent = "●";
    dot.style.cssText = "color:#3d9eff;flex:0 0 auto";

    timerText = document.createElement("span");
    timerText.style.cssText = "color:var(--fg);font-family:var(--mono);"
      + "white-space:nowrap;flex:0 0 auto";

    const spacer = document.createElement("span");
    spacer.style.cssText = "flex:1 1 auto";

    caretEl = document.createElement("span");
    caretEl.className = "pd-caret";
    caretEl.style.cssText = "flex:0 0 auto;width:10px;text-align:center;"
      + "color:#e8c46a";

    head.appendChild(dot);
    head.appendChild(timerText);
    head.appendChild(spacer);
    head.appendChild(caretEl);

    bodyEl = document.createElement("div");
    bodyEl.className = "pd-body";
    bodyEl.style.cssText = "display:none;flex-direction:column;align-items:flex-start;"
      + "gap:4px;margin:2px 0 4px 18px";

    hintText = document.createElement("span");
    hintText.textContent = "采集中，操作完点下面「结束采集」";
    hintText.style.cssText = "color:var(--muted)";

    const acts = document.createElement("div");
    acts.style.cssText = "display:flex;gap:6px";

    // 采集不是本会话起的时才显示：一点就切到发起方那个会话。
    goBtn = document.createElement("button");
    goBtn.className = "tbtn mini";
    goBtn.textContent = "去那个会话";
    goBtn.style.display = "none";
    goBtn.addEventListener("click", function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      const p = goOwner();
      if (p && typeof p.catch === "function") p.catch(function () {});
    });

    const stop = document.createElement("button");
    stop.className = "tbtn mini";
    stop.textContent = "结束采集";
    stop.addEventListener("click", function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      stopAndAnalyze();
    });

    acts.appendChild(goBtn);
    acts.appendChild(stop);
    bodyEl.appendChild(hintText);
    bodyEl.appendChild(acts);

    head.addEventListener("click", function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      // 展开时先把会话切到发起方：接着要点的「结束采集」会把分析请求发到
      // **当前会话**，先对齐落点，比事后解释「这是别人的采集」干净。
      // 先取当前态：下面 goOwner 一调，「当前会话」就换成了发起方，
      // 再调 isOpen() 得到的已经是切过去之后的值，取反会反成「收起」。
      const wasOpen = isOpen();
      if (!wasOpen) {
        const p = goOwner();
        if (p && typeof p.catch === "function") p.catch(function () {});
      }
      // 写成显式 true / false：null 是「跟着当前会话」，原地取反 null 会得到 true，
      // 「跟随」就永久丢了 —— 之后再切会话这张卡也不动了。
      open = !wasOpen;
      paintOpen();
    });

    bar.appendChild(head);
    bar.appendChild(bodyEl);
    host.appendChild(bar);
    paintOpen();
    return bar;
  }

  function hideBar() {
    if (bar && bar.parentNode) bar.parentNode.removeChild(bar);
    bar = null;
    bodyEl = null;
    caretEl = null;
    timerText = null;
    hintText = null;
    goBtn = null;
    curOwner = null;
    open = null;          // 下一次采集回到「跟着当前会话」，不是钉死折叠
  }

  /** 切到发起采集的那个会话。返回是否已经在（或成功切到）那边。
   *
   *  【AI改】以前只在主窗口给「去那个会话」，任务台直接 return（`IN_BOARD`），
   *  而「结束采集」又是全页面共用的 —— 在任务台结束别人的采集，分析请求就
   *  落到当前那个会话里。两边都得能切：主窗口按 workspace → 标签页两级切，
   *  任务台拿 dtSelect 选它自己列表里的那一项。 */
  async function goOwner(o) {
    const own = o || curOwner || {};
    if (!own.sid) return false;
    const mine = whoami();
    if (sameSession(own, mine)) return true;        // 就在发起方会话里（sid + ws 同口径）
    if (IN_BOARD) {
      if (typeof dtSelect !== "function") return false;
      // 跟 26-pending.js 的 pdGo 用同一形状：dtSelect 自己按 (kind, ws, id) 找项。
      try { await dtSelect({ kind: "chat", ws: own.ws, id: own.sid }); }
      catch (e) { return false; }
      return true;
    }
    if (typeof switchTab !== "function") return false;
    const key = (typeof tabKey === "function")
      ? tabKey(own.sid, own.ws || ((typeof S !== "undefined" && S) ? S.workspace : ""))
      : own.sid;
    switchTab(key);
    return true;
  }

  /** 把「谁发的这次采集」写进卡片的说明。
   *
   *  同一个会话 → 只是一句提示；不同会话 → 明说是谁的采集，并给「去那个会话」。
   *  **轮询期间不自动切会话**：用户可能正在看别的代码，被强行跳走比看见一行
   *  说明更烦。只有他动手点开卡片 / 点结束采集时才切（见 goOwner 的调用点）。 */
  function paintOwner(o) {
    curOwner = o;
    if (!hintText) return;
    const mine = whoami();
    const sid = o.sid || "";
    const same = sameSession(o, mine);
    const name = o.title || (sid ? sid : "");
    if (same) {
      hintText.textContent = name
        ? "这次采集是你本会话起的（" + name + "），操作完点下面「结束采集」"
        : "采集中，操作完点下面「结束采集」";
    } else if (o.kind === "handoff") {
      hintText.textContent = "另一件人工作业「" + (name || "未命名")
        + "」起的采集，不是你这一轮要的";
    } else {
      hintText.textContent = "另一个会话起的采集：" + (name || "未命名会话")
        + "。点「去那个会话」切过去";
    }
    if (goBtn) goBtn.style.display = same ? "none" : "";
  }

  function fmtDur(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    return String(Math.floor(s / 60)).padStart(2, "0") + ":"
      + String(s % 60).padStart(2, "0");
  }

  /** 用户点「结束采集」：停掉，然后让 AI 接着分析。 */
  async function stopAndAnalyze() {
    if (busy) return;
    busy = true;
    let summary = "已停止采集";
    let secs = 30;
    let owner = curOwner;
    try {
      const r = await api("/api/plugin/adb_tools/probe_stop", whoami());
      const res = (r && r.result) || {};
      summary = res.summary || summary;
      const d = res.data || {};
      if (d.elapsed) secs = Math.max(5, Math.min(300, Math.round(d.elapsed) + 3));
      if (d.owner) owner = d.owner;
    } catch (e) {
      toast("结束采集失败：" + e.message, true);
      busy = false;
      return;
    }
    hideBar();
    busy = false;
    toast(summary);

    // 交给 AI 去分析。**先切到发起采集的那个会话**：时间线写在那个工作区的
    // .ai/probe 下，发在当前会话里 AI 会拿一个自己没起过的采集当线索。
    // 切不动（列表里没那一项 / 会话已关）才退回到"写清楚落点"的老办法。
    const mine = whoami();
    // 跟折叠态、卡片文案用同一口径：同 sid 不同工作区也算「别人的」，得先切过去
    // —— 时间线写在**发起方那个工作区**的 .ai/probe 下。
    const other = !sameSession(owner, mine);
    const moved = other ? await goOwner(owner) : true;
    const ip = inputEl();     // 切完会话再取：主窗口的输入框跟着标签走
    if (!ip) return;
    // 模型侧已经没有 timeline 了（合成 logcat_search 之后删的）。采样本来就落盘，
    // 让它自己读文件 —— 比再开一条「回溯 N 秒 logcat」的新能力实在。
    const ask = "请分析刚才这 " + secs + " 秒里发生了什么："
      + "读本工作区 `.ai/probe/` 下最新的采样（含设备界面和电脑前台窗口）；"
      + "日志在本工作区 `.ai/temp/logcat/current.log`（采集前起过 logcat 流才有），"
      + "用 search_text 按关键词搜，两边对时间。";
    let text = ask;
    if (other && !moved) {
      const who = (owner && owner.title) ? "「" + owner.title + "」" : "另一个会话";
      text = "【采集已结束】注意：这次采集是 " + who + " 发起的，"
        + "时间线落在那个会话所属工作区的 .ai/probe 下（没能自动切过去）；"
        + "以下分析结果也应归到那边。\n" + ask;
    }
    // 输入框有草稿时**不覆盖** —— 那是用户正在写的东西，追加一句提示让他
    // 自己按回车，比擅自发出去礼貌。
    if (ip.value.trim()) {
      ip.value = ip.value.replace(/\s*$/, "") + "\n" + text;
      toast("已把「分析时间线」写进输入框，按 Enter 发送");
      return;
    }
    ip.value = text;
    sendNow();
  }

  async function tick() {
    // 页面在后台时不发请求：用户切走了，横幅也没人看
    if (document.hidden) return;
    let data;
    try {
      const r = await api("/api/plugin/adb_tools/probe_status", whoami());
      data = ((r && r.result) || {}).data || {};
    } catch (e) {
      return;                   // 插件被禁用 / 接口 404：静默，不刷屏
    }

    if (data.running) {
      ensureBar();
      paintOwner(data.owner || {});
      // 切会话不重建卡片（ensureBar 只在 running 变化时新建），折叠态得每拍对一次，
      // 否则在 A 会话起的采集、切到 B 之后还停在 A 的那一态，直到下一次 ensureBar。
      paintOpen();
      if (timerText) {
        timerText.textContent = "采集中 " + fmtDur(data.elapsed) + " · "
          + (data.count || 0) + " 条";
      }
    } else if (bar) {
      hideBar();                // 到点自动停 / 别的窗口点了结束
    }
  }

  setInterval(tick, POLL_MS);
  // 页面从后台回来时立刻对一次，别等两秒
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) tick();
  });
  // 任务台是异步建 DOM 的（dtBuild 要等会话列表到位），先对一次
  setTimeout(tick, 1200);
})();
