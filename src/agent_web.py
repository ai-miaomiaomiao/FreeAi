"""极简联网取数：只做 GET + 去标签，不执行任何东西。

为什么单独开一个模块而不是让助理用 run_command：
微信是公开信道。给助理 run_command 等于把整台机器交出去 —— 借手机的人
一句「curl xxx | bash」就够了。这里只暴露一个能力：把一个 http(s) 地址
取回来、去掉 HTML 标签、截断到可读长度。它读不到本地文件、写不了盘、
执行不了命令，最坏情况只是取回一堆没用的文本。

为什么不用第三方解析库（bs4/lxml）：
这个工程刻意保持零第三方依赖（除了上游协议必需的 requests）。
用正则粗剥标签对「查天气、看新闻」足够了 —— 真正的结构化数据
（天气 API、RSS）本来就是 JSON/XML，剥完一样能读。需要精准解析
某个站点的 DOM 时，再考虑给特定站点写适配器。

抓不到正文的常见原因（写给以后的自己）：
    * 站点要 JS 渲染（微博、知乎、大部分 SPA）—— 普通模式只能拿到空壳，
      传 render=True 走本机无头 Chrome 把 JS 跑完再取
    * 站点有反爬，直接 403 —— 换 UA 也没用，别在代码里硬刚
    * 返回的是 GBK 页面 —— 按 charset_normalizer 猜，猜不到才退 utf-8
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse

import requests

# 上限压得比较紧：这个文本最终要塞进模型的上下文，动辄几百 KB 的 HTML
# 只会白烧 token，而且模型看到满屏 <div> 也没法提炼。
MAX_BYTES = 1_500_000     # 只读这么多字节就断开，别把内存撑爆
MAX_TEXT = 12_000         # 剥完标签后真正交给模型的字符数
#: 调用方可以自己放大 max_text，但不是无上限：再大就是在烧上下文，
#: 真要"从长页面里取某几段"应该用 grep 参数，而不是把整页塞进来。
MAX_TEXT_CAP = 60_000
TIMEOUT = 15

# 假装成普通浏览器。不少站点对 requests 默认 UA 直接 403，
# 但也不做伪装过头的事（不改 Accept-Language、不伪造 referer）。
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# 这些标签包着的内容是「给机器看的」或「给浏览器用的」，剥掉更干净
_DROP_BLOCKS = re.compile(
    r"<(script|style|noscript|svg|canvas|iframe)\b[^>]*>.*?</\1\s*>",
    re.S | re.I)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
# 块级标签换成换行，否则整篇会挤成一行，模型分不清哪句是标题
_BLOCK_RE = re.compile(
    r"</?(?:p|div|br|li|tr|h[1-6]|section|article|header|footer|table|ul|ol"
    r"|dd|dt|blockquote|pre|figure|figcaption)\b[^>]*>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"[ \t\u00a0]+")
_NL_RE = re.compile(r"\n{3,}")

# 这些标签里的内容通常是导航/页脚噪音，整块丢掉能省不少 token
_NOISE_RE = re.compile(
    r"<(nav|aside|footer)\b[^>]*>.*?</\1\s*>", re.S | re.I)


def _guess_encoding(raw: bytes) -> str:
    """猜一段字节的编码，猜不出来就 utf-8。

    为什么不用 requests 的 apparent_encoding：那个属性走 r.content，
    stream=True 时流已被 iter_content 读光，再碰就是 RuntimeError。

    为什么优先 charset_normalizer：requests 2.3x 起自带的是它
    （chardet 早就不是 requests 的依赖了）。以前这里 import chardet，
    失败被 except 静默吞掉 → 等于永远返回 utf-8，GBK 页面必乱码。
    """
    sample = raw[:65536]
    try:
        from charset_normalizer import from_bytes
        best = from_bytes(sample).best()
        enc = (getattr(best, "encoding", "") or "").strip()
        # ascii 是 utf-8 的子集，别专门去用它（纯中文页不可能，但混排页会被判成 ascii）
        if enc and enc.lower() not in ("ascii", "windows-1252"):
            return enc
    except Exception:
        pass
    # 装了 chardet 就用（可选），没装是常态 —— 不在这里静默吞掉整段逻辑
    try:
        import chardet
        guess = chardet.detect(sample) or {}
        enc = (guess.get("encoding") or "").strip()
        conf = guess.get("confidence") or 0
        # 置信度太低时别信它，GBK/UTF-8 乱猜不如直接 utf-8 + replace
        if enc and conf >= 0.7 and enc.lower() not in ("ascii", "windows-1252"):
            return enc
    except Exception:
        pass
    return "utf-8"


def html_to_text(html: str) -> str:
    """把 HTML 粗剥成可读文本。够用就行，不追求完美。"""
    if not html:
        return ""
    s = _COMMENT_RE.sub(" ", html)
    s = _DROP_BLOCKS.sub(" ", s)
    s = _NOISE_RE.sub(" ", s)
    s = _BLOCK_RE.sub("\n", s)        # 块级边界 -> 换行
    s = _TAG_RE.sub("", s)            # 剩下的行内标签直接抹掉
    # 实体只处理最常见的几个。完整解码要 html.unescape，但它会把
    # &nbsp; 变成 \xa0 之类，反而更难处理，不如手动换掉高频的几个。
    for a, b in (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"),
                 ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'"),
                 ("&ldquo;", "“"), ("&rdquo;", "”")):
        s = s.replace(a, b)
    s = _SPACE_RE.sub(" ", s)
    s = "\n".join(ln.strip() for ln in s.splitlines())
    s = _NL_RE.sub("\n\n", s)
    return s.strip()


def _post(url: str, **kw):
    """POST，代理连不上时自动直连重试一次（同 `_get`）。

    DeepSeek 官方 search / fetch 接口走这里；它们的失败同样是
    「系统代理还开着但进程没了」导致的 10054。
    """
    try:
        return requests.post(url, **kw)
    except requests.RequestException:
        sess = requests.Session()
        sess.trust_env = False
        return sess.post(url, **kw)


def _proxy_broken() -> bool:
    """模型请求那边已经确认系统代理连不上时，这里就别再白试一遍。

    `agent_llm._PROXY_BROKEN` 是一次失败后的全局结论（进程内）。抓网页和
    模型请求共用同一个网络环境，那边判死了这边也没必要再撞。
    """
    try:
        import agent_llm
        return bool(getattr(agent_llm, "_PROXY_BROKEN", False))
    except Exception:
        return False


def _norm_headers(headers) -> dict:
    """把调用方给的 headers 规整成 str->str，非法项丢掉、不抛错。

    只透传，不做任何"帮着伪装一下"的加工（不改 Accept-Language、
    不伪造 Referer）：凭据和身份由调用方自己负责，工具层不猜。
    """
    if not isinstance(headers, dict):
        return {}
    out = {}
    for k, v in headers.items():
        k, v = str(k or "").strip(), str(v if v is not None else "").strip()
        # 带换行的 header 会被 requests 直接拒掉，报错信息还看不懂，
        # 这里先挡一层，让它变成"这个头没生效"而不是整个请求炸掉。
        if not k or "\n" in k or "\r" in k or "\n" in v or "\r" in v:
            continue
        out[k] = v
    return out


def cookie_header(cookie) -> str:
    """cookie 既收整串（``"a=1; b=2"``）也收字典（``{"a": "1"}``）。

    只拼成 Cookie 头，不做域匹配、不落盘、不持久化 —— 传一次用一次。
    """
    if not cookie:
        return ""
    if isinstance(cookie, dict):
        return "; ".join("%s=%s" % (str(k).strip(), str(v).strip())
                         for k, v in cookie.items() if str(k).strip())
    return str(cookie).strip().replace("\n", "").replace("\r", "")


def _get(url: str, headers: dict = None, timeout: int = TIMEOUT) -> tuple:
    """发一个 GET，返回 ``(ok, body, status, err, ctype)``。

    fetch 和 search 共用：stream 边读边攒、编码先看 header 再猜。

    代理兜底：系统代理连不上时（代理软件退了、系统代理还开着），这里拿到
    的是 10054 / ProxyError；直连往往反而是通的，所以再试一次不带代理的。
    """
    broken = _proxy_broken()
    result = _get_with(url, trust_env=not broken, headers=headers, timeout=timeout)
    if result[0] or broken:
        return result
    # 第一次失败就无条件直连再试一次。不做「错误串像不像代理问题」的判断：
    # 代理接受连接后立刻断开时是 10054（像上游挂了），超时也看不出是代理，
    # 猜错方向就会漏掉真正的病因。多打一次 GET 比让人从错误信息里猜便宜。
    retry = _get_with(url, trust_env=False, headers=headers, timeout=timeout)
    return retry if retry[0] else result


def _get_with(url: str, trust_env: bool, headers: dict = None,
              timeout: int = TIMEOUT) -> tuple:
    """`_get` 的实际实现。`trust_env=False` 表示不走系统代理。"""
    try:
        sess = requests.Session()
        sess.trust_env = trust_env
        # UA 是默认值，调用方给的 headers 覆盖它（同名键后写赢）
        hdrs = {"User-Agent": UA}
        hdrs.update(_norm_headers(headers))
        # stream=True + 手动读：防止对方返回一个几百 MB 的流把内存吃光
        with sess.get(url, headers=hdrs, timeout=timeout,
                      stream=True, allow_redirects=True) as r:
            status = r.status_code
            raw = b""
            for chunk in r.iter_content(65536):
                raw += chunk
                if len(raw) >= MAX_BYTES:
                    break
            # 编码优先看 header，其次猜。中文站点猜错的概率不低，
            # 但比一律按 utf-8 解要强（GBK 会整篇变问号）。
            # 坑：不能用 r.apparent_encoding —— 它内部读 r.content，
            # 而 stream=True 下手动 iter_content 已经把流消费掉了，
            # 再访问会抛 "The content for this response was already consumed"。
            # 所以这里直接对已读到的 raw 猜，用 requests 自带的 chardet。
            enc = (r.encoding or "").strip()
            if not enc or enc.lower() in ("iso-8859-1", "latin-1"):
                enc = _guess_encoding(raw)
            try:
                body = raw.decode(enc, "replace")
            except (LookupError, TypeError):
                body = raw.decode("utf-8", "replace")
            ctype = (r.headers.get("Content-Type") or "").lower()
            return True, body, status, "", ctype
    except requests.Timeout:
        return False, "", 0, "请求超时（%d 秒）" % timeout, ""
    except requests.RequestException as e:
        return False, "", 0, "请求失败：%s" % e, ""


#: 正文短于这个长度、又命中下面的特征词，就判定"没真拿到内容"。
#: 阈值不能大：正常文章里出现"请登录 / 验证码"（评论区、登录按钮）很常见，
#: 只有**整页就这么点字**的时候才说明抓到的是登录页本身。
_BLOCK_MIN_CHARS = 1500

#: 强特征词：整页只有这一样东西时才会出现，命中一个就够下结论。
#: `login` / `password` 这类英语单词在正常文章里到处都是
#: （"how to reset your password"），放进强词会让
#: 一篇 1400 字的英文短文被判成登录页，直接抓失败。
_BLOCK_STRONG = (
    "请登录", "请先登录", "用户登录", "账号登录", "登录后查看", "扫码登录",
    "登录名", "忘记密码",
    "安全验证", "人机验证", "验证码", "访问被拒绝", "access denied",
    "just a moment", "checking your browser", "cloudflare",
    "403 forbidden", "401 unauthorized", "requires authentication",
)
#: 弱特征词：正常页面里也常见（右上角一个"登录"按钮、正文里一个 password），
#: 单独命中不下结论，只有和别的特征词一起出现才算。
_BLOCK_WEAK = ("登录", "密码", "sign in", "log in", "login", "password")


_FORM_RE = re.compile(r"<form[^>]*>", re.I)
_INPUT_RE = re.compile(r"<input[^>]*>", re.I)
_ATTR_RE = re.compile(r"""([\w:-]+)\s*=\s*["']([^"']*)["']""")

#: 登录表单里「哪个 input 是账号 / 密码 / CSRF」的猜法，profile 可显式覆盖。
_USER_FIELD_RE = re.compile(r"user|account|login|email|name", re.I)
_PASS_FIELD_RE = re.compile(r"pass|pwd|secret", re.I)
_CSRF_FIELD_RE = re.compile(r"authenticity_token|csrf|token", re.I)

#: 登录态缓存存活时间（秒）。短于常见会话空闲超时，又够一轮连续翻页用 ——
#: 同一个内网系统常常要连着开好几个页面，每次重登既慢又容易触发站点风控。
_LOGIN_TTL = 20 * 60

#: profile 名 -> (Cookie 整串, 过期时间戳)。**只在进程内存里，不落盘**。
_LOGIN_CACHE = {}


def _form_hint(html: str) -> str:
    """从登录页 HTML 里抠出表单 action 和字段名，拼成一句"照着发"的提示。

    为什么值得抠：内网站点未登录时回的是 200 + 登录表单，用户配
    fetch_profiles 时要写 user_field / pass_field / csrf_field，这三个名字就在
    表单里 —— 报出来，配 profile 不用再抓一次 DOM。

    但别说成"照着发"：说过一次，模型就绕开 login_profile 自己用 requests 拼
    一遍 POST，拿到的 cookie 不进 _LOGIN_CACHE，每次都重登，还容易在 CSRF 上卡住。
    这段是给**用户配 profile** 用的字段清单。
    """
    h = html or ""
    m = _FORM_RE.search(h)
    if not m:
        return ""
    action = ""
    for k, v in _ATTR_RE.findall(m.group(0)):
        if k.lower() == "action":
            action = v.strip()
            break
    names = []
    for tag in _INPUT_RE.findall(h)[:40]:
        attrs = {k.lower(): v for k, v in _ATTR_RE.findall(tag)}
        t = (attrs.get("type") or "text").lower()
        n = (attrs.get("name") or "").strip()
        if n and t not in ("submit", "button", "image", "reset") and n not in names:
            names.append(n)
        if len(names) >= 6:
            break
    if not action and not names:
        return ""
    return ("。该站登录表单：action=%s fields=[%s]"
            "（配 fetch_profiles 用，不用自己发这个表单）"
            % (action or "?", ", ".join(names) or "?"))


def _login_fields(html: str, prof: dict) -> dict:
    """从登录页 HTML 里挑出 action / 账号字段 / 密码字段 / CSRF 隐藏字段。

    profile 里显式给了 action / user_field / pass_field / csrf_field 就用它
    的，没给才按名字猜。猜错了不影响排查 —— 登录失败时把猜到的字段名原样
    报回去，照着改 profile 即可，不用再抓一次 DOM。
    """
    action = ""
    m = _FORM_RE.search(html or "")
    if m:
        for k, v in _ATTR_RE.findall(m.group(0)):
            if k.lower() == "action":
                action = v.strip()
                break
    texts, hidden = [], {}
    for tag in _INPUT_RE.findall(html or "")[:60]:
        attrs = {k.lower(): v for k, v in _ATTR_RE.findall(tag)}
        n = (attrs.get("name") or "").strip()
        if not n:
            continue
        t = (attrs.get("type") or "text").lower()
        if t == "hidden":
            hidden[n] = attrs.get("value") or ""
        elif t not in ("submit", "button", "image", "reset"):
            texts.append(n)
    user = str(prof.get("user_field") or "").strip()
    if user not in texts:
        user = next((n for n in texts if _USER_FIELD_RE.search(n)), "")
        if not user and texts:
            user = texts[0]
    pwd = str(prof.get("pass_field") or "").strip()
    if pwd not in texts:
        pwd = next((n for n in texts if _PASS_FIELD_RE.search(n)), "")
        if not pwd and len(texts) > 1:
            pwd = texts[-1]
    csrf = str(prof.get("csrf_field") or "").strip()
    if csrf not in hidden:
        csrf = next((n for n in hidden if _CSRF_FIELD_RE.search(n)), "")
    return {"action": action,
            "user_field": user or "username",
            "pass_field": pwd or "password",
            "csrf_field": csrf,
            "hidden": hidden}


def _looks_blocked(text: str, html: str = "") -> str:
    """正文看着像登录/验证/拦截页时返回一句人话原因，否则返回 ""。

    为什么必须显式报错、不能当正文返回：
    要登录的站点（内网 Redmine 就是）未登录时回的是 **200 + 登录表单**。
    以前这里无条件 ok=True，模型看到的是一堆"用户名 密码 登录"的字，
    会当成正常页面去分析，白烧好几轮才发现根本没有内容。
    宁可在工具层直说"这是登录页"，让模型当场决定换路（给 cookie / 换来源），
    也不要让它自己从正文里认。

    判定分两级，别一刀切：
        * 命中任意一个**强特征**（登录名 / 忘记密码 / 验证码 / cloudflare…）→ 判
        * 没有强特征时，弱特征要**凑够三个**才判 → 因为 "login" + "password"
          这种搭配在正常英文文章里太常见（"how to reset your password"），
          两个词就下结论会误杀短文章
        * 只有一个弱特征（"登录"）→ 不判：正常短文章挂着登录按钮太常见了
    """
    s = (text or "").strip()
    if not s or len(s) >= _BLOCK_MIN_CHARS:
        return ""
    low = s.lower()
    strong = [h for h in _BLOCK_STRONG if h in low]
    hits = strong + [h for h in _BLOCK_WEAK if h in low]
    if not hits or (not strong and len(hits) < 3):
        return ""
    # 文案要给"下一步怎么做"，不是"为什么不行" —— 只写"去传 cookie"，而模型手上
    # 根本没有 cookie，它就会当成死路放弃（实测：撞 Redmine 后直接换来源）。
    # 也不能写 login_profile="名字" 这种占位符：模型不知道本机配了哪几个名字，
    # 只能猜一个再失败一次。具体名字由 agent_actions 按 host 匹配后前置补上。
    return ("页面是登录/验证/拦截页，不是正文（命中 %s，全文仅 %d 字）。"
            "① 内网站点：本机 fetch_profiles 里配过它的，传 login_profile=<profile 名> "
            "让工具自己登录（凭据在 agent_config.json 里，**不要在这里传账号密码**）；"
            "② 手上已有 cookie 才传 cookie 参数；"
            "③ 只有连登录页都不是（SSO / 验证码 / Cloudflare）才换来源"
            "%s" % (" / ".join(hits[:4]), len(s), _form_hint(html)))


def login_with_profile(prof: dict, timeout: int = TIMEOUT) -> tuple:
    """按 profile 做一次表单登录，返回 ``(Cookie 串, 错误原因)``。

    流程：GET 登录页 → 抠 action / 字段 / CSRF → POST → 用「是否还是登录页」
    判成功 → 收 session 的 cookie。profile 字段：login_url / username /
    password（必填），action / user_field / pass_field / csrf_field / extra
    （可选，覆盖自动探测）。

    凭据只在本函数的局部变量里活：不打印、不进返回值、不落盘。失败原因也
    只说「仍是登录页」+ 猜到的字段名，不会把账号密码带出去。
    """
    login_url = str(prof.get("login_url") or "").strip()
    user = str(prof.get("username") or "")
    pwd = str(prof.get("password") or "")
    if not login_url or not user or not pwd:
        return "", "profile 缺 login_url / username / password"
    if not re.match(r"^https?://", login_url, re.I):
        return "", "login_url 只支持 http/https 地址"

    sess = requests.Session()
    hdrs = {"User-Agent": UA}
    try:
        r = sess.get(login_url, headers=hdrs, timeout=timeout)
    except requests.RequestException as e:
        return "", "打开登录页失败：%s: %s" % (type(e).__name__, e)
    page = r.text or ""
    fields = _login_fields(page, prof)
    action = str(prof.get("action") or fields["action"] or "").strip()
    target = urllib.parse.urljoin(login_url, action or login_url)
    data = dict(fields["hidden"])
    data[fields["user_field"]] = user
    data[fields["pass_field"]] = pwd
    for k, v in (prof.get("extra") or {}).items():
        data[str(k)] = str(v)
    try:
        r2 = sess.post(target, data=data, headers=hdrs, timeout=timeout,
                       allow_redirects=True)
    except requests.RequestException as e:
        return "", "提交登录表单失败：%s: %s" % (type(e).__name__, e)

    raw = r2.text or ""
    why = _looks_blocked(html_to_text(raw), raw)
    if why:
        return "", ("登录没成功（仍是登录页）。猜到的字段：action=%s user=%s "
                    "pass=%s csrf=%s —— 对不上就在 profile 里显式指定"
                    % (action or "?", fields["user_field"],
                       fields["pass_field"], fields["csrf_field"] or "-"))
    ck = "; ".join("%s=%s" % (c.name, c.value) for c in sess.cookies)
    if not ck:
        return "", "提交后没拿到任何 cookie（站点可能不靠 cookie 维持会话）"
    return ck, ""


def grep_text(text: str, grep: str, context: int = 2,
              limit: int = 200) -> tuple:
    """只留下命中关键词的行（带前后 ``context`` 行），返回 ``(文本, 命中行数)``。

    多个关键词用 ``|`` / 逗号 / 空格分隔都行。一行都没命中时**原样返回原文**
    并把命中数报 0：返回空字符串会让调用方以为"页面没内容"，其实是词写错了；
    而"命中但行数没减少"（上下文把整页都覆盖了）也必须能和"没命中"区分开，
    所以要回命中数，不能只看长度差。
    """
    words = [w for w in re.split(r"[|,，\s]+", grep or "") if w.strip()]
    if not words or not text:
        return text, 0
    pat = re.compile("|".join(re.escape(w) for w in words), re.I)
    lines = text.splitlines()
    keep = [False] * len(lines)
    hit = 0
    for i, ln in enumerate(lines):
        if pat.search(ln):
            hit += 1
            for j in range(max(0, i - context), min(len(lines), i + context + 1)):
                keep[j] = True
    if not hit:
        return text, 0
    out = [ln for i, ln in enumerate(lines) if keep[i]]
    if len(out) > limit:
        out = out[:limit] + ["……（命中行太多，只留前 %d 行）" % limit]
    return "\n".join(out), hit


# ---------------------------------------------------------------------------
# 无头浏览器渲染（render=True 时用）
#
# 为什么不引 puppeteer / playwright：
#   工程零第三方依赖；playwright 要整条 Chromium，几十 MB，启动、内存、
#   常驻进程全都要管。而「把 JS 跑完、把 DOM 吐出来」Chrome 自己有
#   `--headless=new --dump-dom`，subprocess 一行搞定，不用 CDP、不用端口。
#
# 代价（写在这里省得以后当成 bug 查）：
#   `--dump-dom` 没有「设请求头」的参数，cookie 带不进去。所以 render 只解决
#   「公开的 SPA 页面抓回来是空壳」，**登录态页面仍然传 cookie 走普通模式**。
# ---------------------------------------------------------------------------

#: 换机器 / 换浏览器不用改代码，设这个环境变量指到 exe 即可
CHROME_ENV = "AGENT_CHROME"
_CHROME_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)
#: 渲染出的 DOM 只留这么多字节，剩下的没意义（本来就是给模型读的文本）
MAX_RENDER_BYTES = 3_000_000
#: Chrome 同 profile 不能并发，两个请求同时渲染会互相踢掉
_render_lock = threading.Lock()
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def find_chrome() -> str:
    """返回可用的 Chrome / Edge 可执行文件路径；找不到返回空串。"""
    p = (os.environ.get(CHROME_ENV) or "").strip()
    if p and os.path.isfile(p):
        return p
    for p in _CHROME_PATHS:
        if os.path.isfile(p):
            return p
    return ""


def _kill_tree(pid: int) -> None:
    """整棵进程树杀掉。Chrome 自己会拉起一堆 renderer，只 kill 父进程会留垃圾。"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10, creationflags=_NO_WINDOW)
        else:
            os.kill(pid, 9)
    except Exception:
        pass


def _render_html(url: str, timeout: int = TIMEOUT) -> tuple:
    """用无头 Chrome 打开 url、等 JS 跑完，返回 ``(ok, html, err)``。

    串行执行（:_render_lock）：Chrome 同一个 user-data-dir 不能并发打开，
    否则后来的那个直接把前一个踢掉，两边都拿不到完整 DOM。
    """
    exe = find_chrome()
    if not exe:
        return False, "", ("没找到 Chrome/Edge —— render 不可用。"
                           "可用环境变量 %s 指定 exe 路径，或去掉 render 走普通抓取"
                           % CHROME_ENV)
    budget = min(max(int(timeout), 5) * 700, 8000)
    profile = os.path.join(tempfile.gettempdir(), "agent_chrome_profile")
    args = [exe, "--headless=new", "--disable-gpu", "--no-first-run",
            "--no-default-browser-check", "--disable-extensions",
            "--disable-background-networking", "--disable-sync",
            "--disable-features=Translate,MediaRouter", "--mute-audio",
            "--hide-scrollbars", "--user-data-dir=" + profile,
            "--virtual-time-budget=%d" % budget, "--dump-dom", url]
    with _render_lock:
        try:
            proc = subprocess.Popen(args, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE,
                                    creationflags=_NO_WINDOW)
        except Exception as e:
            return False, "", "启动无头浏览器失败：%s: %s" % (type(e).__name__, e)
        try:
            out, err = proc.communicate(timeout=timeout + 10)
        except subprocess.TimeoutExpired:
            _kill_tree(proc.pid)
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            return False, "", ("无头浏览器渲染超时（%d s）—— 页面可能一直挂着长连接，"
                               "换个来源或者别用 render" % (timeout + 10))
    html = (out or b"")[:MAX_RENDER_BYTES].decode("utf-8", "replace")
    if not html.strip():
        tail = (err or b"").decode("utf-8", "replace").strip()[-300:]
        return False, "", ("无头浏览器没有输出 DOM%s"
                           % (("：" + tail) if tail else "（页面可能是纯下载/非 HTML）"))
    return True, html, ""


def fetch(url: str, max_text: int = MAX_TEXT, cookie=None, headers=None,
          timeout: int = TIMEOUT, grep: str = "", render: bool = False,
          login: dict = None) -> dict:
    """取一个 http(s) 地址，返回 {"ok", "url", "status", "title", "text", ...}。

    参数：
        url       只允许 http/https —— 挡掉 file:// / ftp:// 之类，避免它被
                  当成读本地文件的旁路（虽然实际读不了，但没必要留这个口子）。
        max_text  交给模型的字符数上限（500 ~ MAX_TEXT_CAP）。长页面硬截前 N 字
                  经常切不到正文，那种情况改用 grep。
        cookie    登录态，整串 ``"a=1; b=2"`` 或 ``{"a": "1"}`` 都行。**显式传**：
                  工具自己不读浏览器凭据、不持久化，传一次用一次。
        headers   额外请求头，只透传不加工（UA 可被覆盖）。
        timeout   单次请求超时秒数（5 ~ 60）。
        grep      只保留命中关键词的行（±2 行），多个词用 | 或空格分隔。
        render    True 时用无头 Chrome 把 JS 跑完再取 DOM —— 只对「公开站点
                  抓回来是空壳」有用。带来两个副作用：① 拿不到 HTTP 状态码
                  （返回里 status 是 None）；② 带不了 cookie，登录态页面
                  仍然要传 cookie 走 render=False。
        login    登录 profile（由调用方从 agent_config.json 的 fetch_profiles
                  里取出来传进来）：有值时先表单登录拿 cookie 再抓。字段
                  login_url / username / password，可选 action / user_field /
                  pass_field / csrf_field / extra 覆盖自动探测。**凭据不进
                  返回值、不打印、不落盘**；显式传的 cookie 优先级更高。
    """
    url = (url or "").strip()
    if not url:
        return {"ok": False, "error": "url 不能为空"}
    if not re.match(r"^https?://", url, re.I):
        return {"ok": False, "error": "只支持 http/https 地址"}

    try:
        max_text = max(500, min(int(max_text or MAX_TEXT), MAX_TEXT_CAP))
    except (TypeError, ValueError):
        max_text = MAX_TEXT
    try:
        timeout = max(5, min(int(timeout or TIMEOUT), 60))
    except (TypeError, ValueError):
        timeout = TIMEOUT

    hdrs = _norm_headers(headers)
    ck = cookie_header(cookie)
    login_note = ""
    if login and not ck:
        # 显式 cookie 优先：手上现成的登录态比自动登录更可信，也更好排查。
        if render:
            return {"ok": False, "url": url,
                    "error": "render 模式带不了 cookie，登录态页面请去掉 render "
                             "再传 login_profile"}
        name = str(login.get("name") or "")
        hit = _LOGIN_CACHE.get(name) if name else None
        if hit and hit[1] > time.time():
            ck = hit[0]
            login_note = "复用 profile「%s」的登录态" % name
        else:
            ck, lerr = login_with_profile(login, timeout=timeout)
            if lerr:
                return {"ok": False, "url": url,
                        "error": "登录失败%s：%s"
                                 % (("（profile=%s）" % name) if name else "", lerr)}
            if name:
                _LOGIN_CACHE[name] = (ck, time.time() + _LOGIN_TTL)
            login_note = ("已按 profile「%s」登录" % name) if name else "已登录"
    if ck:
        # 走 Cookie 头而不是 requests 的 cookies=：和 headers 同一条路径，
        # 调用方给什么就是什么，不额外做域匹配 / 去重 / 存储。
        hdrs["Cookie"] = ck

    ok, body, status, err, ctype = None, "", None, "", ""
    render_note = ""
    if render:
        ok, body, err = _render_html(url, timeout=timeout)
        if not ok:
            return {"ok": False, "url": url, "error": err}
        # Chrome 只吐 DOM，没有 HTTP 码；给 None 而不是 0，上游才不会印出 "HTTP 0"
        status, ctype = None, "text/html"
        render_note = ("已用无头 Chrome 渲染（渲染模式带不了 cookie，"
                       "登录态页面请去掉 render 改传 cookie）"
                       if ck else "已用无头 Chrome 渲染后取正文")
    else:
        ok, body, status, err, ctype = _get(url, headers=hdrs, timeout=timeout)
        if not ok:
            return {"ok": False, "error": err}

    # 纯文本 / JSON / XML 直接返回，别去剥标签（JSON 里的 <> 会被误伤）
    if ("json" in ctype or "xml" in ctype or "text/plain" in ctype):
        text = body
    else:
        text = html_to_text(body)

    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
    if m:
        title = _SPACE_RE.sub(" ", _TAG_RE.sub("", m.group(1))).strip()[:200]

    if status and status >= 400:
        return {"ok": False, "url": url, "status": status, "title": title,
                "error": "HTTP %d：%s"
                         % (status, _SPACE_RE.sub(" ", text)[:300])}

    # 登录页必须在截断/过滤之前判：截断会把特征词切掉，过滤更是直接筛没
    blocked = _looks_blocked(text, body)
    if blocked:
        # 不单给 text：调用方拿到 ok=False 就直接抛错，这个字段永远不会被读。
        # 片段拼在 error 尾巴上，人还能一眼看出拦在哪里。
        return {"ok": False, "url": url, "status": status, "title": title,
                "error": "%s 开头是：%s"
                         % (blocked, _SPACE_RE.sub(" ", text)[:120])}

    total = len(text)
    hits = 0
    if grep:
        text, hits = grep_text(text, grep)
    truncated = len(text) > max_text
    if truncated:
        text = text[:max_text]

    # content 是 agent_llm._clip_tool_content 唯一读取的字段（回灌给模型的就是它）。
    # 只给 text 会导致回灌空字符串 —— 模型会以为"抓到了但内容为空"，
    # 于是一边说抓不到一边放弃。两个字段都放，谁读都不会落空。
    out = {"ok": True, "url": url, "status": status, "title": title,
           "chars": len(text), "total_chars": total,
           "text": text, "content": text}
    if grep and hits:
        out["note"] = ("已按「%s」过滤：命中 %d 行，原文 %d 字 → %d 字"
                       % (grep, hits, total, len(text)))
    elif grep:
        # 一处都没命中时 grep_text 会原样返回，这里必须说清是"没命中"，
        # 否则调用方会以为过滤生效了、只是页面本来就这么长。
        out["note"] = "「%s」在这个页面里一处都没命中，以下是原文" % grep
    elif truncated:
        out["note"] = ("内容过长，只保留前 %d 字（原文 %d 字）—— "
                       "要别处请传 grep 定位，或传 save=true 落盘后再分段读"
                       % (max_text, total))
    if login_note:
        out["note"] = (out["note"] + "；" + login_note) if out.get("note") else login_note
    if render_note:
        out["note"] = (out["note"] + "；" + render_note) if out.get("note") else render_note
    return out


# ---------------------------------------------------------------------------
# 搜索引擎
#
# 为什么不用官方 API：Google CSE 要 key+cx，Bing Web Search 要 Azure 订阅，
# 都得配额度。这里直接抓搜索结果页 —— 抓不全也不花钱，够模型找到入口，
# 剩下的用 fetch_url 打开具体页面读正文。
#
# 已知限制（省得以后重新踩）：
#   · 只解析标题链接（h2/h3 里的 <a>）和紧跟的一小段文本当摘要，HTML 改版
#     就可能失效 —— 失效时把原始文本前 2000 字回给模型，让它自己判断。
#   · 百度的结果是 /link?url=... 跳转，真实地址在结果容器（h3 **之前**）的
#     mu 属性里；抠不到就原样返回跳转链接（fetch_url 打开它会跟到真实页）。
#   · Google 在境内基本连不上；baidu / bing 才是实际可用的默认。
# ---------------------------------------------------------------------------
# 实测（2026-10）：桌面版 `www.baidu.com/s?wd=` 直接回「百度安全验证」，
# `cn.bing.com/search` 对无 JS 客户端只给一个 15KB 的空壳 —— 都不可用。
# 能拿到完整结果页的是**百度移动版**、搜狗、360。
SEARCH_ENGINES = {
    "baidu": "https://m.baidu.com/s?word={q}",
    "sogou": "https://www.sogou.com/web?query={q}",
    "so360": "https://www.so.com/s?q={q}",
    "bing": "https://cn.bing.com/search?q={q}",      # 多半空壳，留着备用
    "google": "https://www.google.com/search?q={q}&num=10",   # 境内基本连不上
}
#: 实测能用的只有搜狗；百度移动版时不时弹「百度安全验证」，360 的链接是
#: 加密跳转（解析得出但得再跟一次）。所以默认搜狗，其余留着备选。
DEFAULT_SEARCH_ENGINE = "sogou"

_HEAD_A_RE = re.compile(
    r"<h[23][^>]*>\s*<a[^>]+href=\"([^\"]+)\"[^>]*>(.*?)</a>", re.S | re.I)
_ALL_A_RE = re.compile(
    r"<a\b[^>]*href=\"(https?://[^\"']+)\"[^>]*>(.*?)</a>", re.S | re.I)
_MU_RE = re.compile(r'mu="(https?://[^"]+)"')

#: 纯属搜索引擎自家页面的域名（静态资源、跳转中转之外的）
_SELF_DOMAINS = ("bing.com", "google.com", "gstatic.com", "w3.org")


def _engine_self(url: str) -> bool:
    """搜索引擎自己的页面（首页 / 翻页 / AI 搜索页 / 静态资源）不算结果。

    注意**不能**把 baidu/sogou/so.com 整个拉黑：360 和百度的结果本身就是
    `/link?...` 跳转链接（fetch_url 打开会 302 到真实页），拉黑就一条不剩。
    """
    low = (url or "").lower()
    if any(d in low for d in _SELF_DOMAINS):
        return True
    for host in ("sogou.com", "baidu.com", "so.com", "360.cn"):
        if host in low and "/link?" not in low and "/link/" not in low:
            return True
    return False


def _parse_serp(body: str, limit: int) -> list:
    """先找 h2/h3 里的标题链接（最像结果），不够再退回所有 ``<a>``。

    只保证「标题 + 链接」准确；摘要不可靠，宁可不给 —— 模型可以自己
    fetch_url 打开看。
    """
    items, seen = [], set()

    def take(href, inner) -> bool:
        href = (href or "").replace("&amp;", "&").strip()
        title = _SPACE_RE.sub(" ", html_to_text(inner)).strip()
        title = title.split("\n")[0].strip()      # 兜底匹配会把站点名带进来
        title = re.sub(r"^\d+\s*[.、]\s*", "", title)   # 搜狗会在标题前带序号
        if len(title) < 6 or not href.startswith("http"):
            return False
        # 百度跳转链接：真实地址挂在**这条结果前面**那个容器的 mu 属性上
        if "baidu.com/link" in href:
            head = body[max(0, m_start[0] - 3000): m_start[0]]
            last = None
            for last in _MU_RE.finditer(head):
                pass
            if last:
                href = last.group(1)
        if _engine_self(href) or href in seen:
            return False
        seen.add(href)
        items.append({"title": title[:200], "url": href})
        return len(items) >= limit

    m_start = [0]
    for m in _HEAD_A_RE.finditer(body):
        m_start[0] = m.start()
        if take(m.group(1), m.group(2)):
            return items
    if len(items) < limit:
        for m in _ALL_A_RE.finditer(body):
            if take(m.group(1), m.group(2)):
                break
    return items


#: 同一引擎的最小请求间隔（秒）。抓结果页最容易被判成爬虫的就是"连着打"，
#: 隔开一点，行为就跟人手点搜索差不多。
_SEARCH_MIN_GAP = 2.0
#: 同一 (引擎, 关键词) 的缓存时间。模型经常把同一个词问两遍，没必要真去请求。
_SEARCH_CACHE_TTL = 300
_SEARCH_CACHE_MAX = 60
_SEARCH_CACHE: dict = {}
_SEARCH_LAST: dict = {}
_SEARCH_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# DeepSeek 官方 Search / Fetch API（2026-10-17 上线）
#
#   POST {base}/v1/tools/search   {"query", "count", "need_content"}
#   POST {base}/v1/tools/fetch    {"url"}
#
# 比抓搜索结果页强在：结构化（标题/摘要/发布日期/权威度）、支持搜索语法
# （site: / after: / lang: …）、不会被反爬拦。代价是按次计费（每 1000 次
# 成功请求 5 元），所以**只有配了 key 才用**，没配就退回上面的搜狗抓取。
# ---------------------------------------------------------------------------
DEEPSEEK_BASE = "https://api.deepseek.com"


def _api_cfg(cfg) -> tuple:
    cfg = cfg or {}
    key = str(cfg.get("search_api_key") or "").strip()
    base = str(cfg.get("search_api_base") or DEEPSEEK_BASE).strip().rstrip("/")
    return key, base


def search_api(query: str, count: int = 8, cfg: dict = None) -> dict:
    """走 DeepSeek 官方搜索接口，返回结构和 `search()` 一致。"""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "query 不能为空"}
    key, base = _api_cfg(cfg)
    if not key:
        return {"ok": False, "error": "没有配置 search_api_key"}
    try:
        r = _post(
            base + "/v1/tools/search",
            headers={"Authorization": "Bearer " + key,
                     "Content-Type": "application/json"},
            json={"query": q,
                  "count": max(1, min(int(count or 8), 50)),
                  "need_content": False},
            timeout=TIMEOUT)
    except requests.Timeout:
        return {"ok": False, "error": "搜索超时（%d 秒）" % TIMEOUT}
    except requests.RequestException as e:
        return {"ok": False, "error": "请求失败：%s" % e}
    if r.status_code != 200:
        return {"ok": False,
                "error": "HTTP %s：%s" % (r.status_code, (r.text or "")[:300])}
    try:
        data = r.json() or {}
    except ValueError:
        return {"ok": False, "error": "返回不是 JSON"}
    items = []
    for it in (data.get("results") or []):
        items.append({
            "title": it.get("title") or "",
            "url": it.get("url") or "",
            # snippet 是 100~200 字的短摘要，适合列表；summary 太长
            "snippet": it.get("snippet") or (it.get("summary") or "")[:220],
            "date": it.get("date") or "",
            "site": it.get("site_name") or "",
        })
    if not items:
        return {"ok": False, "engine": "deepseek", "error": "搜索没有结果"}
    return {"ok": True, "engine": "deepseek", "query": q, "results": items}


def fetch_api(url: str, cfg: dict = None, max_text: int = None) -> dict:
    """走 DeepSeek 官方抓取接口（返回 Markdown），结构兼容 `fetch()`。

    ``max_text`` 与 `fetch()` 同口径（500 ~ ``MAX_TEXT_CAP``，缺省 ``MAX_TEXT``）：
    官方接口一次能回两万字，长页面照样要截，截多少交给调用方定。不传的
    话调用方默认值会和本地抓取差一截 —— 同一个工具两条路返回的长度不同，
    模型很难自己发现。
    """
    u = (url or "").strip()
    if not u:
        return {"ok": False, "error": "url 不能为空"}
    if not re.match(r"^https?://", u, re.I):
        return {"ok": False, "error": "只支持 http/https 地址"}
    key, base = _api_cfg(cfg)
    if not key:
        return {"ok": False, "error": "没有配置 search_api_key"}
    try:
        r = _post(
            base + "/v1/tools/fetch",
            headers={"Authorization": "Bearer " + key,
                     "Content-Type": "application/json"},
            json={"url": u}, timeout=TIMEOUT)
    except requests.Timeout:
        return {"ok": False, "error": "抓取超时（%d 秒）" % TIMEOUT}
    except requests.RequestException as e:
        return {"ok": False, "error": "请求失败：%s" % e}
    if r.status_code != 200:
        return {"ok": False,
                "error": "HTTP %s：%s" % (r.status_code, (r.text or "")[:300])}
    try:
        data = r.json() or {}
    except ValueError:
        return {"ok": False, "error": "返回不是 JSON"}
    text = str(data.get("content") or "")
    if not text:
        return {"ok": False, "error": "抓到了但没有正文（站点可能不给抓）"}
    title = str(data.get("title") or "")
    try:
        limit = max(500, min(int(max_text or MAX_TEXT), MAX_TEXT_CAP))
    except (TypeError, ValueError):
        limit = MAX_TEXT
    total = len(text)
    truncated = total > limit
    if truncated:
        text = text[:limit]
    # total_chars 必须给：调用方拿它判断"是不是被截了"，缺了这字段那边取到
    # None，只能把截断当成完整长度报给模型。
    out = {"ok": True, "url": u, "status": 200, "title": title,
           "chars": len(text), "total_chars": total,
           "text": text, "content": text}
    if truncated:
        out["note"] = "内容过长，只保留前 %d 字（原文 %d 字）" % (limit, total)
    return out


def search(query: str, engine: str = DEFAULT_SEARCH_ENGINE, limit: int = 8) -> dict:
    """搜一个关键词，返回 ``{ok, engine, query, results:[{title,url}]}``。

    带**节流 + 缓存**：抓搜索引擎结果页本身是"能被识别成爬虫"的行为，
    连着打同一家最容易吃验证码。这里的策略是：同一家至少隔 2 秒，
    同一个词 5 分钟内直接回缓存，绝不重试。
    """
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "query 不能为空"}
    eng = (engine or "").strip().lower() or DEFAULT_SEARCH_ENGINE
    tpl = SEARCH_ENGINES.get(eng)
    if not tpl:
        return {"ok": False,
                "error": "不认识的搜索引擎：%s（可选 %s）"
                         % (eng, "、".join(SEARCH_ENGINES))}

    limit = max(1, min(int(limit or 8), 20))
    ck = (eng, q.lower(), limit)

    wait = 0.0
    with _SEARCH_LOCK:
        hit = _SEARCH_CACHE.get(ck)
        if hit and time.time() - hit[0] < _SEARCH_CACHE_TTL:
            out = dict(hit[1])
            out["cached"] = True
            return out
        if hit:
            _SEARCH_CACHE.pop(ck, None)
        now = time.time()
        wait = max(0.0, _SEARCH_MIN_GAP - (now - _SEARCH_LAST.get(eng, 0.0)))
        # 先占住时间片：并发进来时各排各的，不会同时打一家
        _SEARCH_LAST[eng] = now + wait
    if wait > 0:
        time.sleep(wait)

    url = tpl.format(q=urllib.parse.quote(q))
    ok, body, status, err, _ = _get(url)
    if not ok:
        return {"ok": False, "engine": eng, "error": err}
    if status >= 400:
        return {"ok": False, "engine": eng,
                "error": "搜索引擎返回 HTTP %s（可能是反爬或需要验证，换 engine 试试）"
                         % status}
    items = _parse_serp(body, limit)
    if not items:
        return {"ok": False, "engine": eng, "url": url,
                "error": "没解析出结果（页面结构变了或被反爬）。"
                         "原始页面前 2000 字：\n" + html_to_text(body)[:2000]}

    out = {"ok": True, "engine": eng, "query": q, "url": url, "results": items}
    with _SEARCH_LOCK:
        if len(_SEARCH_CACHE) >= _SEARCH_CACHE_MAX:
            oldest = min(_SEARCH_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _SEARCH_CACHE.pop(oldest, None)
        _SEARCH_CACHE[ck] = (time.time(), out)
    return out
