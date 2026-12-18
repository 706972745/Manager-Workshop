"""界面子包。

Tk 不是线程安全的：耗时的调用（自检要打 HTTP，可能几百毫秒到几秒）不能放在
按钮回调里，否则窗口会「未响应」；但 messagebox、控件读写又只能回主线程做。
:func:`run_async` 就是这两件事的桥：后台线程干活，``after()`` 轮询，回主线程说话。
"""

from __future__ import annotations

import threading


def run_async(root, work, on_done, interval: int = 120) -> None:
    """后台跑 ``work()``，回到 Tk 主线程调用 ``on_done(value, error)``。

    ``on_done`` 一定在主线程被调用：可以安全地读写控件、弹 messagebox。
    参数固定两个位置（结果、异常），异常为 ``None`` 表示成功。
    """

    box: dict = {}

    def runner() -> None:
        try:
            box["value"] = work()
        except Exception as exc:  # 交给 UI 线程决定怎么说
            box["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()

    def poll() -> None:
        if thread.is_alive():
            root.after(interval, poll)
            return
        if "error" in box:
            on_done(None, box["error"])
        else:
            on_done(box.get("value"), None)

    root.after(interval, poll)
