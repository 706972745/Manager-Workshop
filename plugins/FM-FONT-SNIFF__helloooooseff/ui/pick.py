"""选文件 / 选文件夹。优先 tkinter，没有就退到 WinForms 对话框。"""

from __future__ import annotations

from locales import t
from ui import ps_ui

FILE_TYPES = ("cdr", "cdt", "ai", "psd", "psb", "pdf", "eps", "idml", "docx", "pptx", "svg")


def _tk():
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception:
        return None
    return tk, filedialog


def _choose_kind() -> str:
    """问用户要预检文件还是文件夹。返回 ``files`` / ``folder`` / 空串。"""
    tk_mod = _tk()
    if tk_mod is None:
        return "files" if ps_ui.confirm(t("pick.confirmFiles")) else "folder"

    tk, _ = tk_mod
    choice = {"kind": ""}

    def run():
        root = tk.Tk()
        root.title(t("pick.title"))
        root.resizable(False, False)
        root.attributes("-topmost", True)
        frame = tk.Frame(root, padx=18, pady=14)
        frame.pack()

        tk.Label(frame, text=t("pick.ask"), font=("Microsoft YaHei UI", 10)).pack(anchor="w", pady=(0, 10))

        def pick(kind):
            choice["kind"] = kind
            root.destroy()

        row = tk.Frame(frame)
        row.pack(fill="x")
        tk.Button(row, text=t("pick.files"), width=12,
                  command=lambda: pick("files")).pack(side="left", padx=(0, 8))
        tk.Button(row, text=t("pick.folder"), width=12,
                  command=lambda: pick("folder")).pack(side="left")
        tk.Button(frame, text=t("pick.cancel"), width=8, command=root.destroy).pack(anchor="e", pady=(12, 0))
        root.mainloop()

    run()
    return choice["kind"]


def pick_paths() -> list:
    """返回用户选中的路径列表（文件可多选，文件夹单个）。"""
    kind = _choose_kind()
    if not kind:
        return []

    tk_mod = _tk()
    if tk_mod is not None:
        tk, filedialog = tk_mod
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            if kind == "folder":
                folder = filedialog.askdirectory(title=t("pick.chooseFolder"))
                return [folder] if folder else []
            pattern = " ".join(f"*.{ext}" for ext in FILE_TYPES)
            files = filedialog.askopenfilenames(
                title=t("pick.chooseFiles"),
                filetypes=[(t("pick.ftDesign"), pattern), (t("pick.ftAll"), "*.*")],
            )
            return [f for f in (files or ()) if f]
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    return ps_ui.choose(kind)
