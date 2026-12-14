// 聊天正文 Markdown 渲染的**纯函数区**，外加后台线程调度。
//
// 这个文件有两种加载方式，内容必须对两者都成立：
//   · 主线程：index.html 里 <script src="/html/js/01-md-core.js">，全局暴露
//     escHtml / mdToHtml / sanitizeText …
//   · Worker：new Worker("/html/js/01-md-core.js") —— 见下面的 mdAsync。
// 所以这里**不许碰 document / window**：一碰 worker 就抛错，渲染退回主线程。
//
// 为什么单拆一个文件：sanitizeText + mdToHtml 是纯字符串正则，一万字正文跑
// 一遍几十毫秒，流式一秒几十个 delta 就是主线程被占满 —— 表现是"一边生成
// 一边滚，卡得划不动"，任务台那边还会把每秒的轮询挤掉。放进 worker 之后主
// 线程只剩一次 innerHTML 赋值（DOM 那步规范上本来就离不开主线程）。
// 实现**只有这一份**，主线程和 worker 共用，不会出现两处各改一半。

// ---- 极简 Markdown 渲染（自己实现，不引外部库） ----
function escHtml(s) {
  // 只转 & 和 < ：HTML 里 > 不是必须转义的，
  // 而转成 &gt; 之后行首的引用标记 "> xxx" 就没法识别了
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;");
}

function escAttr(s) {
  return String(s).replace(/&/g, "&amp;").replace(/"/g, "&quot;")
    .replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/** escHtml 的逆操作 —— 只用于把「已转义的正文」还原成真路径再塞进属性。 */
function unescHtml(s) {
  return String(s).replace(/&lt;/g, "<").replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, "&");
}

// ---- 正文里的文件路径认出来、变成能点的链接 ----
//
// 场景：AI 回复「结论已写入 500_LinkCommon/aacplib/md/xxx.md」，以前这串只是
// 普通文字，想看得自己开文件树一层层找。现在点一下就 openInEditor。
//
// 正则刻意写得很窄，宁可漏认也不乱认 —— 这段是作用在**所有**聊天正文和
// Markdown 预览上的，误判一次就是满屏蓝色下划线：
//   · 必须至少有一级目录（`a/b.md` 才算）。单个 `index.html` 不当路径 ——
//     正文里 "改 index.html" 十有八九是在说某目录下的它，点了也是错。
//   · 最后一段必须带扩展名。`/sys/class/udc/state` 这种就没扩展名，
//     正是我们**不想**链接的（那是设备里的伪文件，本地根本不存在）。
//   · 字符集是白名单：英文、数字、下划线、点、横线、中文。空格/引号/括号
//     /逗号/竖线/星号/问号都不吃，否则「见 a/b.md，还有…」会把逗号带进去。
//   · 可选的 `:123` 当行号（`src/a.js:124`），跳过去直接定位。
//   · `ssh://` 远程全路径单列一支、并放在最前：下面的盘符分支只要求「一个字母 + 冒号」，
//     `ssh://…` 里的 `h:` 正好符合，会被从 `h` 起匹配、开头 `ss` 吞掉。
//     已知限制：ssh 分支的字符类会把行尾的 `:29` 一起吃掉 —— 远程路径的行号不再单独
//     捕获（盘符/相对分支靠 `(?::(\d{1,6}))?` 拿行号，ssh 分支拿到行号也是尾巴的一部分）。
const FILE_PATH_RE = /(?:ssh:\/\/[^\s"'<>|，。；：、）】\u4e00-\u9fa5]+|(?:[A-Za-z]:)?[\\/]?(?:[A-Za-z0-9_.\-\u4e00-\u9fa5]+[\\/])+[A-Za-z0-9_.\-\u4e00-\u9fa5]+\.[A-Za-z0-9]{1,12})(?::(\d{1,6}))?/g;

// 第二套认法（任务台 `dtLinkify` 用）：消息纯文本节点里的路径。
//   D:\workspace\demo\temp\md\x.md   （绝对）
//   temp\md\x.md / src/main/X.kt   （相对会话所属工作区）
// 和上面 FILE_PATH_RE 刻意不同、不能合并：
//   · 中文**显式排除**（上面的白名单含中文并支持 `:行号`，这里反过来 ——
//     `D:\a\b.md分析` 会把"分析"一起吃进去）；
//   · 不吃 `:行号`（纯文本里 `a.kt:12` 多半是在说别的东西）；
//   · 绝对路径那段允许任意非空白字符直到扩展名，能认带空格以外的长路径。
//   · `ssh://` 远程全路径单列一支、放在最前（和上面的 FILE_PATH_RE 同一个理由），
//     盘符分支再加一个前置断言 `(?<![A-Za-z0-9_.:-])`：`ssh://h…` 和 `http://h…`
//     里的 `h:`、`p:` 都长得像盘符，断言挡住前面还有字母/冒号的情况。
const DT_FILE_RE = new RegExp(
  "(?:ssh://[^\\s\"'<>|，。；：、）】\\u4e00-\\u9fa5]+"
  + "|(?<![A-Za-z0-9_.:-])[A-Za-z]:[\\\\/][^\\s\"'<>|，。；：、）】\\u4e00-\\u9fa5]+"
  + "|(?:[\\w.\\-]+[\\\\/])+[\\w.\\-]+\\.(?:md|txt|kt|java|xml|json|py|js|ts|html|css|gradle|properties|ya?ml|log|png|jpe?g))",
  "g"
);

/**
 * 「路径 → `<a class="file-jump">`」的唯一构造点。
 *
 * `text` 是**已经转义好的 HTML 片段**（正文里就是原串，行内码里是
 * `<code class="md-code">…</code>`），原样放进链接体。
 * 以前 `linkifyFiles` 和 `renderInlineCode` 各拼一份，属性顺序和 `title`
 * 文案都得改两处。
 */
function makeFileLink(path, line, text) {
  return '<a class="file-jump" href="#" data-file="' + escAttr(path) + '"'
    + (line ? ' data-line="' + line + '"' : "")
    + ' title="在编辑器中打开">' + text + "</a>";
}

/** 整串就是一句路径时返回 {path, line}，否则 null。 */
function matchFilePath(s) {
  const text = String(s || "").trim();
  if (!text) return null;
  FILE_PATH_RE.lastIndex = 0;
  const m = FILE_PATH_RE.exec(text);
  if (!m || m[0] !== text) return null;
  const line = m[1] ? parseInt(m[1], 10) : 0;
  return { path: line ? text.slice(0, text.length - m[1].length - 1) : text, line };
}

/** 把一段**纯文本**（无 HTML 标签）里的路径换成链接。 */
function linkifyFiles(t) {
  return String(t).replace(FILE_PATH_RE, (m, line, offset, whole) => {
    // `http://a.b/c.md` 会被从第二个 `/` 起当成路径 —— 前一个字符是 `/`
    // 说明它只是某个更长 URL 的尾巴，别动。
    const prev = offset > 0 ? whole.charAt(offset - 1) : "";
    if (prev && /[\\/:A-Za-z0-9_.-]/.test(prev)) return m;
    const path = line ? m.slice(0, m.length - line.length - 1) : m;
    return makeFileLink(unescHtml(path), line, m);
  });
}

/** 行内代码：路径的话外面再包一层链接（保留灰色代码块外观）。 */
function renderInlineCode(rawHtml) {
  const code = '<code class="md-code">' + rawHtml + "</code>";
  const f = matchFilePath(unescHtml(rawHtml));
  if (!f) return code;
  return makeFileLink(f.path, f.line, code);
}

// 正文净化：把不该出现在气泡里的东西剥掉。
//
// 为什么必须有这一层：模型在某些情况下不走原生 tool_calls，而是把调用
// 写成正文里的 XML/DSML 标记。后端有兜底解析，但解析会晚一步（要等这一轮
// 流完），流式期间这些标记已经一路 delta 显示在用户眼前了 —— 用户看到的就是
// 一大段 <|DSML|invoke ...>。
//
// 另外后端收尾时会把工具轨迹拼成 <trace>...</trace> 塞进 final 文本，
// 那是给「刷新后还原工具行」用的（见 parseTrace），不该当正文显示。
function sanitizeText(text) {
  let s = String(text || "");
  // 1) 整块 <trace>...</trace>（连同内容一起）—— 历史还原靠 parseTrace，不靠正文
  s = s.replace(/<trace>[\s\S]*?<\/trace>/gi, "");
  // 2) 落单的 <trace> / </trace>（流式途中断在半截时会出现）
  s = s.replace(/<\/?trace>/gi, "");
  // 2.5) 模型自创的旁白标签 <fw>…</fw>（"为什么这么多 fw"就是它）。
  //      只剥壳、保留里面的字 —— 那些短句是有意义的过程说明，去掉标签读着正常。
  s = s.replace(/<\/?fw\s*>/gi, "");
  // 3) 裸露的工具调用标记：DSML 形态（含全角竖线）、<invoke>、<tool_xxx> 块
  s = s.replace(/<\|+[\s\S]{0,20}?DSML[\s\S]*?<\/\|+[\s\S]{0,20}?invoke\s*>/gi, "");
  s = s.replace(/<invokes?[\s\S]*?<\/invokes?>/gi, "");
  s = s.replace(/<(?:tool[_-]?\w+|\w+?_tools?)\b[\s\S]*?<\/\1\s*>/gi, "");
  // 3.5) 模型自创的「结果块」：<result><name>x</name><arguments><parameter …>。
  //      只认块内同时出现 <name> 和 <parameter 的完整形态 —— 正文里单独提一句
  //      <result> 这种词不该被误删。
  s = s.replace(/<result\b[^>]*>[\s\S]*?<\/result\s*>/gi, (m) => (
    /<name\b/i.test(m) && /<parameter\b/i.test(m) ? "" : m
  ));
  // 3.6) 流式期间块还没闭合（</result> 没到）：上面那条成对规则匹配不上，
  //      整段 XML 会一路糊在屏幕上。这种块的开头固定是 <result> + <name>，
  //      特征够硬，直接把尾巴砍掉（等收尾时后端会把它解析成真正的调用）。
  const rs = s.search(/<result\b[^>]*>\s*<name\b/i);
  if (rs >= 0 && !/<\/result\s*>/i.test(s.slice(rs))) s = s.slice(0, rs);
  // 3.7) 模型把工具参数也写成标签（</conclusion> <next></next> <memory>…</memory>），
  //      后端块正则只吃最外层，里层这些会漏在正文里。只在「确实像残片」时剥 ——
  //      出现 </result> / </arguments> 这种闭合才认定是漏出来的调用尾巴，
  //      正文里正常讲 <next> 这种词不动。
  //      </name> 单独算一条触发线：<result> 块被上层规则吃掉了、只留下
  //      `<name>finish_stage</name>` 的时候，前面两个闭合都不在，残片就露在屏上。
  if (/<\/result\s*>|<\/arguments?\s*>|<\/name\s*>/i.test(s)) {
    // `<name>工具名</name>` 和 `<parameter name="x">值</parameter>` 连内容一起删：
    // 它们只承载工具名和参数值，留在正文里就是一串看不懂的碎片。普通剥壳正则
    // 不吃属性，`<parameter name=…>` 的开标签靠它剥不掉，所以单独一条。
    s = s.replace(/<name\b[^>]*>[\s\S]*?<\/name\s*>/gi, "");
    s = s.replace(/<parameter\b[^>]*>[\s\S]*?<\/parameter\s*>/gi, "");
    s = s.replace(/<\/?(?:result|arguments?|name|parameter|conclusion|next|memory|memory_weight)\s*>/gi, "");
  }
  // 4) 开标签没闭合（模型输出到一半被截断）。只在这一种形态才砍尾巴：
  //    标记出现后，剩下的内容几乎全是标签/参数，或者标记就在末尾。
  //    不能无条件砍 —— 正文里正常解释「模型会写 <invoke name="x"> 这种格式」
  //    会被误伤成半句话。
  const tailPat = /<\|*\s*DSML[\s\S]*$|<invokes?\s+name=[^>]*>[\s\S]*$|<tool[_-]?\w+[^>]*>\s*$/i;
  const m2 = tailPat.exec(s);
  if (m2) {
    const after = m2[0];
    // 只有「标签之后没有实质正文」才砍：去掉所有标签后剩下的可读字符很少
    const readable = after.replace(/<[^>]*>/g, "").replace(/\s+/g, "");
    if (readable.length <= 8) s = s.slice(0, m2.index);
  }
  return s;
}

function mdToHtml(src) {
  const codes = [];   // ``` 代码块
  const spans = [];   // `行内代码`

  let s = escHtml(src);

  // 先把代码摘出来，免得里面的内容被后面的规则误伤
  s = s.replace(/```[ \t]*[a-zA-Z0-9_+-]*\n([\s\S]*?)```/g, (m, code) => {
    codes.push('<pre class="md-pre"><code>' + code.replace(/\n$/, "") + "</code></pre>");
    return "\u0001C" + (codes.length - 1) + "\u0001";
  });
  s = s.replace(/`([^`\n]+)`/g, (m, code) => {
    spans.push(renderInlineCode(code));
    return "\u0001S" + (spans.length - 1) + "\u0001";
  });

  function inline(t) {
    // Markdown 链接先摘成占位符。不摘的话下面扫文件路径时会把 href 里的
    // `md/x.md` 也变成 <a>，`[标题](路径)` 就被撕成 `[标题](<a ...>)`。
    const links = [];
    t = t.replace(/\[([^\]]*)\]\(([^)\s]+)\)/g, (m, text, href) => {
      links.push(/^\s*(javascript|data|vbscript):/i.test(href)
        ? text
        : '<a href="' + href + '" target="_blank" rel="noreferrer noopener">' + text + "</a>");
      return "\u0001L" + (links.length - 1) + "\u0001";
    });
    t = t
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/__([^_]+)__/g, "<strong>$1</strong>")
      .replace(/(^|[^*\w])\*([^*\n]+)\*/g, "$1<em>$2</em>")
      .replace(/~~([^~]+)~~/g, "<del>$1</del>");
    // 放在强调之后、还原链接与行内代码之前：这时文本里最大的干扰（链接）
    // 已经是占位符，而 <strong> 这类标签本身不含路径字符，扫过去不会误伤。
    t = linkifyFiles(t);
    t = t.replace(/\u0001L(\d+)\u0001/g, (m, i) => links[+i]);
    return t.replace(/\u0001S(\d+)\u0001/g, (m, i) => spans[+i]);
  }

  const out = [];
  let listType = "";
  let inQuote = false;
  // 表格：连续的 | 开头行，第二行是 |---|---| 分隔线。
  // 注意先于列表/段落判断，且行内走 inline()（表格里常有 **加粗**）
  const isRow = (l) => /^\s*\|.*\|\s*$/.test(l);
  const isSep = (l) => /^\s*\|(\s*:?-{2,}:?\s*\|)+\s*$/.test(l);
  const cells = (l) => l.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(c => c.trim());

  const closeList = () => { if (listType) { out.push("</" + listType + ">"); listType = ""; } };
  const closeQuote = () => { if (inQuote) { out.push("</blockquote>"); inQuote = false; } };

  const lines = s.split("\n");
  for (let li = 0; li < lines.length; li++) {
    const line = lines[li];
    if (line === "\u0001EATEN") continue;   // 已被表格消费的行

    const ph = line.match(/^\u0001C(\d+)\u0001\s*$/);
    if (ph) { closeList(); closeQuote(); out.push(codes[+ph[1]]); continue; }

    if (!line.trim()) { closeList(); closeQuote(); continue; }

    const h = line.match(/^(#{1,6})\s+(.*)$/);
    if (h) {
      closeList(); closeQuote();
      const n = h[1].length;
      out.push("<h" + n + ">" + inline(h[2]) + "</h" + n + ">");
      continue;
    }

    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
      closeList(); closeQuote(); out.push("<hr>"); continue;
    }

    // 表格：当前行是 |...| 且下一行是 |---|---|，就把连续行收成一张表
    if (isRow(line) && li + 1 < lines.length && isSep(lines[li + 1])) {
      closeList(); closeQuote();
      const rows = [];
      let j = li;
      while (j < lines.length && isRow(lines[j])) { rows.push(cells(lines[j])); j++; }
      let t = '<table class="md-table"><thead><tr>'
        + rows[0].map(c => "<th>" + inline(c) + "</th>").join("") + "</tr></thead><tbody>";
      for (let k = 2; k < rows.length; k++) {
        t += "<tr>" + rows[k].map(c => "<td>" + inline(c) + "</td>").join("") + "</tr>";
      }
      t += "</tbody></table>";
      out.push(t);
      for (let k = li; k < j; k++) lines[k] = "\u0001EATEN";  // 标记已消费
      continue;
    }

    const q = line.match(/^(?:&gt;|>)\s?(.*)$/);   // 兼容已转义的 &gt;
    if (q) {
      closeList();
      if (!inQuote) { out.push("<blockquote>"); inQuote = true; }
      out.push("<p>" + inline(q[1]) + "</p>");
      continue;
    }
    closeQuote();

    const ul = line.match(/^\s*[-*+]\s+(.*)$/);
    if (ul) {
      if (listType !== "ul") { closeList(); out.push("<ul>"); listType = "ul"; }
      out.push("<li>" + inline(ul[1]) + "</li>");
      continue;
    }

    const ol = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (ol) {
      if (listType !== "ol") { closeList(); out.push("<ol>"); listType = "ol"; }
      out.push("<li>" + inline(ol[1]) + "</li>");
      continue;
    }

    closeList();
    out.push("<p>" + inline(line) + "</p>");
  }
  closeList(); closeQuote();
  return out.join("\n");
}

// ---------------------------------------------------------------------------
// worker 入口
// ---------------------------------------------------------------------------
// 本文件被 new Worker(...) 加载时（worker 里没有 document），把渲染挂上消息
// 循环。主线程加载时这段整块不执行。
if (typeof importScripts === "function" && typeof document === "undefined") {
  self.onmessage = (e) => {
    const d = e.data || {};
    let clean = "";
    let html = "";
    try {
      clean = sanitizeText(d.src);
      html = mdToHtml(clean);
    } catch (_) {
      // 渲染崩了也得回包，否则主线程那一条正文永远等不到结果（一片空白）。
      // 兜底必须保住换行：以前回 escHtml 纯文本，而 .bubble 是 white-space:normal，
      // 换行一塌、`**`/反引号裸奔，整段正文挤成一行 —— 崩一次全站看着就像坏了。
      html = mdLongHtml(clean);
    }
    self.postMessage({ id: d.id, text: clean, html: html });
  };
}

// ---------------------------------------------------------------------------
// 后台线程调度（只在主线程用）
// ---------------------------------------------------------------------------
// mdAsync(key, src, cb)：把 src 交给 worker 渲染，结果回来调 cb(html, clean)。
//   · key    用来「同一条正文只保留最新一版」（直接传 DOM 节点就行）。上一版
//            还没算完就有新版进来时，上一版直接作废 —— 不会把过期内容画回
//            界面，也不会让队列越排越旧。
//   · clean  是 worker 净化（sanitizeText）之后的文本。调用方要判长度（比如
//            超长正文退回 <pre>）就看它，不用自己在主线程再净化一遍。
// worker 建不出来（离线 / 被 CSP 挡 / 脚本挂了）时**同步兜底**：cb 照样被调
// 一次，只是回到老路径，界面不会空白。
let _MD_W = undefined;      // undefined=还没建；null=建失败，之后一律同步
let _MD_BUSY = false;
let _MD_SEQ = 0;
let _MD_CUR = null;         // 正在算的那件 {id, key, cb}
const _MD_Q = [];           // 等着的活（先进先出）
const _MD_HELD = new Map(); // key -> 那一件，同 key 只留最新

function _mdDone(job, html, clean) {
  try { job.cb(html, clean); } catch (_) { /* 调用方自己的错，别拖垮队列 */ }
}

function _mdWorker() {
  if (_MD_W !== undefined) return _MD_W;
  try {
    _MD_W = new Worker("/html/js/01-md-core.js");
    _MD_W.onmessage = (e) => {
      const d = e.data || {};
      _MD_BUSY = false;
      const cur = _MD_CUR;
      _MD_CUR = null;
      // 已经有更新的一版在等 → 这一版的结果不画（画上去也是立刻被覆盖，白闪一下）
      const newer = cur ? _MD_HELD.get(cur.key) : null;
      if (cur && !newer && d.id === _MD_SEQ) _mdDone(cur, d.html, d.text);
      if (cur && newer) _MD_Q.push(newer);
      _mdPump();
    };
    _MD_W.onerror = () => {
      // 脚本取不到 / worker 里抛错：废掉它，退回同步路径
      try { _MD_W.terminate(); } catch (_) {}
      _MD_W = null;
      _MD_BUSY = false;
      const cur = _MD_CUR;
      _MD_CUR = null;
      // 正在算的那件用同步补上，否则调用方永远等不到回调（界面一片空白）
      if (cur) {
        const clean = sanitizeText(cur.src);
        _mdDone(cur, mdToHtml(clean), clean);
      }
      _mdPump();
    };
  } catch (_) {
    _MD_W = null;
  }
  return _MD_W;
}

//: 超过这个长度就不再走 Markdown。mdToHtml 是一条条正则替换，几万字要跑几百
//: 毫秒，而这段文本在主界面流式时每来一段要算一次、任务台每秒轮询还要重算
//: 一次 —— 交付步的结论动辄几万字，那就是"交付的时候卡一下"。降级成 <pre>
//: 只是排版朴素，内容一个字不少，比让界面停住强。判据与降级 HTML 只有这一份。
const MD_LONG_MAX = 40000;

/** 这段正文该不该降级成 <pre>。 */
function mdIsLong(text) {
  return String(text == null ? "" : text).length > MD_LONG_MAX;
}

/** 降级后的 HTML：内容原样，只做转义。 */
function mdLongHtml(text) {
  return '<pre class="dt-md-long">' + escHtml(text) + "</pre>";
}

function _mdPump() {
  if (_MD_BUSY) return;
  while (_MD_Q.length) {
    const job = _MD_Q.shift();
    _MD_HELD.delete(job.key);
    // 超长正文不派给 worker：派过去也是白跑一遍正则再把结果丢掉。按**原始长度**
    // 判，省掉主线程这趟 sanitizeText —— 它只会缩短字符串，原始短就一定不超。
    if (job.src.length > MD_LONG_MAX) {
      const clean = sanitizeText(job.src);
      _mdDone(job, mdLongHtml(clean), clean);
      continue;
    }
    const w = _mdWorker();
    if (w) {
      try {
        _MD_BUSY = true;
        _MD_CUR = job;
        w.postMessage({ id: ++_MD_SEQ, src: job.src });
        return;
      } catch (_) {
        _MD_BUSY = false;
        _MD_CUR = null;
      }
    }
    // 没有 worker（或发不出去）：同步算完接着下一件
    const clean = sanitizeText(job.src);
    _mdDone(job, mdToHtml(clean), clean);
  }
}

function mdAsync(key, src, cb) {
  src = String(src == null ? "" : src);
  // 同一个 key 已经有一版在排队：换成最新的，不新增（排队只会越排越旧）
  const held = _MD_HELD.get(key);
  if (held) { held.src = src; held.cb = cb; return; }
  // 正在算这个 key 的上一版：先挂起，等这一件算完再接着算最新这版
  if (_MD_CUR && _MD_CUR.key === key) {
    _MD_HELD.set(key, { key: key, src: src, cb: cb });
    return;
  }
  const job = { key: key, src: src, cb: cb };
  _MD_HELD.set(key, job);
  _MD_Q.push(job);
  _mdPump();
}

// 埋点：mdToHtml 是纯函数、调用点很多，包一层比改内部省事也不会漏分支。
// 单次 ≥300ms 记一条（带源码长度）—— 交付那一下"卡死"到底是哪一段正文，
// 拿它和 scroll.task 的 paint 条对时间即可。
(function () {
  const raw = mdToHtml;
  // 这里自己算时间，不借 02-segs-paint.js 的 `_segNow`：01 先加载，
  // 借用会让「哪个文件先到」变成一个隐式依赖。
  const now = () => (typeof performance !== "undefined" && performance.now)
    ? performance.now() : Date.now();
  // 埋点只在主线程做：worker 是 new Worker("/html/js/01-md-core.js")，只加载
  // 本文件，00-core.js 的 rtCur / rtScroll 在那边根本不存在。以前这里无条件
  // 调 rtCur，worker 里每次渲染都抛 ReferenceError，被上面 onmessage 的
  // catch 吞成纯文本回包 —— 正文挤成一行、卡片全退化，而异常没逃出 worker，
  // _MD_W.onerror 也就永远不触发，同步兜底接不上。
  const traced = (typeof rtCur === "function");
  mdToHtml = function (src) {
    const t0 = now();
    const self = this, args = arguments;
    const r = traced
      ? rtCur("md", function () { return raw.apply(self, args); })
      : raw.apply(self, args);
    const dt = now() - t0;
    if (dt >= 300 && typeof rtScroll === "function") {
      try {
        rtScroll("scroll.task", "mdToHtml 慢", {
          path: "md", ms: Math.round(dt), len: String(src || "").length,
        });
      } catch (e) { /* 埋点不能影响业务 */ }
    }
    return r;
  };
})();
