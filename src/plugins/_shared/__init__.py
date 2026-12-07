"""插件之间共享的私有逻辑层（加载器不把它当插件：`_` 开头）。

放这里的规矩：**至少被两个插件用**才配得上这个目录。
只有一个插件用的放到那个插件自己的文件夹里。
"""


def tri(v, default: bool) -> bool:
    """三态布尔参数：空串 / None 都表示「没传」，用 default。

    工具的 required 已经是参数全集（每个参数都必传），原本靠「有没有这个 key」
    表达的默认值就只能压到取值上：空串 = 用默认，"false" / "0" = 显式关，
    "true" / "1" = 显式开。认不出的值按 default 处理 —— 不让一个拼错的字符串
    把整次工具调用打断。
    """
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if not s:
        return default
    if s in ("0", "false", "no", "off"):
        return False
    if s in ("1", "true", "yes", "on"):
        return True
    return default
