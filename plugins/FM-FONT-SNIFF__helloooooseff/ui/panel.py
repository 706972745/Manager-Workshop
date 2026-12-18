"""主窗口（Tk）：六列、三色、勾选、确认。

界面规矩（都是硬要求，不是审美）：
- 每行**必须**同时有「被替换」和「替换为」，两列都不许省；
- 颜色只是辅助，差异列必须有文字；
- 红项默认不勾，「全选」也跳红；
- 绿色不占视觉权重，折叠在顶部一行统计里；
- 没有 tkinter 时不让用户看到崩溃，改走 ``web_panel`` 的本地回环页面，由
  ``ui.window`` 开成独立窗口——那条路同样能勾选、能确认，规则不打折；
  本地页面也起不来才退文本清单。
"""

from __future__ import annotations

import threading

import execute
import state
from locales import t
from model import RED
from proto import log
from ui import pair, run_async, selection, web_panel

COLORS = {"green": "#2E7D32", "yellow": "#8A6D00", "red": "#A32D2D"}


def build_rows(result) -> list:
    """``("group", DocInfo)`` 与 ``("need", Need)`` 的序列（多文档才插分组行）。"""
    multi = len(result.docs) > 1
    rows = []
    for doc in result.docs:
        needs = result.needs_of(doc.info.id)
        if multi:
            rows.append(("group", doc.info))
        for need in needs:
            rows.append(("need", need))
    return rows


def summary_text(result) -> str:
    counts = result.counts()
    return t("win.summary", confirm=counts.get("needConfirm", 0),
             green=counts.get("green", 0), yellow=counts.get("yellow", 0),
             red=counts.get("red", 0))


def open_panel(result, on_done=None) -> None:
    """在 daemon 线程里开窗口——主线程要继续读 stdin。"""

    def run():
        try:
            import tkinter as tk
            from tkinter import messagebox, ttk
        except Exception:
            log("没有 tkinter，改用本地回环面板")
            web_panel.open_panel(result)
            if on_done:
                on_done()
            return
        try:
            _build(tk, ttk, messagebox, result, on_done)
        except Exception as exc:  # 界面崩了也不能让插件退出
            # Tk 在但画不出来时，用户同样要能确认——改走网页面板，规则不打折
            log(f"面板异常：{type(exc).__name__}: {exc}，改用本地回环面板")
            try:
                web_panel.open_panel(result)
            except Exception as exc2:
                log(f"回环面板也起不来：{exc2}")
                if on_done:
                    on_done()
                return
            if on_done:
                on_done()

    threading.Thread(target=run, daemon=True).start()


def _build(tk, ttk, messagebox, result, on_done) -> None:
    root = tk.Tk()
    root.title(t("win.title"))
    root.geometry("1000x520")
    root.minsize(820, 380)

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure("Treeview", rowheight=26, font=("Microsoft YaHei UI", 9))
    style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"))

    header = tk.Frame(root, padx=12, pady=8)
    header.pack(fill="x")
    doc_titles = " / ".join(d.info.title for d in result.docs) or "—"
    app_names = " / ".join(sorted({d.info.app for d in result.docs if d.info.app})) or "—"
    source = result.source or "—"
    tk.Label(header, text=doc_titles, font=("Microsoft YaHei UI", 11, "bold"),
             anchor="w").pack(fill="x")
    tk.Label(header, text=f"{t('win.headerApp')} {app_names}    "
                          f"{t('win.headerSource')} {source}",
             fg="#666", anchor="w").pack(fill="x")
    tk.Label(header, text=summary_text(result), fg="#333", anchor="w").pack(fill="x", pady=(4, 0))

    body = tk.Frame(root, padx=12)
    body.pack(fill="both", expand=True)

    columns = ("chk", "from", "to", "diff", "risk")
    tree = ttk.Treeview(body, columns=columns, show="headings", selectmode="browse")
    tree.heading("chk", text="")
    tree.heading("from", text=t("win.colFrom"))
    tree.heading("to", text=t("win.colTo"))
    tree.heading("diff", text=t("win.colDiff"))
    tree.heading("risk", text=t("win.colRisk"))
    tree.column("chk", width=34, anchor="center", stretch=False)
    tree.column("from", width=350, anchor="w")
    tree.column("to", width=350, anchor="w")
    tree.column("diff", width=170, anchor="w")
    tree.column("risk", width=70, anchor="center", stretch=False)

    for name, color in COLORS.items():
        tree.tag_configure(name, foreground=color)
    tree.tag_configure("group", font=("Microsoft YaHei UI", 9, "bold"), foreground="#444")

    scroll = ttk.Scrollbar(body, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=scroll.set)
    tree.pack(side="left", fill="both", expand=True)
    scroll.pack(side="right", fill="y")

    index_of: dict[str, object] = {}

    def render():
        tree.delete(*tree.get_children())
        index_of.clear()
        for idx, (kind, obj) in enumerate(build_rows(result)):
            iid = f"row{idx}"
            if kind == "group":
                tree.insert("", "end", iid=iid, values=("", f"▶ {obj.title}", "", "", ""),
                            tags=("group",))
                continue
            need = obj
            index_of[iid] = need
            tree.insert("", "end", iid=iid, values=pair.render_row(need),
                        tags=(pair.tag_of(need),))

    def on_click(event):
        region = tree.identify("region", event.x, event.y)
        if region != "cell":
            return
        if tree.identify_column(event.x) != "#1":
            return
        iid = tree.identify_row(event.y)
        need = index_of.get(iid)
        if need is None or need.lib is None:
            return
        selection.toggle(need)
        tree.item(iid, values=pair.render_row(need))

    tree.bind("<Button-1>", on_click)

    footer = tk.Frame(root, padx=12, pady=10)
    footer.pack(fill="x")

    usage_label = tk.Label(footer, text="", fg="#666", anchor="w")
    usage_label.pack(side="left")

    def refresh_usage(event=None):
        iid = tree.focus()
        need = index_of.get(iid)
        if need is not None:
            usage_label.config(text=t("win.usageLine", text=pair.usage_text(need)))

    tree.bind("<<TreeviewSelect>>", refresh_usage)

    buttons = tk.Frame(footer)
    buttons.pack(side="right")

    def do_copy():
        text = pair.copy_list(result)
        try:
            root.clipboard_clear()
            root.clipboard_append(text)
        except Exception:
            pass
        messagebox.showinfo(t("win.title"), t("win.copyDone"))

    def do_check():
        import selfcheck

        def done(info, error):
            if error is not None:
                messagebox.showerror(t("settings.permTitle"), str(error))
                return
            messagebox.showinfo(t("settings.permTitle"), selfcheck.summary_line(info))

        # 自检要打一次 HTTP，放主线程会让窗口卡住
        run_async(root, selfcheck.run, done)

    def do_select_all():
        skipped = selection.select_all(result.needs)
        render()
        if skipped:
            messagebox.showinfo(t("win.title"), t("grade.red") + f" ×{skipped}")

    def do_ignore():
        for doc in result.docs:
            state.ignore_add("doc", doc.info.id)
        messagebox.showinfo(t("win.title"), t("toast.ignored"))
        root.destroy()

    def do_confirm():
        chosen = selection.selected(result.needs)
        if not chosen:
            messagebox.showinfo(t("win.title"), t("win.noNeeds"))
            return
        reds = [n for n in chosen if n.grade == RED]
        if reds:
            preview = "\n".join(f"· {pair.render_pair(n)[0]} → {pair.render_pair(n)[1]}"
                                for n in reds[:8])
            if not messagebox.askyesno(
                    t("win.title"),
                    f"{t('grade.red')} ×{len(reds)}\n\n{preview}\n\n{t('win.redWarn')}"):
                return
        try:
            info = execute.activate(chosen, scope="session",
                                    doc_title=result.docs[0].info.title if result.docs else "")
        except execute.GateError:
            messagebox.showerror(t("win.title"), t("win.gateHint"))
            return
        except Exception as exc:
            messagebox.showerror(t("win.title"), t("err.api", msg=str(exc)))
            return
        count = len(info.get("paths") or ())
        if count == 0:
            messagebox.showinfo(t("win.title"), t("win.alreadyActive"))
            refresh_confirm()
            return
        messagebox.showinfo(t("win.title"),
                            t("win.activated", n=count) + "\n\n" + t("win.reopenHint"))
        root.destroy()

    tk.Button(buttons, text=t("win.copyList"), width=12, command=do_copy).pack(side="left", padx=4)
    tk.Button(buttons, text=t("win.checkPerm"), width=12, command=do_check).pack(side="left", padx=4)
    tk.Button(buttons, text=t("win.selectAll"), width=16, command=do_select_all).pack(side="left", padx=4)
    tk.Button(buttons, text=t("win.ignoreDoc"), width=18, command=do_ignore).pack(side="left", padx=4)
    tk.Button(buttons, text=t("win.later"), width=8, command=root.destroy).pack(side="left", padx=4)
    confirm_btn = tk.Button(buttons, text=t("win.confirm", n=selection.selected_count(result.needs)),
                            width=24, command=do_confirm, bg="#2563EB", fg="white",
                            activebackground="#1D4ED8", activeforeground="white")

    def refresh_confirm():
        confirm_btn.config(text=t("win.confirm", n=selection.selected_count(result.needs)))

    tree.bind("<ButtonRelease-1>", lambda e: (refresh_usage(), refresh_confirm()), add="+")
    confirm_btn.pack(side="left", padx=4)

    render()
    refresh_confirm()

    root.protocol("WM_DELETE_WINDOW", root.destroy)
    root.lift()
    if not result.needs:
        # 先让窗口画出来再弹框，否则用户只看到一个孤零零的对话框
        root.after(200, lambda: messagebox.showinfo(t("win.title"), t("win.empty")))
    root.mainloop()
    if on_done:
        on_done()
