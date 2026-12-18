"""CorelDRAW 采集：PowerShell COM 遍历 Pages → Shapes（递归限深 8 层），只读。

硬约束（写错任何一条都会让用户的 CDR 卡死或残留锁）：
- **只读**：只取 ``Shape.Text.Story.Font``，脚本里没有任何字体赋值；
- 递归限深 8 层（CDR 的群组可以嵌很深）；
- 超时见 :data:`TIMEOUT`；超时后杀掉整棵进程树；
- ``finally`` 里 ``ReleaseComObject``，不释放会锁住 CDR；
- 脚本用 ``-EncodedCommand`` 传，中文路径与引号不会被控制台编码搞坏。

性能（真机实测，1 页 / 748 形状 / 143 个美术文本，CDR 2024）：

============================  ==========  ====================================
写法                          耗时        备注
============================  ==========  ====================================
``foreach ($s in $shapes)``   77.8s       只统计形状数，还没读字体
索引 ``$shapes[$i]`` + 过滤    58.8s       读完 143 个文本、拿到 9 种字体
C# 反射（dynamic）            39.7s       只扫了 169 个，换算下来更慢
``FindShapes(6)``             —           恒返回 0，这个版本的过滤不可用
``Document.TextStories``      —           恒返回 0（美术文本不在里面）
``ShapeRange.Type``           —           null，没有批量属性
============================  ==========  ====================================

所以：**瓶颈在 CDR 服务端，换语言没用**。能省的只有调用次数——
索引循环代替枚举器、只对文本形状读 Font、只对群组递归、``-STA``。
即便如此，大文档仍要几十秒，因此：

- 超时放宽到 180 秒（60 秒时那个 748 形状的文档必失败）；
- 形状数上限 :data:`MAX_SHAPES`，超了就截断并置 ``truncated``，让界面能说清
  「只读了一部分」，而不是假装扫完了。
"""

from __future__ import annotations

import json
import os
import re
import time

from fonts.normalize import split
from model import EXACT, CollectedDoc, DocInfo, DocSide
from proto import log
from sources import winui
from sources.win import process_running, run_powershell

TIMEOUT = 180
MAX_DEPTH = 8
MAX_SHAPES = 3000          # 约 3000 × 80ms ≈ 4 分钟，再大就别等了
EXE = "CorelDRW"

_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$res = @{ doc = ''; path = ''; fonts = @(); error = ''; truncated = $false; shapes = 0 }
$script:fonts = @{}
$script:seen = 0
$script:stop = $false
$app = $null
try {
  $app = New-Object -ComObject CorelDRAW.Application
  $docs = $app.Documents
  if ($docs.Count -eq 0) {
    $res.error = 'no-document'
  } else {
    $doc = $app.ActiveDocument
    $res.doc = [string]$doc.Name
    try { $res.path = [string]$doc.FilePath } catch {}

    function Walk-Shapes {
      param($shapes, $depth)
      if ($script:stop -or $depth -gt __MAX_DEPTH__) { return }
      $n = 0
      try { $n = [int]$shapes.Count } catch { return }
      for ($i = 1; $i -le $n; $i++) {
        if ($script:seen -ge __MAX_SHAPES__) { $script:stop = $true; return }
        $s = $null
        try { $s = $shapes[$i] } catch { continue }
        if ($null -eq $s) { continue }
        $script:seen++
        $t = -1
        try { $t = [int]$s.Type } catch { continue }
        if ($t -eq 6) {
          try {
            $f = [string]$s.Text.Story.Font
            if ($f) { $script:fonts[$f] = [int]$script:fonts[$f] + 1 }
          } catch {}
        } elseif ($t -eq 7) {
          try { $sub = $s.Shapes; if ($null -ne $sub -and $sub.Count -gt 0) { Walk-Shapes $sub ($depth + 1) } } catch {}
        }
      }
    }

    $pn = [int]$doc.Pages.Count
    for ($p = 1; $p -le $pn; $p++) {
      if ($script:stop) { break }
      try { Walk-Shapes $doc.Pages[$p].Shapes 0 } catch {}
    }
    $res.truncated = [bool]$script:stop
    $res.shapes = [int]$script:seen
  }
} catch {
  $res.error = $_.Exception.Message
} finally {
  if ($null -ne $app) {
    try { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($app) } catch {}
  }
}
$list = @()
foreach ($k in $script:fonts.Keys) { $list += @{ raw = [string]$k; count = [int]$script:fonts[$k] } }
$res.fonts = $list
$res | ConvertTo-Json -Depth 6 -Compress | Write-Output
"""


def available() -> bool:
    return process_running(EXE)


# ── 只看窗口，不碰 COM ─────────────────────────────────────────────────
#
# 实测（CorelDRAW 2022 / 24.0.0.301）：它自己弹着「替代缺失字体」模态框时，
# 任何 COM 调用（New-Object -ComObject CorelDRAW.Application / Documents.Count）
# 都会把它弄崩（CrlPlatform.dll 0xc000041d / 0xc0000005），已复现 4 次。
# 所以下面这些函数只用 user32 读窗口标题/对话框文本，一个 COM 都不碰：
# - window_state()：当前是哪个 .cdr（主窗口标题里带完整路径）、有没有模态框；
# - dialog_missing_fonts()：把「替代缺失字体」框里的缺失字体清单读出来。


def title_path(window_title: str) -> str:
    """从 CorelDRAW 主窗口标题里取当前文档的磁盘路径；取不到返回空串。

    标题形如 ``CorelDRAW - E:\\work\\a.cdr``（未保存时末尾带 ``*``）；
    有些版本写成 ``CorelDRAW 2022 - [a.cdr]``。只有路径真实存在才算数，
    这样未保存的新文档、只有文件名的标题都会返回空串，由调用方退回 COM。
    """
    text = (window_title or "").strip()
    text = re.sub(r"\s*\*+$", "", text).strip()
    if " - " not in text:
        return ""
    rest = text.split(" - ", 1)[1].strip().strip('"')
    if rest.startswith("[") and rest.endswith("]"):
        rest = rest[1:-1].strip()
    try:
        if rest and os.path.isfile(rest) and rest.lower().endswith((".cdr", ".cdt")):
            return rest
    except OSError:
        pass
    return ""


def window_state() -> dict:
    """只看窗口（零 COM）：``{instances, dialog, title, path, foreground}``。"""
    info = winui.probe("coreldraw")
    dialogs = info.get("dialogs") or []
    titles = info.get("docTitles") or []
    pids = info.get("pids") or []
    # 多个实例时优先挑标题里带真实磁盘路径的那个（有的实例标题只写文件名）
    title = ""
    for candidate in titles:
        if title_path(candidate):
            title = candidate
            break
    if not title and titles:
        title = titles[0]
    fg_pid = winui.foreground_pid()
    # 可能同时挂着好几个框（例如「打开绘图」+「替代缺失字体」+ 标题就叫 CorelDRAW 的
    # 忙碌框）：优先选真正要处理的字体框，其次其它有信息量的框，忙碌框排最后
    picked = ""
    if dialogs:
        picked = min(dialogs, key=_dialog_priority)
    return {
        "instances": int(info.get("instances") or 0),
        "dialog": picked,
        "title": title,
        "path": title_path(title),
        "foreground": bool(fg_pid) and fg_pid in pids,
    }


# 标题像「缺字体」框的关键词：多个对话框同时在时优先处理它
_FONT_DIALOG_WORDS = ("缺失字体", "缺字体", "替代字体", "字体替换", "substitut",
                      "missing font", "font")


def _dialog_priority(title: str) -> int:
    low = (title or "").lower()
    if any(word in low for word in _FONT_DIALOG_WORDS):
        return 0
    if low.startswith("coreldraw"):      # 载入时的忙碌框 / 通用提示框
        return 2
    return 1


def is_foreground() -> bool:
    """前台窗口是不是 CorelDRAW（只看类名，零 COM）。

    主程序的「活跃软件」偶尔滞后，或刚被结果面板（浏览器）抢走焦点时会是空；
    这时只要前台确实是 CorelDRAW，轮询仍应照常工作。
    """
    try:
        return bool(window_state().get("foreground"))
    except Exception:
        return False


def clean_dialog_font(raw: str) -> str:
    """把对话框里的字体显示名还原成字体名。

    CorelDRAW 的列表里写成 ``Hiragino Sans GB W3-亮体 (Type1) (西方)``：
    末尾括号里是类型/文字系统/版本，``-亮体`` 是中文界面给样式名加的尾巴。
    """
    text = (raw or "").strip()
    while True:
        trimmed = re.sub(r"\s*\([^()]*\)\s*$", "", text)
        if trimmed == text:
            break
        text = trimmed
    match = re.match(r"^(.*\S)-([\u4e00-\u9fff]{1,6})$", text)
    if match:
        text = match.group(1).strip()
    return text.strip()


def dialog_missing_fonts(dialog: str = "") -> list[dict]:
    """读「替代缺失字体」框里的清单：``[{"missing": 缺失字体, "substitute": 替代字体}]``。

    读不到（框不在 / 列表是空的 / 跨进程读失败）一律返回 ``[]``。
    """
    rows = winui.listview_rows(dialog or "替代缺失字体")
    out: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        if not row or not str(row[0]).strip():
            continue
        missing = clean_dialog_font(str(row[0]))
        if not missing or missing.lower() in seen:
            continue
        seen.add(missing.lower())
        substitute = clean_dialog_font(str(row[1])) if len(row) > 1 else ""
        out.append({"missing": missing, "substitute": substitute})
    return out


_KEY_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$app = $null
try {
  $app = New-Object -ComObject CorelDRAW.Application
  if ($app.Documents.Count -eq 0) { '{"name":""}' }
  else {
    $d = $app.ActiveDocument
    @{ name = [string]$d.Name; path = [string]$d.FilePath } | ConvertTo-Json -Compress
  }
} catch { '{"name":""}' }
finally {
  if ($null -ne $app) { try { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($app) } catch {} }
}
"""


def active_doc_key() -> str:
    """**轻量**探测当前文档身份，只为回答「还是不是刚才那份」。

    完整扫描要 80 秒（2542 个对象），而这个只读 ``Name`` / ``FilePath``，
    实测 1–2 秒。后台轮询靠它避免对同一份文档反复做全量遍历——
    否则 COM 会被插件长期占着，用户会觉得 CorelDRAW 卡住。
    探测失败一律返回空串，交给调用方按时间兜底，绝不抛异常。
    """
    # 模态框开着时绝不能碰 COM（实测会把 CorelDRAW 2022 弄崩）
    if winui.blocking_dialog("coreldraw"):
        return ""
    if not available():
        return ""
    try:
        text = run_powershell(_KEY_SCRIPT, timeout=20, sta=True)
    except Exception:
        return ""
    start = text.find("{")
    if start < 0:
        return ""
    try:
        payload = json.loads(text[start:])
    except ValueError:
        return ""
    name = str(payload.get("name") or "").strip()
    if not name:
        return ""
    path = str(payload.get("path") or "").strip()
    return f"corel|{(path or name).lower()}"


def collect(report: dict | None = None) -> list:
    """采集当前活动文档的字体清单。``[]`` 表示没有可用文档。

    ``report["reason"]`` 回传**为什么**是空的，界面上才能说准：
    ``not-running``（进程没开）/ ``no-doc``（开着但没文档）/ ``modal``
    （CorelDRAW 自己弹着对话框，文档还没打开）/ ``multi``（开着多个实例，
    接到空的那个）/ ``com-error``（COM 被占用或报错）/ ``no-fonts``（文档里没有文字）。

    **失败重试一次**：两个进程同时驱动 CorelDRAW 时，后到的那个会拿到
    ``Documents.Count = 0``——看起来像"没有文档"，其实是 COM 被前一个占着。
    这种空结果是秒回的（实测约 3 秒），重试一次几乎不花时间，却能救回大半。
    """
    if report is None:
        report = {}
    reason = _collect_once(report)
    if reason in ("no-doc", "com-error", "no-fonts"):
        log(f"CDR 采集得到空结果（{reason}），1.2 秒后重试一次")
        time.sleep(1.2)
        retry: dict = {}
        again = _collect_once(retry)
        if again == "ok":
            report.update(retry)
            return report.pop("docs", [])   # 重试成功，以重试结果为准
        report["reason"] = again
    return report.pop("docs", [])


def _no_doc_reason(report: dict) -> str:
    """读不到文档时，把两种完全不同的原因分开说。

    真机踩到的两种：
    1. CorelDRAW 自己弹着「替代缺失字体」模态框——在这种框点掉之前文档不算打开，
       自动化一律返回 0 个文档。用户看着文档就在屏幕上，插件却说他没开文档。
    2. 同时开着两个 CorelDRAW 进程，自动化接到了没有文档的那个。
    两种都由 :mod:`sources.winui` 枚举窗口判断，判断不出来就老实报 ``no-doc``。
    """
    info = winui.probe("coreldraw")
    report["instances"] = int(info.get("instances") or 0)
    dialogs = info.get("dialogs") or []
    if dialogs:
        report["reason"] = "modal"
        report["dialog"] = dialogs[0]
        return "modal"
    if report["instances"] > 1:
        report["reason"] = "multi"
        return "multi"
    report["reason"] = "no-doc"
    return "no-doc"


def _collect_once(report: dict) -> str:
    """跑一次采集，把文档写进 ``report["docs"]``，返回结果码。"""
    report.setdefault("app", "coreldraw")
    if not available():
        report["reason"] = "not-running"
        return "not-running"
    # 关键：CorelDRAW 自己弹着模态框（最常见是「替代缺失字体」）时，绝不能去驱动 COM。
    # 实测（CorelDRAW 2022 24.0.0.301）它会直接崩在 CrlPlatform.dll，连已打开的文档一起丢。
    # 先只看窗口：有框就报 modal 并立刻返回，一个 COM 调用都不发。
    dialog = winui.blocking_dialog("coreldraw")
    if dialog:
        info = winui.probe("coreldraw")
        report["instances"] = int(info.get("instances") or 0)
        report["reason"] = "modal"
        report["dialog"] = dialog
        return "modal"
    script = (_SCRIPT
              .replace("__MAX_DEPTH__", str(MAX_DEPTH))
              .replace("__MAX_SHAPES__", str(MAX_SHAPES)))
    try:
        text = run_powershell(script, timeout=TIMEOUT, sta=True)
    except TimeoutError:
        report["reason"] = "com-error"
        raise
    if not text:
        report["reason"] = "com-error"
        raise RuntimeError("CorelDRAW 采集没有输出（可能被安全软件拦住了）")
    # ConvertTo-Json 可能给出数组或单个对象
    start = text.find("{")
    if start < 0:
        report["reason"] = "com-error"
        raise RuntimeError("CorelDRAW 采集输出不是 JSON")
    payload = json.loads(text[start:])

    if payload.get("error") == "no-document":
        return _no_doc_reason(report)
    if payload.get("error"):
        report["reason"] = "com-error"
        raise RuntimeError(f"CorelDRAW：{payload['error']}")

    name = str(payload.get("doc") or "").strip()
    if not name:
        return _no_doc_reason(report)
    path = str(payload.get("path") or "").strip()
    truncated = bool(payload.get("truncated"))
    shapes = int(payload.get("shapes") or 0)

    raw_fonts = payload.get("fonts") or []
    if isinstance(raw_fonts, dict):
        raw_fonts = [raw_fonts]

    fonts = []
    for item in raw_fonts:
        raw = str((item or {}).get("raw") or "").strip()
        if not raw:
            continue
        parts = split(raw)
        fonts.append(DocSide(
            raw=raw,
            family_key=parts.family_key,
            style_key=parts.style_key,
            weight=parts.weight,
            italic=parts.italic,
            width=parts.width,
            usage=(("doc", max(1, int((item or {}).get("count") or 1))),),
            source="corel",
            confidence=EXACT,
        ))

    log(f"CDR 扫描 {shapes} 个对象 → {len(fonts)} 种字体"
        + (f"（超过 {MAX_SHAPES} 个对象，已截断）" if truncated else ""))
    if not fonts:
        report["reason"] = "no-fonts"
        return "no-fonts"

    key = path or name
    info = DocInfo(
        id=f"corel|{key.lower()}",
        path=path,
        title=name,
        app="coreldraw",
        app_version="",
        source="corel",
        confidence=EXACT,
        captured_at=int(time.time()),
        truncated=truncated,
        fonts_hash="",
    )
    report["docs"] = [CollectedDoc(info=info, fonts=tuple(fonts))]
    report["reason"] = "ok"
    return "ok"
