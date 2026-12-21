"""没有 tkinter 时的降级界面（WinForms / 记事本）。

规范明确要求「没有图形库的运行时要有降级路径」——精简版 Python 就缺 tkinter。
这里的取舍是**不去硬画一个功能残缺的表格**，而是：
1. 把清单写成文本文件并打开，用户要复制/对照都方便；
2. 用消息框把结论和权限问题说清楚；
3. 绿色那批（本来就不需要确认的）照常静默启用。

这样降级后功能仍然「能做对的事」，只是交互从点选退化成看文本。
"""

from __future__ import annotations

import os
import tempfile

import config
from locales import t
from sources.win import run_powershell

REPORT_PATH = os.path.join(config.PLUGIN_DIR, "last-report.txt")


def _ps_quote(path: str) -> str:
    """PowerShell 单引号字符串：反斜杠是字面量，只有单引号要写成两个。"""
    return path.replace("'", "''")


def _run_with_payload(script: str, payload: str, timeout: float = 90) -> str:
    """把要显示的文本写临时文件再交给 PowerShell，避免引号/换行/中文被转义搞坏。"""
    handle, path = tempfile.mkstemp(prefix="fmsniff-", suffix=".txt")
    os.close(handle)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(payload)
        return run_powershell(script.replace("__TEXT__", _ps_quote(path)),
                              timeout=timeout, sta=True)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


_MSG_SCRIPT = r"""
Add-Type -AssemblyName System.Windows.Forms | Out-Null
$text = [IO.File]::ReadAllText('__TEXT__', [Text.Encoding]::UTF8)
[void][System.Windows.Forms.MessageBox]::Show($text, '字体嗅探', 'OK', 'Information')
"""

_CONFIRM_SCRIPT = r"""
Add-Type -AssemblyName System.Windows.Forms | Out-Null
$text = [IO.File]::ReadAllText('__TEXT__', [Text.Encoding]::UTF8)
$r = [System.Windows.Forms.MessageBox]::Show($text, '字体嗅探', 'YesNo', 'Warning')
if ($r -eq 'Yes') { 'yes' } else { 'no' }
"""


def message(text: str, timeout: float = 90) -> None:
    try:
        _run_with_payload(_MSG_SCRIPT, text, timeout=timeout)
    except Exception:
        pass


def confirm(text: str, timeout: float = 120) -> bool:
    try:
        return _run_with_payload(_CONFIRM_SCRIPT, text, timeout=timeout).strip().lower() == "yes"
    except Exception:
        return False


def write_report(text: str) -> str:
    try:
        with open(REPORT_PATH, "w", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        return ""
    return REPORT_PATH


def open_file(path: str) -> None:
    if not path or not os.path.isfile(path):
        return
    script = (
        "Add-Type -AssemblyName System.Windows.Forms | Out-Null\n"
        f"Start-Process notepad.exe -ArgumentList '{path.replace(chr(39), chr(39) * 2)}'\n"
    )
    try:
        run_powershell(script, timeout=15, sta=True)
    except Exception:
        pass


def _dialog_script(kind: str, out_path: str) -> str:
    if kind == "folder":
        body = """
Add-Type -AssemblyName System.Windows.Forms | Out-Null
$dlg = New-Object System.Windows.Forms.FolderBrowserDialog
$dlg.Description = '选择要预检的文件夹'
if ($dlg.ShowDialog() -eq 'OK') { $res = $dlg.SelectedPath } else { $res = '' }
"""
    else:
        body = """
Add-Type -AssemblyName System.Windows.Forms | Out-Null
$dlg = New-Object System.Windows.Forms.OpenFileDialog
$dlg.Multiselect = $true
$dlg.Title = '选择要预检的设计文件'
$dlg.Filter = '设计文档|*.cdr;*.cdt;*.ai;*.psd;*.psb;*.pdf;*.eps;*.idml;*.docx;*.pptx;*.svg|所有文件|*.*'
if ($dlg.ShowDialog() -eq 'OK') { $res = ($dlg.FileNames -join "`n") } else { $res = '' }
"""
    return (
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n"
        + body
        + f"\n[IO.File]::WriteAllText('{out_path}', $res, (New-Object Text.UTF8Encoding $false))\n"
    )


def choose(kind: str = "files") -> list:
    out_path = os.path.join(tempfile.gettempdir(), f"fmsniff-pick-{os.getpid()}.txt")
    try:
        run_powershell(_dialog_script(kind, _ps_quote(out_path)),
                       timeout=180, sta=True)
        if not os.path.isfile(out_path):
            return []
        with open(out_path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read().strip()
        if not text:
            return []
        return [line.strip() for line in text.splitlines() if line.strip()]
    except Exception:
        return []
    finally:
        try:
            os.remove(out_path)
        except OSError:
            pass


def degraded_panel(result) -> str:
    """降级结果面板：写报告 + 消息框。返回报告路径（可能为空）。"""
    from ui import pair

    lines = []
    for doc in result.docs:
        lines.append(f"== {doc.info.title}  ({doc.info.source}) ==")
        for need in result.needs_of(doc.info.id):
            left, right = pair.render_pair(need)
            lines.append(f"  [{pair.tag_of(need):6}] {left}  ->  {right}   {pair.render_diff(need)}")
        lines.append("")
    if not result.needs:
        lines.append(t("win.noNeeds"))

    text = "\n".join(lines)
    path = write_report(text)
    message(t("ps.degradedPanel", path=path or "（写文件失败）"))
    if path:
        open_file(path)
    return path


def degraded_settings(cfg: dict) -> None:
    path = os.path.join(config.PLUGIN_DIR, "config.json")
    message(t("ps.degradedSettings", path=path))
    open_file(path)
