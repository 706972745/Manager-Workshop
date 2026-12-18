"""菜单标题常量。

**必须与 plugin.json 的 ``menus[].title`` 逐字一致**——主程序把标题原样回传，
插件按标题分派；两处不一致的表现就是「点了没反应」。
``tests/selftest.py`` 会做一致性校验。
"""

SCAN_DOC = "嗅探当前打开的设计文档…"
PREFLIGHT = "预检文件或文件夹…"
LAST_RESULT = "查看上次嗅探结果"
UNDO = "撤销上次启用"

# 分派顺序按前缀匹配（标题里可能有省略号，用户看到的就是这一串）
ALL = (SCAN_DOC, PREFLIGHT, LAST_RESULT, UNDO)


def dispatch_key(menu_title: str) -> str:
    """把回传的标题映射成内部动作键；认不出就返回空串。"""
    title = (menu_title or "").strip()
    if not title:
        return ""
    for known in ALL:
        if title == known or title.rstrip("…") == known.rstrip("…"):
            return known
    # 容错：主程序偶尔会因为本地化显示而改动末尾省略号
    head = title.rstrip("…. ")
    for known in ALL:
        if head and known.startswith(head):
            return known
    return ""
