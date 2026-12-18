"""Photoshop / Illustrator 采集：生成临时只读 .jsx → 执行 → 读回 JSON。

**只读脚本，脚本里没有任何字体赋值**（查一下 ``.font =`` 就能确认）。
Illustrator 的 COM 有 ``DoJavaScriptFile``；Photoshop 没有（POC-① 的结论），
所以按 ``DoJavaScriptFile → DoJavaScript(code) → DoJavaScript(code, [])``
的顺序试，哪一步成功就用哪一步；全失败就抛错，由上层提示「PS 巡检不可用」。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time

from fonts.normalize import split
from model import EXACT, CollectedDoc, DocInfo, DocSide
from sources import winui
from sources.win import WinError_, process_running, run_powershell

TIMEOUT = 30

ILLUSTRATOR = "illustrator"
PHOTOSHOP = "photoshop"

_PROGID = {ILLUSTRATOR: "Illustrator.Application", PHOTOSHOP: "Photoshop.Application"}
_EXE = {ILLUSTRATOR: "Illustrator", PHOTOSHOP: "Photoshop"}

# ExtendScript 没有内置 JSON 对象（Photoshop 实测报「JSON 未定义」），自己写一个够用的
# 序列化：结果只有字符串 / 数字 / 布尔 / 数组 / 对象，转义这几个字符就够。
_JS_ENCODE = r"""
function enc(v) {
  if (v === null || v === undefined) { return "null"; }
  var t = typeof v;
  if (t === "string") {
    return '"' + v.replace(/\\/g, "\\\\").replace(/"/g, '\\"')
      .replace(/\r/g, "\\r").replace(/\n/g, "\\n").replace(/\t/g, "\\t")
      .replace(/[\x00-\x1f]/g, " ") + '"';
  }
  if (t === "number") { return isFinite(v) ? String(v) : "null"; }
  if (t === "boolean") { return v ? "true" : "false"; }
  if (v instanceof Array) {
    var a = [];
    for (var i = 0; i < v.length; i++) { a.push(enc(v[i])); }
    return "[" + a.join(",") + "]";
  }
  var p = [];
  for (var k in v) { if (v.hasOwnProperty(k)) { p.push(enc(k) + ":" + enc(v[k])); } }
  return "{" + p.join(",") + "}";
}
"""

_JSX_ILLUSTRATOR = r"""
var res = { doc: "", path: "", fonts: [], error: "" };
try {
  var d = app.activeDocument;
  res.doc = d.name;
  try { res.path = d.fullName.fsName; } catch (e1) { res.path = ""; }
  var counter = {};
  walk(d.pageItems);
  for (var k in counter) { res.fonts.push({ raw: k, count: counter[k] }); }
} catch (e) { res.error = String(e); }
writeOut(res);

function walk(items) {
  for (var i = 0; i < items.length; i++) {
    var it = items[i];
    try {
      if (it.typename === "TextFrame") {
        var attrs = it.textRange.characterAttributes;
        var f = attrs.textFont;
        if (f && f.name) { counter[f.name] = (counter[f.name] || 0) + 1; }
      } else if (it.typename === "GroupItem") {
        walk(it.pageItems);
      }
    } catch (e2) {}
  }
}

function writeOut(obj) {
  var fh = new File("__OUT__");
  fh.encoding = "UTF-8";
  if (fh.open("w")) { fh.write(enc(obj)); fh.close(); }
}
"""

_JSX_PHOTOSHOP = r"""
var res = { doc: "", path: "", fonts: [], error: "" };
var counter = {};
try {
  var d = app.activeDocument;
  res.doc = d.name;
  try { res.path = d.fullName.fsName; } catch (e1) { res.path = ""; }
  walk(d.layers);
  for (var k in counter) { res.fonts.push({ raw: k, count: counter[k] }); }
} catch (e) { res.error = String(e); }
writeOut(res);

function walk(layers) {
  for (var i = 0; i < layers.length; i++) {
    var l = layers[i];
    try {
      if (l.typename === "LayerSet") { walk(l.layers); }
      else if (l.kind === LayerKind.TEXT) {
        var t = l.textItem;
        var f = t.font;
        if (f) { counter[f] = (counter[f] || 0) + 1; }
      }
    } catch (e2) {}
  }
}

function writeOut(obj) {
  var fh = new File("__OUT__");
  fh.encoding = "UTF-8";
  if (fh.open("w")) { fh.write(enc(obj)); fh.close(); }
}
"""

_JSX = {ILLUSTRATOR: _JSX_ILLUSTRATOR, PHOTOSHOP: _JSX_PHOTOSHOP}


def _js_escape(path: str) -> str:
    return path.replace("\\", "/").replace('"', '\\"')


def _ps_quote(path: str) -> str:
    return path.replace("'", "''")


def _wrapper(app: str, jsx_path: str) -> str:
    progid = _PROGID[app]
    jsx_win = _ps_quote(jsx_path)
    return f"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
try {{
  $appObj = New-Object -ComObject '{progid}'
  $mode = ''
  try {{
    $appObj.DoJavaScriptFile('{jsx_win}')
    $mode = 'file'
  }} catch {{
    $code = [IO.File]::ReadAllText('{jsx_win}', [Text.Encoding]::UTF8)
    try {{
      $appObj.DoJavaScript($code) | Out-Null
      $mode = 'code'
    }} catch {{
      $appObj.DoJavaScript($code, @()) | Out-Null
      $mode = 'code-args'
    }}
  }}
  [Console]::Out.Write($mode)
}} catch {{
  [Console]::Error.Write($_.Exception.Message)
  exit 2
}}
"""


def available(app: str) -> bool:
    """软件在运行才算可用——不在运行就直接返回 false，绝不去拉起它。"""
    exe = _EXE.get(app)
    return bool(exe) and process_running(exe)


def collect(app: str, report: dict | None = None) -> list:
    """采集当前打开的文档字体清单。返回空列表表示「没有可用文档」。

    ``report["reason"]`` 回传空结果的原因（``not-running`` / ``no-doc`` /
    ``no-fonts`` / ``com-error`` / ``ok``），供界面把话说准。
    """
    if report is None:
        report = {}
    report.setdefault("app", app)
    if app not in _JSX:
        report["reason"] = "unsupported"
        return []
    if not available(app):
        report["reason"] = "not-running"
        return []

    workdir = tempfile.mkdtemp(prefix="fmsniff-")
    jsx_path = os.path.join(workdir, "sniff.jsx")
    out_path = os.path.join(workdir, "sniff.json")
    try:
        source = (_JS_ENCODE + _JSX[app]).replace("__OUT__", _js_escape(out_path))
        with open(jsx_path, "w", encoding="utf-8") as fh:
            fh.write(source)
        try:
            run_powershell(_wrapper(app, jsx_path), timeout=TIMEOUT)
        except TimeoutError:
            raise
        except WinError_ as exc:
            raise RuntimeError(f"{app} 执行脚本失败：{exc}") from None

        if not os.path.isfile(out_path):
            raise RuntimeError(f"{app} 没有写出结果文件（脚本可能被安全提示拦住了）")
        with open(out_path, "r", encoding="utf-8-sig", errors="replace") as fh:
            payload = json.load(fh)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    if payload.get("error"):
        raise RuntimeError(f"{app}：{payload['error']}")

    name = str(payload.get("doc") or "").strip()
    if not name:
        # PS / AI 也会在打开缺字体文档时弹模态框，这时脚本读到的是空文档。
        # 不解释清楚的话，用户会以为插件根本没连上软件。
        info = winui.probe(app)
        dialogs = info.get("dialogs") or []
        report["instances"] = int(info.get("instances") or 0)
        if dialogs:
            report["reason"] = "modal"
            report["dialog"] = dialogs[0]
        elif report["instances"] > 1:
            report["reason"] = "multi"
        else:
            report["reason"] = "no-doc"
        return []

    path = str(payload.get("path") or "").strip()
    fonts = []
    for item in payload.get("fonts") or ():
        raw = str(item.get("raw") or "").strip()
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
            usage=(("doc", max(1, int(item.get("count") or 1))),),
            source="adobe",
            confidence=EXACT,
        ))
    if not fonts:
        report["reason"] = "no-fonts"
        return []

    key = os.path.normcase(path) if path else name
    info = DocInfo(
        id=f"adobe:{app}|{key}",
        path=path,
        title=name,
        app=app,
        app_version="",
        source="adobe",
        confidence=EXACT,
        captured_at=int(time.time()),
        truncated=False,
        fonts_hash="",
    )
    report["docs"] = [CollectedDoc(info=info, fonts=tuple(fonts))]
    report["reason"] = "ok"
    return report["docs"]


def supported_apps() -> list:
    return [ILLUSTRATOR, PHOTOSHOP]
