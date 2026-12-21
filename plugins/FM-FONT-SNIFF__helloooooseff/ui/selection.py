"""勾选逻辑（纯函数，可单测）。

两条硬规则写在这里，而不是散在界面回调里：
1. **红项默认不勾**；
2. **「全选」也不能把红项勾上** —— 这是「非绿色必须由用户确认」最容易被悄悄违反的地方。
"""

from __future__ import annotations

from model import GREEN, RED


def toggle(need) -> None:
    need.selected = not need.selected


def select_all(needs) -> int:
    """全选。红项强制保持不勾，返回被跳过的数量。"""
    skipped = 0
    for need in needs:
        if need.grade == RED:
            need.selected = False
            skipped += 1
        else:
            need.selected = True
    return skipped


def clear_all(needs) -> None:
    for need in needs:
        need.selected = False


def selected(needs) -> list:
    return [n for n in needs if n.selected and n.lib is not None]


def selected_count(needs) -> int:
    return len(selected(needs))


def green_auto(needs) -> list:
    """策略为 auto 时可以直接动手的那批：只有绿色。"""
    return [n for n in needs if n.grade == GREEN and n.lib is not None and not n.confirm_required]
