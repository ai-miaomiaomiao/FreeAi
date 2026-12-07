"""智能体（模式）注册表。

一个模式就是 `modes/` 下的**一个 json 文件**，文件名就是它的 id：

    modes/
      easy.json      自由：不排流程，全量工具一次给齐，AI 自己决定怎么干
      chat.json      聊天：只回答，不出交付卡片
      standard.json  标准：第一步先判断这一轮该做什么（问用户 / 改代码 / 改文档 /
                     只给结论），且第一阶段必须弹 ask_user 让用户挑一条路
      task.json      任务：标准模式去掉「改文档」，三步
                     scan → apply → deliver
      test.json      测试：按 md 用例不停跑，全程无人值守，驱动器跨消息续跑
      yolo.json      永久：查证 → 查改编验（改代码 + 编译推送 + 实机验证，一轮轮转到
                     问题消失）→ 交付；全工具 + 全权限（不弹确认卡）+ 不作停
                     （内核三道刹车全免），只有用户自己点停止才停

为什么是 json 而不是像插件那样的 `__init__.py`：模式**没有可执行逻辑**，
它只是一组声明 —— 提示词、流程档位、工具白名单。能声明的东西就别给代码，
用户加一个模式只要复制一个 json 改几行，不用懂 Python，也不会因为某个模式
写崩了把服务带下去。

字段（全部可选，缺省即"和以前一样"）：

    name        str     显示名，默认取文件名
    icon        str     选择器上的小图标（一个字符，可省略）
    desc        str     一句话说明，鼠标悬停显示
    order       int     选择器里的顺序，小的在前，默认 100
    flow        str     "task" / "chat" —— 直接就是 stream_agent 的 mode 参数：
                        chat = 不出交付卡片、不做交付核对（见 agent_llm 的说明）
    prompt      str     追加到 system 末尾的提示词
    tools       list    工具名白名单；null / 省略 = 全部可用
    drop_tools  list    工具名黑名单。裁剪的**最后一步**统一剔除，模式的工具表写
                        什么都删得掉（`test` 模式靠它实现「全程无人值守」：
                        `["ask_user"]`）。
                        别把 `finish_stage` 放进去：少了它流程卡在第一步。
    free_no_ask bool    这个模式下调 free **不弹确认卡片**（未登记的脚本也直接跑）。
                        默认 false = 未登记的仍要人点一下（已登记的本来就免卡）。
                        这是**模式级显式授权**，比
                        "这一次点过允许"更强：它不依赖确认的时序，也不受阶段切换
                        影响。只该给"用户已经全权交给 AI"的模式（如 `自由` / `永久`）。
    no_confirm  bool    这个模式下 `run_command` 的 ASK 档（rm / reset --hard /
                        revert 这类）**不弹五档确认卡**，直接执行。默认 false。
                        和 free_no_ask 是同一类模式级授权，只是管的是另一道闸门：
                        那个管 free 脚本，这个管危险命令。只该给"全权限"模式。
    no_brake    bool    这个模式不作停：内核三道刹车（同一调用连续失败 / 空转额外
                        轮次 / 交付核对退回）在本模式下不生效，模型可以一直重试到
                        自己停下来。默认 false。**它只放开计数，不放开用户点停止**
                        —— cancel 照样每步都查。别给有人看着的模式开这个。
    model       str     可选：这个模式固定用哪个模型，空 = 跟全局配置
    stages      list    流程编排（可选）。写了就是多步流程，没写就是老的单阶段行为。
                       **注意别和上面的 flow 混了**：flow 是"出不出卡片"的档位，
                       stages 是"分几步做、每步用什么工具和提示词"。每一项：
                         id      str   阶段标识，缺省 s1/s2…；next 里引用它
                         name    str   显示名（进度条上给人看）
                         tools   list  这一步的工具白名单；null / 省略 = 用智能体级
                         prompt  str   这一步的职责说明（追加到 system 末尾），就是实际下发的文案本身。
                         next    list  允许跳转到的阶段 id；省略 = 顺序走下一项，
                                       [] = 终点（这一步做完就交付）
                       最后一步（next 为空）才出交付卡片，中间几步的卡片会被丢掉。

两条与插件一致的规矩：

  ① **加载失败只跳过并记日志**，绝不影响服务起来。
  ② 改完文件**立刻生效**（按 (名称, mtime, 大小) 指纹热加载），不用重启。
"""

import json
import os
import threading

#: 模式目录（跟本文件同级）
MODES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "modes")

#: 没有任何模式可用时的退路，也是前端「没选过模式」时的默认值。
#: 标准模式第一步先判断这一轮该做什么（问用户 / 改代码 / 改文档 / 只给结论），
#: 并且第一阶段**必须**弹一次 ask_user 让用户挑一条路。原先的 "design" 模式
#: 只多一句「必须问用户」，已合并进 standard 并删除；旧会话带 agent="design"
#: 时不报错，落到这里。
DEFAULT_ID = "standard"

#: 只认这两种流程档位，其它一律按 task 处理（拼错不该让整轮不出卡片）
FLOWS = ("task", "chat")

#: 一个智能体最多声明多少个阶段。不是技术上做不到，是每多一步就多一次
#: 完整上游调用（历史 + 记忆 + 工具表全发一遍）—— 超过这个数的流程基本都该
#: 拆成两个智能体，而不是让用户在一条消息里等十分钟。
MAX_STAGES = 12

#: 阶段跳转**不限次数**：一条消息里可以一直跳到模型自己停下来。
#:
#: 以前这里有 MAX_HOPS = 24 当刹车，实测代价是自循环模式（永久模式的 loop）一轮修
#: 不完就被硬切断，用户看到的是「还没改完就交付了」。刹车换成这三道，都是对
#: 「真的做错了」才生效的，不按次数误杀：
#:   · 用户点停止 / 断开连接（cancel 每步开始前都查）；
#:   · 交付前核对（说法与记录对不上 → 退回重来，重试有上限）。
#: 留这段说明是防止以后有人以为是漏写又加回去：加了就等于把长任务切碎。

#: 阶段提示里最多回看前面几条结论。
#: 自循环时这条链会一直长，全塞进去等于每轮都为已经不成立的老结论付费。
#:
#: 为什么是 20 而不是更小：永久模式的 loop 自循环几轮后进「交付」时，最早那几轮
#: 改了哪些文件只存在于各自那一条 conclusion 里 —— 系统提示的「本轮实际改动」按行
#: 号游标只给增量，交付那次注入拿不到前面几轮的清单。8 条时循环 6 轮以上就会丢。
#: 跳转已经不设上限，所以 20 只是上下文保护，不再需要跟任何跳数上限对齐。
MAX_NOTES = 20

_lock = threading.Lock()
_cache = {"fp": None, "modes": {}, "ids": []}


def _num(value, default=100.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _bool_strict(value):
    """只认真 True 和字面 "true"（大小写不敏感）。

    权限 / 刹车类的开关一律走这里：宁可少豁免，也不能因为字段写歪
    （"1"、1、null）就静默放行。
    """
    return value is True or str(value or "").strip().lower() == "true"


def _parse_stages(raw, mid):
    """把 `stages` 规整成阶段表。没写 / 写坏成一坨 → None（= 老的单阶段行为）。

    归一化的三条规则，都是"别让用户的一次笔误把流程堵死"：
      · next 省略 = 顺序走下一项，最后一项自动是终点。写 `next: []` 才叫显式终点。
      · next 里提到不存在的 id：丢掉并告警。留着它的话，模型选了就等于跳进虚空，
        而报错信息又指不回是哪个 json 写错了。
      · tools 写成 [] 按"没有这一步的限制"处理（同智能体级白名单的处理，
        空数组的本意几乎从来不是"禁掉所有工具"）。
    """
    if not isinstance(raw, list) or not raw:
        return None
    out = []
    for i, item in enumerate(raw[:MAX_STAGES]):
        if not isinstance(item, dict):
            print("[warn] 模式 %s 的第 %d 个阶段不是对象，已跳过" % (mid, i + 1))
            continue
        sid = str(item.get("id") or "").strip() or "s%d" % (i + 1)
        if any(s["id"] == sid for s in out):
            print("[warn] 模式 %s 的阶段 id 重复：%s，已跳过后一个" % (mid, sid))
            continue
        tools = item.get("tools")
        if tools is not None:
            tools = [str(t).strip() for t in tools if str(t).strip()]
            # 空数组**保留为空**，意思是"这一步不用任何工具，只留交棒"。
            # 以前这里把 [] 归一成 None（= 不限制），于是交付阶段写 [] 反而
            # 拿到全量工具 —— 想在配置里表达"没工具可用"，只能靠把工具名
            # 一个个列全，列漏一个就多一份越权。阶段级的空表是安全的：
            # filter_schemas 总会补上 finish_stage，不会真的一无所有。
            # （智能体顶层 tools 的空数组仍然按"不限制"处理，见 _load_one。）
        nxt = item.get("next")
        if isinstance(nxt, str):
            nxt = [nxt]
        elif nxt is not None:
            nxt = [str(x).strip() for x in (nxt or []) if str(x).strip()]
        out.append({"id": sid,
                    "name": str(item.get("name") or sid).strip() or sid,
                    "tools": tools,
                    "prompt": str(item.get("prompt") or "").strip(),
                    # scope：覆盖 stage_block 自动生成的「写文件只在「X」」那句。
                    # None = 不覆盖（沿用自动推断）；"" = 干脆不说；有值 = 原样用它。
                    # 为什么需要：自动推断取的是**第一个**有写工具的阶段（见
                    # stage_block 的 writers[0]），流程里有两个以上能写的阶段时
                    # 后面那几个就会被指到第一个上（测试模式的「执行验收」要回写
                    # plan.json，「写小结」要写 cases/*.md，指到「查用例」全是错的）。
                    "scope": (str(item.get("scope")).strip()
                              if isinstance(item.get("scope"), str) else None),
                    "next": nxt})
    if not out:
        return None
    ids = [s["id"] for s in out]
    for i, s in enumerate(out):
        if s["next"] is None:
            s["next"] = [ids[i + 1]] if i + 1 < len(ids) else []
            continue
        bad = [x for x in s["next"] if x not in ids]
        if bad:
            print("[warn] 模式 %s 的阶段 %s 指向了不存在的 next：%s，已忽略"
                  % (mid, s["id"], "、".join(bad)))
        s["next"] = [x for x in s["next"] if x in ids]
    return out


def _load_one(path, mid):
    """读一个 json。字段脏了就按缺省值纠正，不抛异常。"""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("顶层不是对象")

    flow = str(data.get("flow") or "task").strip().lower()
    if flow not in FLOWS:
        print("[warn] 模式 %s 的 flow=%r 不认识，按 task 处理" % (mid, flow))
        flow = "task"

    tools = data.get("tools")
    if tools is not None:
        tools = [str(t).strip() for t in tools if str(t).strip()]
        # 空数组按"没有限制"处理：写错成 [] 就等于把工具全禁掉，
        # 模型会退化成只会写字、连 list_dir 都调不了，排查起来很难指向这里。
        if not tools:
            tools = None

    # drop_tools：黑名单。空 / 没写都当"没东西要删" —— 跟 tools 的语义不同，
    # 白名单空数组必须归一成 None（否则等于把工具全禁掉），黑名单空数组就是空集。
    drop = data.get("drop_tools")
    if isinstance(drop, list):
        drop = [str(t).strip() for t in drop if str(t).strip()]
    else:
        drop = []

    # free_no_ask / no_confirm / no_brake：只认真 True 和字面 "true"。写成别的
    # （"1"、1、null）一律当没开 —— 这几道开关关掉的都是人工闸门或刹车，
    # 宁可少豁免，也不能因为字段写歪就静默放行。
    no_ask = _bool_strict(data.get("free_no_ask"))
    no_confirm = _bool_strict(data.get("no_confirm"))
    no_brake = _bool_strict(data.get("no_brake"))

    return {
        "id": mid,
        "name": str(data.get("name") or mid),
        "icon": str(data.get("icon") or ""),
        "desc": str(data.get("desc") or ""),
        "order": _num(data.get("order")),
        "flow": flow,
        "prompt": str(data.get("prompt") or "").strip(),
        "tools": tools,
        "drop_tools": drop,
        "free_no_ask": no_ask,
        "no_confirm": no_confirm,
        "no_brake": no_brake,
        "model": str(data.get("model") or "").strip(),
        "stages": _parse_stages(data.get("stages"), mid),
    }


def _fingerprint():
    """目录里所有 json 的 (名字, mtime, 大小)。变没变只看这个。"""
    fp = []
    try:
        for name in sorted(os.listdir(MODES_DIR)):
            if not name.lower().endswith(".json"):
                continue
            try:
                st = os.stat(os.path.join(MODES_DIR, name))
            except OSError:
                continue
            fp.append((name, st.st_mtime_ns, st.st_size))
    except OSError:
        return ()
    return tuple(fp)


def _reload_if_changed():
    """必要时重扫目录。返回 (modes, ids)，两个都是缓存里的**同一份对象**。

    绝大多数调用只花一次 listdir + 几次 stat，跟 `model_tips` 的热加载同款。
    """
    fp = _fingerprint()
    if _cache["fp"] == fp:
        return _cache["modes"], _cache["ids"]
    with _lock:
        if _cache["fp"] == fp:          # 等锁期间别人已经刷过了
            return _cache["modes"], _cache["ids"]
        modes = {}
        try:
            names = sorted(os.listdir(MODES_DIR))
        except OSError:
            names = []
        for name in names:
            if not name.lower().endswith(".json"):
                continue
            mid = name[:-5]
            if mid.startswith("_"):
                continue
            try:
                modes[mid] = _load_one(os.path.join(MODES_DIR, name), mid)
            except Exception as e:      # noqa: BLE001
                # 单个模式写坏了只是这个模式不出现，不影响其它模式、
                # 更不影响服务（这里在请求线程里跑，抛出去就是 500）。
                print("[warn] 模式 %s 加载失败，已跳过：%s" % (mid, e))
        ids = sorted(modes, key=lambda k: (modes[k]["order"], k))
        _cache.update(fp=fp, modes=modes, ids=ids)
        return modes, ids


def all_modes():
    """给前端的模式清单（按 order 排好）。"""
    modes, ids = _reload_if_changed()
    return [dict(modes[i]) for i in ids]


#: 「改文档」这一步的标准 id。模式流程里声明了它，这个模式就有一步专门用来写文档。
DOC_STAGE_ID = "doc"





def get(mode_id):
    """按 id 取模式；空的 / 不认识的都退回默认模式。

    退回而不是报错：前端可能缓存着已经被删掉的模式名，一条消息不该因为
    "模式文件删了"而发不出去。
    """
    modes, _ = _reload_if_changed()
    mid = str(mode_id or "").strip()
    m = modes.get(mid) or modes.get(DEFAULT_ID)
    if m:
        return m
    # 目录里一个模式都没有（被删光了）：给一份能用的兜底，行为等于以前的任务模式。
    # name 必须跟着上面的 DEFAULT_ID 改：目录被清空时前端拿到的显示名就是它，
    # 对不上会变成「id=standard、名字写着设计」。
    return {"id": DEFAULT_ID, "name": "标准", "icon": "", "desc": "",
            "order": 0, "flow": "task", "prompt": "", "tools": None,
            "drop_tools": [], "free_no_ask": False, "no_confirm": False,
            "no_brake": False, "model": "", "stages": None}


def resolve(mode_id):
    """把前端传来的模式名规整成真实存在的 id。"""
    return get(mode_id)["id"]


def flow_of(mode_id):
    return get(mode_id)["flow"]


def no_confirm_of(mode_id):
    """这个模式是否免掉 run_command 的危险命令确认卡。"""
    return bool(get(mode_id).get("no_confirm"))


def no_brake_of(mode_id):
    """这个模式是否免掉内核三道刹车（同一调用失败 / 额外轮次 / 交付退回）。"""
    return bool(get(mode_id).get("no_brake"))


def prompt_block(mode_id):
    """模式提示词，拼到 system 末尾用。空字符串 = 不加。"""
    m = get(mode_id)
    body = m.get("prompt") or ""
    if not body:
        return ""
    return ("===== 智能体：%s =====\n%s\n===== 智能体结束 ====="
            % (m.get("name") or m["id"], body))


def stages_of(mode_id):
    """这个智能体声明的阶段表；没写 `stages` 就是空列表（老路径）。"""
    return get(mode_id).get("stages") or []


def entry_stage(mode_id):
    """流程的入口阶段 id；没有流程就返回空串（调用方据此走老路径）。"""
    st = stages_of(mode_id)
    return st[0]["id"] if st else ""


def stage_of(mode_id, stage_id):
    """按 id 取阶段；不认识就返回 None（拼错的 id 不该让整轮请求 500）。"""
    sid = str(stage_id or "").strip()
    if not sid:
        return None
    for s in stages_of(mode_id):
        if s["id"] == sid:
            return s
    return None





def stage_index(mode_id, stage_id):
    """第几步（0 起）。认不出返回 -1。"""
    for i, s in enumerate(stages_of(mode_id)):
        if s["id"] == stage_id:
            return i
    return -1


def stage_block(mode_id, stage_id, notes=None, evidence=None):
    """当前这一步的提示词块，由调用方以 `stage_note` 挂到最后一条 user 消息
    的尾巴上（**不进 system**：它每步都换，塞进 system 会让后面整段历史的
    前缀缓存全部作废；老路径返回空串）。

    AI 记忆不在这里：它每轮都由 `build_payload` 的 `ai_memory` 拼到 user
    消息最前面（见 `agent_tools.ai_memory_digest`），交付步只用下面那句提
    一句「先看上面的记忆再写」，不再重复贴一遍全文。

    notes 是前面几步的结论 `[{"id","name","conclusion"}]`。**只传结论、不传
    全文**：前面几步的工具过程留在界面 segs 里给人看，对模型来说那几百行
    调用记录只是噪音，而这一步真正需要的是"上一步得出了什么"。

    evidence 是前面几步**真正取到的工具结果原文**（读文件 / 搜代码，见
    web_agent._note_evidence）。只传结论时，下一步要写文档就得把上一步读过
    的文件整套重读 —— 实测 design 第 3 步把第 1 步读过的 8 个文件又读了一遍，
    十几次工具调用白烧。原文给到这里，它就能直接引用。
    """
    st = stage_of(mode_id, stage_id)
    if not st:
        return ""
    allst = stages_of(mode_id)
    idx = stage_index(mode_id, stage_id)
    title = get(mode_id).get("name") or mode_id
    lines = ["===== 流程：%s（第 %d/%d 步 · %s）====="
             % (title, idx + 1, len(allst), st["name"]),
             # 不用「这一轮你只做「X」这一步」开头：模型把这句里的「这一轮」
             # 读成「这一小步」，干完一小块就当这一步结束了，于是每轮交一次棒
             # （2026-11-20 实测 4 轮 ×4、末轮只花 1 秒）。步的边界改由下面
             # 「全流程：①…→④」「你现在在 ①…后面几步各有各的活」承担。
             # 只留「干完才能交棒」这半边，且把「干完」说成本步的活全做完。
             ("这是最后一步，前面几步已经做完；收尾时调用 finish_stage。")
             if idx == len(allst) - 1 else
             ("这一步的活没干完（编译还红、该查的没查），"
              "就继续在本轮调工具往下干 —— "
              "一轮内步数不限，不会因为干得长被掐断，这中间**不要**调用 "
              "finish_stage。等这一步该干的活真的全干完了，再调用它交棒。"
              "交棒前自问三句：清单每一条都落地了吗？"
              "该编译的编译过且通过了吗？心里还有「留给下一轮再弄」的念头吗？"
              "—— 有，就现在干完再交。")]
    # 全局路线图。只告诉模型"第 1/6 步"没用 —— 它不知道另外五步是什么，
    # 只看到"这一小步要干活"，就会本能地把整个任务一次做完（实测：scan
    # 阶段读完源码直接写 md 结论文档，因为"写文档"在它看来是任务的一部分）。
    # 把六步全摆出来、标出当前位置，它才知道写文档是第 5 步的事。
    marks = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫"
    def _mk(i):
        return marks[i] if i < len(marks) else "(%d)" % (i + 1)
    lines.append("全流程：" + " → ".join(
        "%s %s" % (_mk(i), x["name"]) for i, x in enumerate(allst)))
    if idx == len(allst) - 1:
        lines.append(
            "你现在在 %s「%s」——**最后一步**，前面几步的活都做完了，"
            "这一轮只汇总、不再回头改任何东西。" % (_mk(idx), st["name"]))
    else:
        # 只在流程里**真有**那一步时才提它：没有 doc 阶段的模式（任务）若照旧说
        # 「写文档只在「改文档」」，等于把模型往一个不存在的步骤上引。
        # 当前这一步自己就是那个角色时（永久模式的「查改编验」既改又验）不要
        # 自指 ——「写文件只在「改代码并验证」」这句等于什么也没说，还会让它以为
        # 该把活留给别人。注意不能改成「往下找另一个有写工具的」，design 的
        # doc 阶段也有写工具，那样会指到错的步骤上。
        # 只认配置里**显式**声明的阶段 tools：阶段不写 tools 的模式（standard
        # 现在四阶段共用智能体级那张表）在这里推断不出 writers，scope 只留 doc
        # 那句。那是预期 —— 这种模式的"别越界"靠阶段 prompt 自己写清，不靠这句。
        writers = [x for x in allst
                   if "write_file" in (x.get("tools") or [])
                   or "edit_file" in (x.get("tools") or [])]
        docer = next((x for x in allst if x["id"] == DOC_STAGE_ID), None)
        scope = []
        if st.get("scope") is not None:
            # 阶段自己声明了边界（见 _parse_stages 的 "scope"）：原样用，不推断。
            # 自动推断只认「第一个」能写文件的阶段，流程里有第二个能写的步骤时
            # 一定会指错，那种流程就该自己把这句写清楚。
            if st["scope"]:
                scope.append(st["scope"])
        else:
            if writers and writers[0]["id"] != st["id"]:
                scope.append("写文件只在「%s」" % writers[0]["name"])
            if docer and docer["id"] != st["id"]:
                scope.append("写文档只在「%s」" % docer["name"])
        lines.append(
            "你现在在 %s「%s」。**后面几步各有各的活，这一轮一件都不要替它们做**——"
            "越界产出的东西不会被采纳（%s）。"
            % (_mk(idx), st["name"], "，".join(scope) or "只做本步该做的事"))
        # 光说"越界不会被采纳"不够：实测 design 第 1 步（查证定方案）没有写文件
        # 工具，模型就把整篇 md 贴进正文，末尾还写「这一轮我没有写文件的能力，
        # 请你保存为 xxx.md」—— 它知道本步不能写文件，但把"贴出来"当成了
        # 唯一能把内容交给用户的通道，于是第 3 步（改文档）再产出一遍同样的东西。
        # 必须把「正文」这个通道也点明：正文只报进展，成品全文归负责那一步。
        lines.append(
            "**正文只写给人看的进展**（看了什么、结论是什么、下一步走哪），"
            "不要在这里输出最终交付物的全文（整篇文档 / 大段代码 / 完整总结）："
            "这一轮贴出来不会被保存成文件，「%s」那步还会再产出一次，"
            "用户看到的就是同一件事做了两遍。"
            % allst[-1]["name"])
    # 这一步到底能用什么，写成一句人话。
    # 有实测：带着 adb 的阶段里，模型在 finish_stage 的结论中写「工具表里没有
    # 给我 adb / probe，我动不了手」然后反复重试交棒。工具表本身它看得到，
    # 但它会按"阶段名字"想象能力边界（"这一步叫复现，大概是只读的"）。
    # 把「给不给你看设备 / 能不能改代码」摊开说，这种自我设限就没借口了。
    # 阶段没写 tools = 沿用模式级白名单（跟 filter_schemas 判 `is not None`
    # 是同一套语义）。**不在这里回落的话这段会误判**：读到的空集被当成"这一步
    # 一个工具都没有"，于是往提示词里写「别读文件、别跑命令」，可它实际有
    # adb —— 模型照着提示词自我设限，工具在表里也不敢调。
    _st_tools = st.get("tools")
    if _st_tools is None:
        _st_tools = get(mode_id).get("tools") or []
    declared = {str(x) for x in _st_tools if x}
    # 模式级黑名单（drop_tools）是在 filter_schemas 出口统一剔的，这里也要跟一遍：
    # 测试模式 `"drop_tools": ["ask_user"]` 要全程无人值守，少这一步，
    # 提示词就会对它说「你能问用户」，而工具表里根本没有 ask_user。
    tools_set = set(declared) - set(get(mode_id).get("drop_tools") or ())
    # finish_stage 只负责交棒，不算"能力"，不参与下面这段能力描述：交付步的工具表
    # 里恰恰只有它，按非空判就会走进 caps 分支、caps 空时写一句「只读查证」——
    # 而那一步最不该读文件。
    real = tools_set - {"finish_stage"}
    if real:
        caps = []
        if real & {"device", "image"}:
            caps.append("看设备（device：控件表 / 点按 / 滑动 / 截屏，"
                        "serial=\"win\" 换成这台电脑）")
        if "adb" in real:
            caps.append("跑 adb（adb：logcat 起流看实时 / 抓一段并按关键词搜，其余命令 args 透传）")
        if real & {"write_file", "edit_file"}:
            caps.append("改代码")
        if "gradle" in real:
            caps.append("编译装包")
        if "run_command" in real or "run_script" in real:
            caps.append("跑命令")
        if "ffmpeg" in real:
            caps.append("处理音视频（ffmpeg，参数原样透传）")
        if "ask_user" in real:
            caps.append("问用户（几条路挑一条 / 等人做完一件事）")
        if "free" in real:
            caps.append("跑 free/src 的复用脚本（free）")
        lines.append("这一步给你的能力：%s。别自己想象边界，工具表里没有的才是真没有。"
                     "要查好几处就在同一条回复里发好几个调用（2-6 个，框架并发跑），"
                     "别一轮一个 —— 每多一轮就是整段历史再发一次。"
                     "只有一个要调就只发一个，别硬凑。"
                     % "、".join(caps))
    else:
        # 工具表只剩 finish_stage（专指交付这种只交棒的步骤）：不点明的话，模型会
        # 照着自己对"交付"的想象去读文件/跑命令（历史里这些形状都在），然后被阶段
        # 闸门一个个拒掉，白烧好几轮才想起交棒。
        lines.append("这一步**没有工具**（工具表里只有 finish_stage）："
                     "别读文件、别跑命令，把结论写进 finish_stage 交棒即可。")
    # 阶段提示就是下面那个 prompt 字段本身，没有外置覆盖层（2026-11-20 把
    # modeltips/stages.json 并回来了：11 段文案放那边、其余阶段放 modes，同一阶段
    # 的文案存两份，改一处漏一处，迟早对不上）。
    # 代价是改文案要动模式配置文件 —— 那份 json 同时写着工具表、跳转关系和闸门，
    # 所以改完用 svn diff 核一遍：只该动 prompt，别的字段一个都不许变。
    #
    # ★ 四层分工，改文案前先想清这句该放哪一层：
    #   能力层 = 插件 SCHEMA 的 description：工具「做了什么、有什么客观后果」，
    #            例如日志落到哪个文件、哪个 action 会毁现场、两种取法差多少字节；
    #   纪律层 = 用户的记忆：跨工作区的长期约定，例如「日志先落盘再分析」；
    #   判断层 = 这里：这一轮该不该动手、走哪条路、交棒给谁；
    #   原理层 = modeltips/system.json 的 framework_note（代码兜底见
    #            agent_llm._FRAMEWORK_NOTE）：解释机制为什么这样设计，不下指令。
    #            它跨全部阶段不变，所以进 system、不进这里 —— 塞进来就跟着
    #            stage_note 每交一次棒重算，前缀缓存全断（实测命中率压到 25%）。
    #   以前把「怎么调 adb」抄进阶段提示，同一段话散在 7 处，还漏了 standard.doc
    #   （它的文案直接写在 modes/standard.json 里），改完照样漏一条。
    #   现在阶段提示只说「用 device 拿证据」，具体调法写进 device 的工具描述。
    #
    # ★ 阶段提示里**不要**写参数级细节（落盘路径、容量数字、action 名堆砌）。
    lines.append(st.get("prompt") or "")
    if lines[-1] == "":
        lines.pop()
    if notes:
        # 只留最近几条：自循环（永久模式的 loop 指回自己）会让这个列表一直长下去，
        # 24 轮后光「前面几步的结论」就几千字，把真正有用的信息挤掉。
        # 早期的结论本来也已经被后来的覆盖了，留一行说明省了几步就够。
        shown = notes[-MAX_NOTES:]
        lines.append("前面几步的结论：")
        if len(notes) > len(shown):
            lines.append("（更早的 %d 步已省略）" % (len(notes) - len(shown)))
        for n in shown:
            lines.append("- %s：%s" % (n.get("name") or n.get("id") or "上一步",
                                       (n.get("conclusion") or "").strip() or "（无）"))
    # 最后一步（交付）不塞原文：它只汇总结论，没有工具需要这些原文，
    # 塞进去只会把结论挤出上下文窗口。
    if evidence and idx < len(allst) - 1:
        lines.append("前面几步取到的工具结果原文（**直接引用，不要再调一次同样的工具**；"
                     "标了「无结果」的是已经查过、确实没有的，别再去撞一遍）：")
        for e in evidence:
            lines.append("- [%s · %s%s] %s"
                         % (e.get("stage") or "前面",
                            e.get("tool") or "",
                            "" if e.get("ok") else " · 无结果",
                            e.get("args") or ""))
            txt = (e.get("text") or "").strip()
            if txt:
                lines.append(txt)
    if st["next"]:
        labels = []
        for x in st["next"]:
            nm = next((s["name"] for s in allst if s["id"] == x), x)
            labels.append("%s（%s）" % (x, nm))
        # 单出口时写「只能填」而不是「可选」：写成可选模型会自己编一个别的 id
        # 填上去（deliver 尤其常见），被硬拒一轮后又得白跑。
        how = ("只能填 %s" % labels[0]) if len(labels) == 1 \
            else ("可选：%s" % "、".join(labels))
        lines.append("finish_stage 怎么填：conclusion 写这一步的结论（具体到文件、行号、"
                     "结论、待办 —— 后面几步的结论会带过去，过程在历史里但不会重读，"
                     "所以写全）；next 填下一步的 id，%s。" % how)
    else:
        lines.append("这是最后一步：收尾时调用 finish_stage，conclusion 写最终交付结论，"
                     "next 留空。")
        # 记忆全文由 build_payload 的 ai_memory 拼在 user 消息最前面，这里只提醒
        # 一句怎么填 memory —— 同一份贴两遍纯属白付几千 token。
        lines.append("`memory` 参数写的是「追加一条」：先看这条消息最前面的 AI 记忆，"
                     "已有条目覆盖过的、和它们冲突的都不要再写，只写里面还没有、"
                     "且以后真用得上的（≤20 字）；上面没有任何记忆块就说明现在是空的，"
                     "那就写一条真正能复用的一句经验。没值得记的就传空串。")
    lines.append("===== 流程结束 =====")
    return "\n".join(lines)


def cfg_for(cfg, mode_id):
    """按模式覆盖模型（必要时连网关一起换）。没配 model 就原样返回同一个 cfg 对象。

    模式 json 里写的 model 可能是**别的网关**上的名字（比如某个模式固定用
    自建的 `deepseek-flash`）。只换 model 不换 base_url，请求就会拿着这个名字
    去打默认网关，上游回 404 / model not found —— 看着像"这个模式坏了"。
    所以这里按模型名反查它属于哪个端点（agent_endpoints.endpoint_of_model），
    查得到就一整套换过去。
    """
    model = get(mode_id).get("model") or ""
    if not model or model == (cfg or {}).get("model"):
        return cfg
    out = dict(cfg or {})
    out["model"] = model
    try:
        import agent_endpoints        # 放函数里 import：模块级会绕成循环引用
        ep_id = agent_endpoints.endpoint_of_model(cfg, model)
        if ep_id:
            target = agent_endpoints.resolve(cfg, ep_id)
            out["base_url"] = target["base_url"]
            out["api_key"] = target["api_key"]
            out["endpoint"] = target["endpoint"]
    except Exception as e:            # noqa: BLE001
        # 端点解析坏了不能让整轮对话失败：退回"只换模型名"的老行为
        print("[warn] 模式 %s 的端点解析失败：%s" % (mode_id, e))
    return out


def _by_names(schemas, allowed):
    names = set(allowed or ())
    return [s for s in schemas
            if str((s.get("function") or {}).get("name") or "") in names]


def filter_schemas(schemas, mode_id, stage_id=""):
    """按智能体（可选：再按阶段）的白名单裁剪工具表。

    兜底：裁完一个都不剩就退回原表 —— 空工具表是这套系统最贵的故障
    （模型只能把调用写进正文，整轮静默失效，见 agent_actions.all_schemas
    里那三段注释），白名单写错不值得拿它去换。

    `stage_id` 是当前流程阶段：它的 tools 只在智能体白名单**之内**再收窄一次，
    不会越权放出智能体本身没允许的工具。两级都是 `null` / 没写 = 不裁剪。

    常驻工具（finish_stage / free / memory_save / memory_search /
    ffmpeg / figma）**不再兜底注入**，全部写在各模式的阶段白名单里：谁少写了
    哪一步就真的没有，工具表能一眼数清，也不会冒出「配置里没写、运行期却有」
    的隐式行为 —— 那种隐式注入会让「这一步到底能干什么」变成两份事实
    （json 一份、代码一份），改配置的人永远猜不到。

    模式可以用 `drop_tools` 把它自己不想要的任何工具再剔掉（含 ask_user）——
    测试模式要求全程无人值守，就是靠这个把 ask_user 禁掉的。
    """
    kept = schemas
    allowed = get(mode_id).get("tools")
    if allowed:
        picked = _by_names(kept, allowed)
        if picked:
            kept = picked
        else:
            print("[warn] 模式 %s 的工具白名单一个都没命中，本轮退回全量"
                  % get(mode_id)["id"])
    st = stage_of(mode_id, stage_id) if stage_id else None
    # 判 `is not None` 而不是真假值：`"tools": []` 是明确表达"本步不给工具"，
    # 只有**没写**这个字段（None）才表示沿用智能体级白名单。
    if st and st.get("tools") is not None:
        picked = _by_names(kept, st["tools"])
        # `"tools": []` 是有意为之（一个都不给），不套用下面"一个都没命中就
        # 退回全量"那条兜底 —— 退回全量等于把交付步变成万能步。
        if picked or not st["tools"]:
            kept = picked
        else:
            print("[warn] 模式 %s 的阶段 %s 工具白名单没命中，退回智能体级"
                  % (get(mode_id)["id"], st["id"]))
    # MCP 常驻：`.ai/mcp.json` 里写了 `"always": true` 的 server，其工具不写进
    # 任何白名单也常驻（`figma` 这类转发插件就是靠它）。位置必须在**阶段裁剪
    # 之后**：模式级 `"tools"` 为 null 的模式靠阶段白名单吃饭，放在前面就会被
    # 阶段那一刀切掉。收尾步（`"tools": []` / `"next": []`）不给：交付那一步
    # 只该交棒，不该再去调外部 server。
    if not (st and (st.get("tools") == [] or st.get("next") == [])):
        try:
            import mcp_client   # 放函数里：没接 MCP 的模式不必为它多一次导入
            extra_mcp = mcp_client.always_tool_names()
        except Exception:       # noqa: BLE001  配置坏了也不能让工具表消失
            extra_mcp = set()
        if extra_mcp:
            have = {str((k.get("function") or {}).get("name") or "") for k in kept}
            kept = kept + [s for s in schemas
                           if str((s.get("function") or {}).get("name") or "")
                           in extra_mcp - have]
    # 出口统一剔 drop_tools（模式级黑名单）。放最末尾而不是拦上面两处白名单：
    # 模式级和阶段级都要受它约束，出口一次过，谁写的都删得掉。
    # 测试模式「全程无人值守」就靠 `"drop_tools": ["ask_user"]` 成立。
    drop = set(get(mode_id).get("drop_tools") or ())
    if drop:
        kept = [s for s in kept
                if str((s.get("function") or {}).get("name") or "") not in drop]
    return kept
