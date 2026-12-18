"""设置面板（Tk）。必须在 daemon 线程里跑，主线程要留给 stdin。

两个已知坑（规范里点名的）：
1. 在插件主线程里 ``mainloop()`` = 插件卡死（面板开着时右键菜单还要分发）；
2. 没有 tkinter 的运行时直接崩，会让用户看到「插件启动 1 秒就退出」——
   所以这里 try 住，退到 :mod:`ui.web_settings` 的本地回环页面（能改、能存），
   只有回环页也起不来才退回「手改 config.json」。
"""

from __future__ import annotations

import threading

import config
import selfcheck
from locales import set_locale, t
from proto import log
from ui import run_async, web_settings


def open_settings_panel() -> None:
    threading.Thread(target=_run, daemon=True).start()


def _run() -> None:
    cfg = config.load(force=True)
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except Exception:
        log("没有 tkinter，设置面板改用本地回环页面")
        web_settings.open_settings()
        return
    try:
        _build(tk, ttk, filedialog, messagebox, cfg)
    except Exception as exc:
        # Tk 在、但面板画不出来（字体缺失、远程会话、主题异常……）也走网页版，
        # 别再把用户推去手改 config.json
        log(f"设置面板异常：{type(exc).__name__}: {exc}，改用本地回环页面")
        _try_destroy(tk)
        web_settings.open_settings()


def _try_destroy(tk) -> None:
    try:
        root = getattr(tk, "_default_root", None)
        if root is not None:
            root.destroy()
    except Exception:
        pass


def _build(tk, ttk, filedialog, messagebox, cfg) -> None:
    root = tk.Tk()
    root.title(t("settings.title"))
    root.geometry("560x560")
    root.resizable(False, False)

    body = tk.Frame(root, padx=14, pady=12)
    body.pack(fill="both", expand=True)

    # 权限自检区（放最上面：这是用户最容易卡住的地方）
    perm_frame = tk.LabelFrame(body, text=t("settings.permTitle"), padx=10, pady=8)
    perm_frame.pack(fill="x", pady=(0, 10))
    perm_label = tk.Label(perm_frame, text="…", anchor="w", justify="left", wraplength=500)
    perm_label.pack(fill="x")

    def refresh_perm():
        def done(info, error):
            if error is not None:
                perm_label.config(text=f"{t('settings.permFail', perm='write:fonts')}\n{error}",
                                  fg="#A32D2D")
                return
            if info.get("error"):
                perm_label.config(text=f"{t('settings.permFail', perm='write:fonts')}\n{info['error']}",
                                  fg="#A32D2D")
            elif info.get("missing"):
                perm_label.config(
                    text=t("settings.permFail", perm=", ".join(info.get("missing") or ()))
                    + "\n" + t("settings.needRestart"),
                    fg="#A32D2D")
            elif info.get("gate") == "blocked":
                # 权限够但总开关没开：这是最容易让人以为插件坏掉的状态
                perm_label.config(text=t("settings.permGate"), fg="#8A6D00")
            else:
                perm_label.config(text=t("settings.permOk") + "  " + t(
                    "settings.version", version=info.get("version") or "?",
                    api=info.get("apiVersion") or "?"),
                    fg="#2E7D32")

        # 自检要打一次 HTTP；放主线程会让面板「未响应」
        run_async(root, lambda: selfcheck.run(write_file=False), done)

    tk.Button(perm_frame, text=t("settings.permTitle"), command=refresh_perm).pack(anchor="e", pady=(6, 0))

    # 策略
    policy_var = tk.StringVar(value=cfg.get("policy") or "ask")
    policy_frame = tk.LabelFrame(body, text=t("settings.policy"), padx=10, pady=6)
    policy_frame.pack(fill="x", pady=(0, 8))
    for value, key in (("ask", "settings.ask"), ("auto", "settings.auto"), ("off", "settings.off")):
        tk.Radiobutton(policy_frame, text=t(key), value=value, variable=policy_var,
                       anchor="w", justify="left").pack(fill="x")

    # 字重容差
    delta_frame = tk.Frame(body)
    delta_frame.pack(fill="x", pady=4)
    tk.Label(delta_frame, text=t("settings.weightDelta"), anchor="w").pack(side="left")
    delta_var = tk.StringVar(value=str(cfg.get("weightDelta") or 50))
    ttk.Combobox(delta_frame, textvariable=delta_var, values=("50", "100", "200"),
                 width=6, state="readonly").pack(side="right")

    # 勾选项
    checks = tk.Frame(body)
    checks.pack(fill="x", pady=6)
    ask_green_var = tk.BooleanVar(value=bool(cfg.get("askGreen")))
    session_var = tk.BooleanVar(value=bool(cfg.get("sessionRevert")))
    red_var = tk.BooleanVar(value=bool(cfg.get("redPreselect")))
    watch_var = tk.BooleanVar(value=bool(cfg.get("watchEnabled")))
    for text_key, var in (("settings.askGreen", ask_green_var),
                          ("settings.sessionRevert", session_var),
                          ("settings.redPreselect", red_var),
                          ("settings.watchEnabled", watch_var)):
        tk.Checkbutton(checks, text=t(text_key), variable=var, anchor="w").pack(fill="x")

    # 预检目录
    dir_frame = tk.LabelFrame(body, text=t("settings.watchDirs"), padx=10, pady=8)
    dir_frame.pack(fill="both", expand=True, pady=(6, 0))
    listbox = tk.Listbox(dir_frame, height=4, selectmode="extended")
    listbox.pack(side="left", fill="both", expand=True)
    for path in cfg.get("watchDirs") or ():
        listbox.insert("end", path)

    side = tk.Frame(dir_frame)
    side.pack(side="right", fill="y", padx=(8, 0))

    def add_dir():
        if listbox.size() >= config.MAX_WATCH_DIRS:
            messagebox.showinfo(t("settings.title"),
                                t("settings.dirLimit", n=config.MAX_WATCH_DIRS))
            return
        chosen = filedialog.askdirectory(title=t("settings.addDir"))
        if chosen and chosen not in listbox.get(0, "end"):
            listbox.insert("end", chosen)

    def remove_dir():
        for index in reversed(listbox.curselection()):
            listbox.delete(index)

    tk.Button(side, text=t("settings.addDir"), command=add_dir, width=12).pack(pady=2)
    tk.Button(side, text=t("settings.removeDir"), command=remove_dir, width=12).pack(pady=2)

    # 底部
    footer = tk.Frame(root, padx=14, pady=10)
    footer.pack(fill="x")

    def do_save():
        patch = {
            "policy": policy_var.get(),
            "weightDelta": int(delta_var.get() or 50),
            "askGreen": bool(ask_green_var.get()),
            "sessionRevert": bool(session_var.get()),
            "redPreselect": bool(red_var.get()),
            "watchEnabled": bool(watch_var.get()),
            "watchDirs": list(listbox.get(0, "end")),
        }
        config.save(patch)
        set_locale(config.load(force=True).get("locale"))
        messagebox.showinfo(t("settings.title"), t("settings.saved"))
        log(f"设置已保存：policy={patch['policy']} delta={patch['weightDelta']} "
            f"dirs={len(patch['watchDirs'])}")

    tk.Button(footer, text=t("settings.close"), width=10, command=root.destroy).pack(side="right", padx=4)
    tk.Button(footer, text=t("settings.save"), width=10, command=do_save,
              bg="#2563EB", fg="white").pack(side="right", padx=4)
    tk.Label(footer, text=t("settings.gateHint"), fg="#666", anchor="w",
             wraplength=520, justify="left").pack(side="left")

    root.after(150, refresh_perm)
    root.lift()
    root.mainloop()
