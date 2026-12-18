"""设置面板（本地回环页）。没有 tkinter 时的正路。

以前这条路上只弹一句「当前 Python 运行时没有 tkinter，请直接编辑 config.json」——
等于把设置项废掉：用户不知道 JSON 该怎么改，改错了插件还会静默回落默认值。
现在和结果面板共用同一个回环服务（:mod:`ui.web_server`），页面上能改
策略、字重容差、四个开关、预检目录和界面语言，保存直接写 ``config.json``，
校验仍然由 :func:`config.save` 统一负责（页面不自己造一份规则）。

页面里的每个 `{...}` 值都过 ``html.escape``；``watchDirs`` 这类会拼进 DOM 的
数据用 ``json.dumps`` 传，不手写字符串模板。
"""

from __future__ import annotations

import html
import json
import os

import config
import selfcheck
from locales import set_locale, t
from proto import log, toast
from ui import ps_ui, web_server, window

LOCALES = (("auto", "跟随系统 / System"), ("zh-CN", "简体中文"), ("en", "English"))
LOCALE_CODES = tuple(code for code, _label in LOCALES)
PAGE_PATH = "/settings"


def _esc(value) -> str:
    return html.escape(str(value), quote=True)


# ── 渲染 ──────────────────────────────────────────────────────────────

_CSS = """
footer{justify-content:flex-end}
main{padding:14px 20px 6px;max-width:720px}
fieldset{border:1px solid var(--line);border-radius:8px;margin:0 0 12px;padding:10px 14px 12px}
legend{padding:0 6px;font-weight:600;font-size:13px}
label.row{display:block;padding:3px 0;cursor:pointer}
label.row input{margin-right:7px}
.hint{color:var(--dim);font-size:12px;margin:4px 0 0}
code{background:var(--soft);padding:1px 5px;border-radius:4px;font-size:12px}
ul#dirs{list-style:none;margin:6px 0;padding:0}
ul#dirs li{display:flex;gap:8px;align-items:center;padding:3px 0;border-bottom:1px dashed var(--line)}
ul#dirs li span{flex:1;word-break:break-all;font-size:13px}
ul#dirs li button{padding:2px 8px;font-size:12px}
.addrow{display:flex;gap:8px;align-items:center;margin-top:6px;flex-wrap:wrap}
.addrow input{flex:1 1 260px;font:inherit;font-size:13px;padding:5px 8px;
  border:1px solid var(--line);border-radius:6px}
#permLine{font-size:13px}
"""

_JS = r"""
const K = __TOKEN__;
const MSG = __MSG__;
const MAX_DIRS = __MAX_DIRS__;
const $ = (id) => document.getElementById(id);
const hint = (text, kind) => { const el = $('hint'); el.textContent = text || '';
  el.className = kind || ''; };

async function post(path, body) {
  const res = await fetch(path + '?k=' + encodeURIComponent(K), {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body || {}),
  });
  try { return await res.json(); } catch (e) { return {ok: false, error: 'HTTP ' + res.status}; }
}

function dirRows() { return Array.from(document.querySelectorAll('#dirs li span'))
  .map((el) => el.textContent); }

function addDir(path) {
  if (!path) return;
  if (dirRows().includes(path)) { hint(MSG.dup, 'bad'); return; }
  if (dirRows().length >= MAX_DIRS) { hint(MSG.limit, 'bad'); return; }
  const li = document.createElement('li');
  const span = document.createElement('span');
  span.textContent = path;
  const btn = document.createElement('button');
  btn.textContent = MSG.remove;
  btn.onclick = () => { li.remove(); hint(''); };
  li.appendChild(span); li.appendChild(btn);
  $('dirs').appendChild(li);
}

$('addDir').onclick = () => {
  const box = $('newDir');
  const path = (box.value || '').trim();
  if (!path) { hint(MSG.needPath, 'bad'); box.focus(); return; }
  addDir(path);
  box.value = '';
};

$('browse').onclick = async () => {
  // 系统文件夹选择框要等用户点，期间别让页面看起来卡死
  hint(MSG.pickBusy);
  const r = await post('/api/pick', {});
  if (!r.ok) { hint(r.error || '', r.error ? 'bad' : ''); return; }
  hint('');
  addDir(r.path);
};

$('permBtn').onclick = async () => {
  $('permBtn').disabled = true;
  $('permLine').textContent = MSG.busy;
  const r = await post('/api/perm', {});
  $('permLine').textContent = r.text || r.error || '';
  $('permLine').style.color = r.ok ? 'var(--green)' : 'var(--red)';
  $('permBtn').disabled = false;
};

$('close').onclick = () => {
  window.close();
  document.body.innerHTML = '<p class="empty">' + MSG.closed + '</p>';
};

$('save').onclick = async () => {
  const box = (name) => document.querySelector('input[name=' + name + ']:checked');
  const body = {
    policy: (box('policy') || {}).value,
    weightDelta: Number($('delta').value),
    locale: $('locale').value,
    askGreen: $('askGreen').checked,
    sessionRevert: $('sessionRevert').checked,
    redPreselect: $('redPreselect').checked,
    watchEnabled: $('watchEnabled').checked,
    watchDirs: dirRows(),
  };
  hint(MSG.busy);
  const r = await post('/api/save', body);
  if (!r.ok) { hint(r.error || 'failed', 'bad'); return; }
  hint(r.text || MSG.saved, 'good');
  setTimeout(() => location.reload(), 700);
};
"""


def render_page(cfg: dict) -> str:
    policy_rows = "".join(
        f'<label class="row"><input type="radio" name="policy" value="{_esc(value)}"'
        f'{" checked" if (cfg.get("policy") or "ask") == value else ""}>'
        f'{_esc(t(key))}</label>'
        for value, key in (("ask", "settings.ask"), ("auto", "settings.auto"),
                           ("off", "settings.off")))

    delta_options = "".join(
        f'<option value="{value}"{" selected" if int(cfg.get("weightDelta") or 50) == value else ""}>'
        f'{value}</option>' for value in config.WEIGHT_DELTA_CHOICES)

    locale_options = "".join(
        f'<option value="{_esc(code)}"'
        f'{" selected" if (cfg.get("locale") or "auto") == code else ""}>{_esc(label)}</option>'
        for code, label in LOCALES)

    def check(key: str, label_key: str) -> str:
        return (f'<label class="row"><input type="checkbox" id="{key}"'
                f'{" checked" if cfg.get(key) else ""}>{_esc(t(label_key))}</label>')

    dirs = "".join(
        f'<li><span>{_esc(path)}</span>'
        f'<button type="button" onclick="this.closest(\'li\').remove()">'
        f'{_esc(t("settings.removeDir"))}</button></li>'
        for path in (cfg.get("watchDirs") or ()))

    consts = {
        "K": web_server.STATE.get("token") or "",
        "MAX_DIRS": config.MAX_WATCH_DIRS,
        "MSG": {
            "remove": t("settings.removeDir"),
            "limit": t("settings.dirLimit", n=config.MAX_WATCH_DIRS),
            "dup": t("web.dirDup"),
            "busy": t("web.busy"),
            "pickBusy": t("web.pickBusy"),
            "needPath": t("web.needPath"),
            "saved": t("settings.saved"),
            "closed": t("web.closed"),
        },
    }
    script = (_JS.replace("__TOKEN__", json.dumps(consts["K"]))
              .replace("__MAX_DIRS__", str(config.MAX_WATCH_DIRS))
              .replace("__MSG__", json.dumps(consts["MSG"], ensure_ascii=False)))

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(t('settings.title'))}</title><style>{web_server.BASE_CSS}{_CSS}</style></head>
<body>
<header>
  <h1>{_esc(t('settings.title'))}</h1>
  <p class="meta">{_esc(t('web.configPath'))} <code>{_esc(config.CONFIG_PATH)}</code></p>
</header>
<main>
  <fieldset>
    <legend>{_esc(t('settings.permTitle'))}</legend>
    <p id="permLine" class="hint">{_esc(t('web.permHint'))}</p>
    <button id="permBtn" type="button">{_esc(t('settings.permTitle'))}</button>
  </fieldset>

  <fieldset>
    <legend>{_esc(t('settings.policy'))}</legend>
    {policy_rows}
  </fieldset>

  <fieldset>
    <legend>{_esc(t('settings.weightDelta'))}</legend>
    <select id="delta">{delta_options}</select>
  </fieldset>

  <fieldset>
    <legend>{_esc(t('settings.watchDirs'))}</legend>
    {check('watchEnabled', 'settings.watchEnabled')}
    <ul id="dirs">{dirs}</ul>
    <div class="addrow">
      <input id="newDir" type="text" placeholder="{_esc(t('web.dirPlaceholder'))}">
      <button id="addDir" type="button">{_esc(t('settings.addDir'))}</button>
      <button id="browse" type="button">{_esc(t('web.browse'))}</button>
    </div>
  </fieldset>

  <fieldset>
    <legend>{_esc(t('settings.title'))}</legend>
    {check('askGreen', 'settings.askGreen')}
    {check('sessionRevert', 'settings.sessionRevert')}
    {check('redPreselect', 'settings.redPreselect')}
  </fieldset>

  <fieldset>
    <legend>{_esc(t('settings.locale'))}</legend>
    <select id="locale">{locale_options}</select>
    <p class="hint">{_esc(t('settings.gateHint'))}</p>
  </fieldset>
</main>
<footer>
  <div id="hint"></div>
  <button id="close" type="button">{_esc(t('settings.close'))}</button>
  <button id="save" class="primary" type="button">{_esc(t('settings.save'))}</button>
</footer>
<script>{script}</script>
</body></html>
"""


# ── 服务端动作 ────────────────────────────────────────────────────────

def _patch_from(body: dict) -> tuple[dict, str]:
    """把页面提交的 JSON 变成 ``config.save`` 的补丁；不合法就返回原因。

    页面是唯一入口也不代表可以少校验：同机任何程序都可能带 token 提交。
    不在白名单里的键一律丢掉，目录必须是真实存在的绝对路径。
    """
    patch: dict = {}
    policy = str(body.get("policy") or "")
    if policy in config.POLICIES:
        patch["policy"] = policy
    try:
        delta = int(body.get("weightDelta"))
    except (TypeError, ValueError):
        delta = None
    if delta in config.WEIGHT_DELTA_CHOICES:
        patch["weightDelta"] = delta
    for key in ("askGreen", "watchEnabled", "sessionRevert", "redPreselect"):
        if key in body:
            patch[key] = bool(body[key])
    locale = str(body.get("locale") or "")
    if locale in LOCALE_CODES:
        patch["locale"] = locale

    dirs = body.get("watchDirs")
    if isinstance(dirs, list):
        cleaned: list[str] = []
        for item in dirs:
            if not isinstance(item, str):
                continue
            path = item.strip()
            if not path or path in cleaned:
                continue
            if not os.path.isabs(path) or not os.path.isdir(path):
                return {}, t("web.dirInvalid", path=path)
            cleaned.append(path)
        if len(cleaned) > config.MAX_WATCH_DIRS:
            return {}, t("settings.dirLimit", n=config.MAX_WATCH_DIRS)
        patch["watchDirs"] = cleaned
    if not patch:
        return {}, t("web.nothingToSave")
    return patch, ""


def _do_save(body: dict) -> dict:
    patch, error = _patch_from(body)
    if error:
        return {"ok": False, "error": error}
    cfg = config.save(patch)
    set_locale(cfg.get("locale"))
    log(f"设置已保存（网页）：policy={cfg['policy']} delta={cfg['weightDelta']} "
        f"dirs={len(cfg['watchDirs'])} locale={cfg['locale']}")
    toast(t("settings.saved"))
    return {"ok": True, "text": t("settings.saved")}


def _do_perm() -> dict:
    try:
        info = selfcheck.run()
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": not info.get("error"), "text": selfcheck.summary_line(info)}


def _do_pick() -> dict:
    try:
        paths = ps_ui.choose("folder")
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if not paths:
        return {"ok": False, "error": ""}
    return {"ok": True, "path": paths[0]}


def open_settings() -> None:
    """起服务、把设置页开成独立窗口。失败才退回「改 JSON」的老办法。"""
    try:
        web_server.page(PAGE_PATH, lambda: render_page(config.load(force=True)))
        web_server.route("/api/save", _do_save)
        web_server.route("/api/perm", _do_perm)
        web_server.route("/api/pick", _do_pick)
        url = web_server.url_for(PAGE_PATH)
    except Exception as exc:
        log(f"设置页启动失败：{type(exc).__name__}: {exc}")
        ps_ui.degraded_settings(config.load(force=True))
        return
    log(f"设置面板：{url}")
    window.open_standalone(url, t("settings.title"))
