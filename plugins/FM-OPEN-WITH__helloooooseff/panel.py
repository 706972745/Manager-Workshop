# -*- coding: utf-8 -*-
"""面板服务：本地起一个只监听 127.0.0.1 的小 HTTP 服务，页面交给主程序开成应用内窗口。

一共两个页面：

- `/`      设置页：列出本机已安装的软件（可勾选）+ 手动加 exe + 保存；
- `/pick`  选择页：列出已保存的软件，点一个就用它打开那个字族的字体文件；
  若该字族有多个字面（Regular / Bold / Italic…），先在卡片下列出字面让你选，
  只有一个字面时仍是一键直达。

为什么不用 tkinter：插件跑在主程序的解释器 / 系统 Python 上，不保证带 tkinter；
用户机器上装没装什么都不该影响设置面板。走 HTTP 页面：零依赖，还能放勾选列表与搜索框。

安全边界（与官方 FM-FONT-APPLY 面板同一套）：

- 只绑 `127.0.0.1`，不监听对外网卡；
- 每次打开面板生成一次性随机 key，页面与**所有**接口都要带上（`?k=` 或 `X-Panel-Key`），
  唯一例外是 `/favicon.ico`（浏览器自动请求，不带 key，回 204 空响应）；
- 不发 CORS 头（别的站点读不到响应）；
- 45 分钟没有任何请求自动关停（reaper 线程）；
- `log_message` 静默（默认实现会往 stderr 刷访问日志，全进 activation.log）。

页面里所有动态文本一律走 `textContent`（不拼 HTML 字符串），family 这种来自主程序的
字符串也一样 —— 面板不给自己开 XSS 的口子。

接口一览（除 `/favicon.ico` 外都要求 key；失败响应的 `error` 一律是中文人话）：

    GET  /                      设置页
    GET  /pick?f=<字族名>        选择页
    GET  /api/state              {"apps": [...], "max": 15}
    GET  /api/installed[?refresh=1]  {"apps": [...]}
    GET  /api/faces?f=<字族名>    {"ok": true, "family": "…", "faces": [...], "default": 0}
                                 | 200 {"ok": false, "error": "…"}（软失败，见下）
    POST /api/browse             {"ok": true, "path": "…"} | {"ok": false, "cancelled": true}
    POST /api/inspect-exe        {"ok": true, "name": "…", "exe": "…"} | 400 {"ok": false, "error": "…"}
    POST /api/save               {"ok": true, "apps": [...]} | 400 / 500 {"ok": false, "error": "…"}
    POST /api/launch             {"ok": true, "app": "…", "style": "…"} | 400 / 500 {"ok": false, …}
                                 请求体 {"family": "…", "exe": "…", "face": <可选，0 起的字面下标>}

`GET /api/faces` 的 faces 每项只有 `index` / `style` / `file`（文件名 basename）/
`exists` / `is_default` —— **不返回完整路径**，页面不需要、也不该拿到本机路径。
下标以「有文件路径的字面」按主程序原顺序过滤后的列表为准（0 起），与随后
`POST /api/launch` 的 `face` 同一口径。

`POST /api/launch` 的 `face`：不带 / null → 默认字面（Regular 优先，见 launcher）；
非整数（bool 不算）、负数 → 400 `{"ok": false, "error": "字面编号不对"}`；
整数但越界 → 400（launcher 的「字面已经不在列表里了」）。

状态码口径：

  * **200**：成功；以及 `GET /api/faces` 的**软失败**（字族名有效但拿不到字面清单：
    主程序 API 失败 / 字面为空 / 未扫描完）也回 200 + `{"ok": false, "error": "<人话>"}`，
    让选择页直接把 `error` 显示在字面列表处并允许重试；`/api/browse` 取消也回 200；
  * **400**：请求参数不对（缺字族名 / 缺软件 / 字面编号不对 / 软件不在已保存配置 /
    exe 或字体文件已失效 / 保存时校验不过）；
  * **403**：key 不对或没带；
  * **404**：未知路径（`error: "unknown endpoint"`）；
  * **500**：插件内部意外，或还没和主程序握手完成（`api_get` 未注入：
    `error: "插件还没和主程序握手完成，请稍后再试"`）。

注：`/api/faces` 与 `/api/launch` 共用 main 注入的 `api_get`（带 30 秒 `/fonts/`
短缓存），所以同一次点选里主程序字族详情只请求一次。
"""

import base64
import json
import os
import secrets
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import apps as apps_probe
import config
import launcher

# 45 分钟没有任何请求就自动关停（面板开着忘了关也不会一直留个端口）
IDLE_SECONDS = 45 * 60

# 跨模块注册的回调：panel 不 import main（会成环），由 main 在启动时注入。
_ON_CONFIG_SAVED = {"fn": None}
_API_GET = {"fn": None}


def set_on_config_saved(fn):
    """注册「配置保存成功」回调（main 用它重发动态菜单）。"""
    _ON_CONFIG_SAVED["fn"] = fn


def set_api_get(fn):
    """注册「调主程序本地 API」的函数（main 的 api_get，负责带 Bearer 令牌）。"""
    _API_GET["fn"] = fn


# ── 页面样式（沿用 FM-FONT-APPLY 的配色变量与字体，浅/深色自适应） ────────

_COMMON_CSS = """
  :root{
    --bg:#fafaf8; --fg:#141412; --fg2:#6b6b66; --hair:#e2e2dd; --card:#fff;
    --accent:#1b4fe0; --hover:#f1f1ed; --bad:#c0392b;
  }
  @media (prefers-color-scheme: dark){
    :root{ --bg:#111110; --fg:#e8e8e8; --fg2:#9a9a94; --hair:#2a2a28; --card:#171716;
           --accent:#5b8cff; --hover:#1f1f1e; --bad:#ff6b5e; }
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--fg);
       font:13px/1.6 "Inter","Segoe UI","Microsoft YaHei",system-ui,sans-serif;
       padding:32px 28px 40px}
  .wrap{max-width:680px}
  h1{font-size:15px;font-weight:600;margin:0 0 4px}
  h2{font-size:13px;font-weight:600;margin:26px 0 8px}
  p.lead{margin:0 0 4px;color:var(--fg2);font-size:12px}
  .muted{color:var(--fg2);font-size:12px}
  .list{border:1px solid var(--hair);border-radius:4px;background:var(--card);overflow:hidden}
  .list:empty{display:none}
  .item{display:flex;align-items:center;gap:10px;padding:8px 12px;border-top:1px solid var(--hair)}
  .item:first-child{border-top:0}
  .item.pick{cursor:pointer}
  .item.pick:hover{background:var(--hover)}
  .item.on{background:var(--hover)}
  .mark{width:14px;flex:none;color:var(--accent);font-weight:700}
  .info{display:flex;flex-direction:column;min-width:0}
  .name{font-weight:500}
  .path{color:var(--fg2);font-size:11px;word-break:break-all}
  .pad{padding:10px 12px;margin:0}
  .row{display:flex;gap:8px;align-items:center;margin:8px 0}
  input{flex:1;min-width:0;height:32px;padding:0 10px;font:inherit;color:var(--fg);
        background:var(--card);border:1px solid var(--hair);border-radius:4px}
  input.name{flex:0 0 180px;font-weight:500}
  button{border:1px solid var(--hair);border-radius:4px;background:var(--card);
         color:var(--fg);height:32px;padding:0 16px;font:inherit;cursor:pointer;flex:none}
  button:hover{background:var(--hover)}
  button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
  button.primary:hover{filter:brightness(1.08)}
  button.mini{height:26px;padding:0 10px;font-size:12px}
  button:disabled{opacity:.5;cursor:default}
  .foot{display:flex;align-items:center;gap:12px;margin-top:22px}
  #msg.ok{color:var(--accent)}
  #msg.bad{color:var(--bad)}
"""

SETTINGS_PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>用指定软件打开 · 设置</title>
<style>""" + _COMMON_CSS + r"""</style></head><body>
<div class="wrap">
  <h1>用指定软件打开 · 设置</h1>
  <p class="lead">选中要用的软件（最多 15 个）。保存后：右键任意字族 →「插件 ›」→ 选一个软件，就用它打开这个字体的文件。</p>

  <h2>已选软件 <span id="count" class="muted"></span></h2>
  <div id="selected" class="list"></div>
  <p id="empty" class="muted">还没选软件。先从下面的列表里勾，或者手动添加一个 exe。</p>

  <h2>本机已安装的软件</h2>
  <div class="row">
    <input id="q" type="text" placeholder="搜索名称或路径…">
    <button id="refresh">重新扫描</button>
    <span id="scanmsg" class="muted"></span>
  </div>
  <div id="installed" class="list"></div>

  <h2>手动添加 exe</h2>
  <div class="row">
    <input id="path" type="text" placeholder="C:\Program Files\...\xxx.exe">
    <button id="browse">浏览…</button>
    <button id="add">添加</button>
  </div>

  <div class="foot">
    <button id="save" class="primary">保存</button>
    <span id="msg" class="muted"></span>
  </div>
</div>
<script>
const KEY = new URLSearchParams(location.search).get("k") || "";
const state = { apps: [], installed: [], max: 15, query: "", scanning: false };

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function api(path, options) {
  const sep = path.indexOf("?") >= 0 ? "&" : "?";
  return fetch(path + sep + "k=" + encodeURIComponent(KEY), options);
}

function post(path, body) {
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {})
  }).then(function (r) { return r.json(); });
}

const msgEl = document.getElementById("msg");
function say(text, cls) {
  msgEl.textContent = text || "";
  msgEl.className = cls || "muted";
}

function normKey(p) { return String(p || "").toLowerCase(); }

function indexOfApp(exe) {
  const key = normKey(exe);
  for (let i = 0; i < state.apps.length; i++) {
    if (normKey(state.apps[i].exe) === key) return i;
  }
  return -1;
}

function renderSelected() {
  const box = document.getElementById("selected");
  box.textContent = "";
  document.getElementById("empty").style.display = state.apps.length ? "none" : "";
  state.apps.forEach(function (app, i) {
    const row = el("div", "item");
    const nameInput = el("input", "name");
    nameInput.type = "text";
    nameInput.maxLength = 20;
    nameInput.placeholder = "显示名称";
    nameInput.value = app.name || "";
    nameInput.addEventListener("input", function () { state.apps[i].name = nameInput.value; });
    const pathText = el("span", "path", app.exe || "");
    const del = el("button", "mini", "移除");
    del.addEventListener("click", function () {
      state.apps.splice(i, 1);
      renderSelected();
      renderInstalled();
    });
    row.appendChild(nameInput);
    row.appendChild(pathText);
    row.appendChild(del);
    box.appendChild(row);
  });
  document.getElementById("count").textContent = "已选 " + state.apps.length + "/" + state.max;
}

function renderInstalled() {
  const box = document.getElementById("installed");
  box.textContent = "";
  const q = state.query.trim().toLowerCase();
  const items = state.installed.filter(function (a) {
    if (!q) return true;
    return (a.name || "").toLowerCase().indexOf(q) >= 0 || (a.exe || "").toLowerCase().indexOf(q) >= 0;
  });
  if (!items.length) {
    box.appendChild(el("div", "pad muted", state.scanning ? "正在扫描本机软件…" : "没有匹配的软件"));
    return;
  }
  items.forEach(function (app) {
    const on = indexOfApp(app.exe) >= 0;
    const row = el("div", "item pick" + (on ? " on" : ""));
    row.appendChild(el("span", "mark", on ? "✓" : ""));
    const info = el("span", "info");
    info.appendChild(el("span", "name", app.name || ""));
    info.appendChild(el("span", "path", app.exe || ""));
    row.appendChild(info);
    row.addEventListener("click", function () { toggleInstalled(app); });
    box.appendChild(row);
  });
}

function toggleInstalled(app) {
  const i = indexOfApp(app.exe);
  if (i >= 0) {
    state.apps.splice(i, 1);
    say("");
  } else {
    if (state.apps.length >= state.max) {
      say("最多只能选 " + state.max + " 个软件，先移除一个再选", "bad");
      return;
    }
    state.apps.push({ name: app.name || "", exe: app.exe || "" });
    say("");
  }
  renderSelected();
  renderInstalled();
}

function loadInstalled(force) {
  state.scanning = true;
  document.getElementById("scanmsg").textContent = "扫描中…";
  renderInstalled();
  api("/api/installed" + (force ? "?refresh=1" : ""))
    .then(function (r) { return r.json(); })
    .then(function (r) {
      state.scanning = false;
      state.installed = (r && r.apps) || [];
      document.getElementById("scanmsg").textContent = "共 " + state.installed.length + " 个";
      renderInstalled();
    })
    .catch(function () {
      state.scanning = false;
      document.getElementById("scanmsg").textContent = "扫描失败";
      renderInstalled();
    });
}

function addByPath(rawPath) {
  const path = String(rawPath || "").trim();
  if (!path) { say("请先填写或选择 exe 路径", "bad"); return; }
  post("/api/inspect-exe", { path: path }).then(function (r) {
    if (!r || !r.ok) { say((r && r.error) || "这个路径不能用", "bad"); return; }
    if (indexOfApp(r.exe) >= 0) { say("「" + r.name + "」已经在列表里了", "bad"); return; }
    if (state.apps.length >= state.max) { say("最多只能选 " + state.max + " 个软件", "bad"); return; }
    state.apps.push({ name: r.name || "", exe: r.exe || "" });
    document.getElementById("path").value = "";
    renderSelected();
    renderInstalled();
    say("已添加「" + r.name + "」，记得点保存", "ok");
  }).catch(function () { say("添加失败：连不上插件", "bad"); });
}

document.getElementById("q").addEventListener("input", function (e) {
  state.query = e.target.value || "";
  renderInstalled();
});
document.getElementById("refresh").addEventListener("click", function () { loadInstalled(true); });
document.getElementById("browse").addEventListener("click", function () {
  say("正在打开选择框…");
  post("/api/browse", {}).then(function (r) {
    if (r && r.ok && r.path) {
      document.getElementById("path").value = r.path;
      say("");
    } else if (r && r.cancelled) {
      say("");
    } else {
      say("打开选择框失败：" + ((r && r.error) || "未知原因"), "bad");
    }
  }).catch(function () { say("打开选择框失败：连不上插件", "bad"); });
});
document.getElementById("add").addEventListener("click", function () {
  addByPath(document.getElementById("path").value);
});
document.getElementById("path").addEventListener("keydown", function (e) {
  if (e.key === "Enter") { e.preventDefault(); addByPath(e.target.value); }
});
document.getElementById("save").addEventListener("click", function () {
  const payload = { apps: state.apps.map(function (a) { return { name: a.name || "", exe: a.exe || "" }; }) };
  say("保存中…");
  post("/api/save", payload).then(function (r) {
    if (r && r.ok) {
      state.apps = r.apps || [];
      renderSelected();
      renderInstalled();
      say("已保存，右键菜单已更新", "ok");
    } else {
      say("保存失败：" + ((r && r.error) || "未知原因"), "bad");
    }
  }).catch(function () { say("保存失败：连不上插件", "bad"); });
});

api("/api/state").then(function (r) { return r.json(); }).then(function (s) {
  state.apps = (s && s.apps) || [];
  state.max = (s && s.max) || 15;
  renderSelected();
  renderInstalled();
  loadInstalled(false);
}).catch(function () { say("读不到当前配置", "bad"); });
</script>
</body></html>
"""

PICK_PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>用指定软件打开</title>
<style>""" + _COMMON_CSS + r"""
  .fam{font-weight:600;color:var(--fg)}
  .cards{display:flex;flex-direction:column;gap:8px;margin-top:14px}
  .cardwrap{display:flex;flex-direction:column;gap:6px}
  .cardbtn{display:flex;flex-direction:column;align-items:flex-start;gap:2px;
           height:auto;padding:10px 14px;text-align:left;width:100%}
  .faces{display:flex;flex-direction:column;gap:6px;padding:8px 10px;margin-left:12px;
         border:1px solid var(--hair);border-radius:4px;background:var(--card)}
  .faces h3{font-size:12px;font-weight:600;margin:0}
  .facebtn{display:flex;align-items:center;gap:8px;height:auto;padding:6px 10px;
           width:100%;text-align:left}
  .facebtn .name{font-weight:500}
  .facebtn.isdefault .name{font-weight:700}
  .facebtn .file{color:var(--fg2);font-size:11px;margin-left:auto;text-align:right;
                 word-break:break-all}
  .tag{flex:none;font-size:10px;line-height:16px;padding:0 4px;border-radius:3px;
       color:var(--accent);border:1px solid var(--accent)}
  .tag.warn{color:var(--bad);border-color:var(--bad)}
  .err{color:var(--bad);margin:0}
  .hint{margin:2px 0 0;color:var(--fg2);font-size:11px}
</style></head><body>
<div class="wrap">
  <h1>用指定软件打开</h1>
  <p class="lead">字族：<span id="family" class="fam"></span></p>
  <p class="hint">一个字族有多个字面（Regular / Bold / Italic…）时，会先展开字面列表让你选；只有一个字面时直接打开。</p>
  <div id="apps" class="cards"></div>
  <p id="msg" class="muted"></p>
  <button id="again" style="display:none">再选一个</button>
</div>
<script>
const params = new URLSearchParams(location.search);
const KEY = params.get("k") || "";
const family = (params.get("f") || "").trim();
document.getElementById("family").textContent = family || "（没拿到字族名）";

let apps = [];
let busy = false;          // /api/launch 请求进行中
let facesInfo = null;      // 字面清单缓存（整页只取一次并复用）：{faces: [...], default: N}
let facesLoading = false;  // /api/faces 请求进行中
let loadingIndex = -1;     // 正在读取字面的卡片下标
let openIndex = -1;        // 当前展开字面列表的卡片下标（-1 = 全部收起）
let facesError = "";       // 字面读取失败 / 为空的提示文案

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function api(path, options) {
  const sep = path.indexOf("?") >= 0 ? "&" : "?";
  return fetch(path + sep + "k=" + encodeURIComponent(KEY), options);
}

function post(path, body) {
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {})
  }).then(function (r) { return r.json(); });
}

const msgEl = document.getElementById("msg");
const againEl = document.getElementById("again");
function say(text, cls) {
  msgEl.textContent = text || "";
  msgEl.className = cls || "muted";
}

function faceByIndex(faceIndex) {
  const faces = (facesInfo && facesInfo.faces) || [];
  for (let i = 0; i < faces.length; i++) {
    if (faces[i].index === faceIndex) return faces[i];
  }
  return null;
}

function render() {
  const box = document.getElementById("apps");
  box.textContent = "";
  if (!apps.length) {
    box.appendChild(el("p", "muted",
      "还没选择软件，请到 设置 → 插件 → 齿轮 或 插件行右键 → 选择要用的软件…"));
    return;
  }
  apps.forEach(function (app, index) {
    const wrap = el("div", "cardwrap");
    const btn = el("button", "cardbtn");
    btn.appendChild(el("span", "name", app.name || ""));
    btn.appendChild(el("span", "path", app.exe || ""));
    if (facesLoading && loadingIndex === index) {
      btn.appendChild(el("span", "path", "正在读取字面…"));
    }
    if (busy || facesLoading) btn.disabled = true;
    btn.addEventListener("click", function () { onCardClick(index); });
    wrap.appendChild(btn);
    if (openIndex === index) {
      wrap.appendChild(renderFaces(app));
    }
    box.appendChild(wrap);
  });
}

function renderFaces(app) {
  const box = el("div", "faces");
  if (facesError) {
    box.appendChild(el("p", "err", facesError));
    return box;
  }
  if (!facesInfo) {
    box.appendChild(el("p", "muted", "正在读取字面…"));
    return box;
  }
  const faces = facesInfo.faces || [];
  if (!faces.length) {
    box.appendChild(el("p", "err", "这个字族没有可用的字体文件（可能还没扫描完，或路径已失效）"));
    return box;
  }
  box.appendChild(el("h3", "", "选择要打开的字面"));
  faces.forEach(function (face) {
    const btn = el("button", "facebtn" + (face.is_default ? " isdefault" : ""));
    btn.appendChild(el("span", "name", face.style || "（未命名字面）"));
    if (face.is_default) btn.appendChild(el("span", "tag", "默认"));
    if (face.exists === false) btn.appendChild(el("span", "tag warn", "文件不在"));
    btn.appendChild(el("span", "file", face.file || ""));
    if (busy) btn.disabled = true;
    btn.addEventListener("click", function () { launch(app, face.index); });
    box.appendChild(btn);
  });
  return box;
}

function onCardClick(index) {
  if (!family) { say("没拿到字族名，请从右键菜单重新打开这个页面", "bad"); return; }
  if (busy || facesLoading) return;
  if (facesInfo) {
    const faces = facesInfo.faces || [];
    if (faces.length === 1) {
      // 只有一个字面：一键直达，不用再选
      openIndex = -1;
      facesError = "";
      launch(apps[index], faces[0].index);
      return;
    }
    if (faces.length > 1) {
      // 再点同一张卡片收起；点别的卡片切过去
      facesError = "";
      openIndex = openIndex === index ? -1 : index;
      say(openIndex === index
        ? "这个字族有 " + faces.length + " 个字面，选一个要打开的字面"
        : "");
      render();
      return;
    }
    // 空清单：丢掉缓存重新拉一次
    facesInfo = null;
  }
  loadFaces(index);
}

function loadFaces(index) {
  if (!family) { say("没拿到字族名，请从右键菜单重新打开这个页面", "bad"); return; }
  if (busy || facesLoading) return;
  facesLoading = true;
  loadingIndex = index;
  openIndex = index;
  facesError = "";
  say("正在读取字面…");
  render();
  api("/api/faces?f=" + encodeURIComponent(family)).then(function (r) {
    return r.json();
  }).then(function (r) {
    facesLoading = false;
    loadingIndex = -1;
    if (!r || !r.ok) {
      facesInfo = null;
      facesError = (r && r.error) || "读不到这个字族的字面列表，可以再点一次重试";
      openIndex = index;
      say(facesError, "bad");
      render();
      return;
    }
    const faces = (r.faces || []).filter(function (f) {
      return f && typeof f === "object";
    });
    facesInfo = {
      faces: faces,
      default: typeof r.default === "number" ? r.default : 0
    };
    if (!faces.length) {
      facesError = "这个字族没有可用的字体文件（可能还没扫描完，或路径已失效）";
      openIndex = index;
      say(facesError, "bad");
      render();
      return;
    }
    if (faces.length === 1) {
      openIndex = -1;
      render();
      launch(apps[index], faces[0].index);
      return;
    }
    openIndex = index;
    say("这个字族有 " + faces.length + " 个字面，选一个要打开的字面");
    render();
  }).catch(function () {
    facesLoading = false;
    loadingIndex = -1;
    facesInfo = null;
    facesError = "读不到字面列表：连不上插件，可以再点一次重试";
    openIndex = index;
    say(facesError, "bad");
    render();
  });
}

function launch(app, faceIndex) {
  if (!family) { say("没拿到字族名，请从右键菜单重新打开这个页面", "bad"); return; }
  if (busy) return;
  const face = faceByIndex(faceIndex);
  const picked = face && face.style ? face.style : "";
  const appName = app.name || "所选软件";
  busy = true;
  againEl.style.display = "none";
  say("正在用「" + appName + "」打开" + (picked ? " · " + picked : "") + "…");
  render();
  const payload = { family: family, exe: app.exe };
  if (faceIndex !== null && faceIndex !== undefined) payload.face = faceIndex;
  post("/api/launch", payload).then(function (r) {
    busy = false;
    if (r && r.ok) {
      const used = r.style || picked;
      say("已用「" + (r.app || appName) + "」打开" + (used ? " · " + used : ""), "ok");
      againEl.style.display = "";
      openIndex = -1;
      facesError = "";
      render();
    } else {
      say((r && r.error) || "没打开成功，可以再试一次", "bad");
      render();
    }
  }).catch(function () {
    busy = false;
    say("没打开成功：连不上插件，可以再试一次", "bad");
    render();
  });
}

againEl.addEventListener("click", function () {
  say("");
  againEl.style.display = "none";
});

api("/api/state").then(function (r) { return r.json(); }).then(function (s) {
  apps = (s && s.apps) || [];
  render();
}).catch(function () {
  render();
  say("读不到已配置的软件", "bad");
});
</script>
</body></html>
"""


# ── 选 exe 的原生对话框（PowerShell + WinForms） ──────────────────────────
# 用 -EncodedCommand（UTF-16LE + base64）传脚本：中文路径、引号都不会被控制台编码搞坏。
# 单独起一个隐藏的 TopMost 窗体当 owner，否则对话框可能被主窗口压在下面看不见。

_PS_PICK_EXE = r'''
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$owner = New-Object System.Windows.Forms.Form
$owner.Text = "选择要用的软件"
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.FormBorderStyle = "None"
$owner.StartPosition = "Manual"
$owner.Location = New-Object System.Drawing.Point(-2400, -2400)
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.Show()

$dlg = New-Object System.Windows.Forms.OpenFileDialog
$dlg.Title = "选择要用的软件（exe）"
$dlg.Filter = "可执行文件 (*.exe)|*.exe|所有文件 (*.*)|*.*"
$dlg.CheckFileExists = $true
$dlg.Multiselect = $false
$dlg.RestoreDirectory = $true
$dlg.AddExtension = $false

$answer = $dlg.ShowDialog($owner)
$owner.Close()

if ($answer -eq [System.Windows.Forms.DialogResult]::OK) {
  [Console]::Out.Write("B64:" + [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($dlg.FileName)))
}
'''


def _pick_exe_dialog():
    """弹原生「选 exe」对话框。

    返回 `(路径, 是否取消)`；PowerShell 不可用 / 超时 / 报错时抛 `RuntimeError`，
    由上层的 `/api/browse` 翻成 `{"ok": false, "error": ...}`（前端还能手输路径）。
    超时给 120 秒：用户挑文件可能很慢，超时只当异常处理。
    """
    encoded = base64.b64encode(_PS_PICK_EXE.encode("utf-16-le")).decode("ascii")
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-EncodedCommand", encoded],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(detail[:300] or ("powershell 退出码 %s" % proc.returncode))
    text = (proc.stdout or b"").decode("utf-8", "replace").strip()
    if not text:
        return "", True
    if text.startswith("B64:"):
        path = base64.b64decode(text[4:]).decode("utf-8", "replace").strip()
    else:
        path = text.strip()
    if not path:
        return "", True
    return path, False


# ── HTTP 服务 ─────────────────────────────────────────────────────────────


class _Handler(BaseHTTPRequestHandler):
    server_version = "FontOpenWithPanel/1.0"

    def log_message(self, *args):  # 不往 stderr 刷访问日志（会进 activation.log）
        return

    # ── 基础设施 ──

    def _params(self):
        query = urllib.parse.urlparse(self.path).query
        return urllib.parse.parse_qs(query)

    def _authorized(self):
        """`X-Panel-Key` 头或 `?k=` 查询参数，任一正确即可（常数时间比较）。

        比的是**编码后的 bytes**：`secrets.compare_digest` 对含非 ASCII 字符的 str 会抛
        `TypeError`（"comparing strings with non-ASCII characters is not supported"），
        而 key 来自 URL / 请求头，写成 `?k=中文` 或者浏览器带上的非 ASCII header 完全可能 ——
        那种请求本该是「key 不对 → 403」，不能变成处理线程崩掉、客户端只看到连接被断。
        编码 / 读取任何一步出意外都按「没通过」处理（返回 False），绝不往外抛。
        """
        try:
            key = self.headers.get("X-Panel-Key") or ""
            if not key:
                key = (self._params().get("k") or [""])[0]
            panel = getattr(self.server, "panel", None)
            if not key or panel is None:
                return False
            return secrets.compare_digest(
                str(key).encode("utf-8"), str(panel.key).encode("utf-8")
            )
        except Exception:  # noqa: BLE001 - 校验环节出任何意外 = 没通过
            return False

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            # 不发 CORS 头：别的站点读不到响应
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionError, OSError):
            # 窗口被关掉时客户端会先断开，这不是错误
            pass

    def _html(self, text, code=200):
        body = text.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionError, OSError):
            pass

    def _read_json(self):
        """读请求体并解析成 dict；空体当 `{}`。解析失败抛 ValueError。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw.strip():
            return {}
        data = json.loads(raw.decode("utf-8") or "{}")
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    # ── GET ──

    def do_GET(self):
        self.server.panel.hit()
        path = urllib.parse.urlparse(self.path).path
        if path == "/favicon.ico":
            # 浏览器自动请求的图标：不校验 key，回空响应
            try:
                self.send_response(204)
                self.end_headers()
            except (BrokenPipeError, ConnectionError, OSError):
                pass
            return
        if not self._authorized():
            self._json({"ok": False, "error": "key 不对"}, 403)
            return
        if path == "/":
            self._html(SETTINGS_PAGE)
            return
        if path == "/pick":
            self._html(PICK_PAGE)
            return
        if path == "/api/state":
            self._json({"apps": config.list_apps(), "max": config.MAX_APPS})
            return
        if path == "/api/faces":
            self._get_faces()
            return
        if path == "/api/installed":
            params = self._params()
            refresh = (params.get("refresh") or [""])[0] not in ("", "0", "false")
            self._json({"apps": apps_probe.detect_installed(refresh=refresh)})
            return
        self._json({"ok": False, "error": "unknown endpoint"}, 404)

    # ── POST ──

    def do_POST(self):
        self.server.panel.hit()
        path = urllib.parse.urlparse(self.path).path
        if not self._authorized():
            self._json({"ok": False, "error": "key 不对"}, 403)
            return
        routes = {
            "/api/browse": self._post_browse,
            "/api/inspect-exe": self._post_inspect_exe,
            "/api/save": self._post_save,
            "/api/launch": self._post_launch,
        }
        handler = routes.get(path)
        if handler is None:
            self._json({"ok": False, "error": "unknown endpoint"}, 404)
            return
        try:
            body = self._read_json()
        except (ValueError, UnicodeDecodeError) as exc:
            self._json({"ok": False, "error": "请求体不是合法 JSON：%s" % exc}, 400)
            return
        try:
            handler(body)
        except Exception as exc:  # noqa: BLE001 - 任何意外都翻成 500，不能让连接挂着
            self._json({"ok": False, "error": "内部错误：%s" % exc}, 500)

    def _post_browse(self, body):
        try:
            path, cancelled = _pick_exe_dialog()
        except Exception as exc:  # noqa: BLE001 - 没有 PowerShell / 超时：让前端手输
            self._json({"ok": False, "error": "打不开选择框（%s），可以直接把路径粘到输入框里" % exc}, 200)
            return
        if cancelled or not path:
            self._json({"ok": False, "cancelled": True})
            return
        self._json({"ok": True, "path": path})

    # ── GET /api/faces ──

    def _get_faces(self):
        """列出字面：`{"ok": true, "family", "faces": [...], "default": N}`。

        - `f` 为空 → 400；
        - 未握手（api_get 未注入）→ 500；
        - 字面清单拿不到（launcher 的 LaunchError：主程序 API 失败 / 字面为空 / 未扫描完）
          → **200** 软失败 `{"ok": false, "error": "<人话>"}`，选择页直接显示并可重试；
        - 其它意外 → 500。
        每项只给文件名（basename）与 exists，绝不返回本机完整路径。
        """
        params = self._params()
        family = str((params.get("f") or [""])[0]).strip()
        if not family:
            self._json({"ok": False, "error": "缺少字族名"}, 400)
            return
        api_get = _API_GET.get("fn")
        if not callable(api_get):
            self._json({"ok": False, "error": "插件还没和主程序握手完成，请稍后再试"}, 500)
            return
        try:
            detail = launcher.list_faces(family, api_get)
        except launcher.LaunchError as exc:
            # 软失败：页面把这段人话显示在字面列表处，用户可再点一次重试
            self._json({"ok": False, "error": str(exc)}, 200)
            return
        except Exception as exc:  # noqa: BLE001 - 任何意外都翻成 500，不能让连接挂着
            self._json({"ok": False, "error": "内部错误：%s" % exc}, 500)
            return
        result = {"ok": True}
        result.update(detail)
        self._json(result)

    def _post_inspect_exe(self, body):
        name, exe, error = inspect_exe(body.get("path"))
        if error:
            self._json({"ok": False, "error": error}, 400)
            return
        self._json({"ok": True, "name": name, "exe": exe})

    def _post_save(self, body):
        items = body.get("apps")
        if not isinstance(items, list):
            self._json({"ok": False, "error": "apps 必须是数组"}, 400)
            return
        if len(items) > config.MAX_APPS:
            self._json(
                {
                    "ok": False,
                    "error": "最多只能保存 %d 个软件（现在传了 %d 个）"
                    % (config.MAX_APPS, len(items)),
                },
                400,
            )
            return
        cleaned = []
        seen = set()
        for index, item in enumerate(items, 1):
            if not isinstance(item, dict):
                self._json({"ok": False, "error": "第 %d 项格式不对（应该是 {name, exe}）" % index}, 400)
                return
            name, exe, error = inspect_exe(item.get("exe"))
            if error:
                self._json({"ok": False, "error": "第 %d 项：%s" % (index, error)}, 400)
                return
            key = os.path.normcase(exe)
            if key in seen:
                self._json({"ok": False, "error": "这个软件重复添加了：%s" % exe}, 400)
                return
            seen.add(key)
            chosen_name = str(item.get("name") or "").strip() or name
            cleaned.append({"name": chosen_name, "exe": exe})
        try:
            saved = config.save(cleaned)
        except OSError as exc:
            # 写盘失败要如实说，不能装作保存成功
            self._json({"ok": False, "error": "写配置失败：%s" % exc}, 500)
            return
        callback = _ON_CONFIG_SAVED.get("fn")
        if callable(callback):
            try:
                callback()
            except Exception:  # noqa: BLE001 - 通知失败不该让保存看起来失败
                pass
        self._json({"ok": True, "apps": saved})

    def _post_launch(self, body):
        family = str(body.get("family") or "").strip()
        exe = str(body.get("exe") or "").strip()
        if not family:
            self._json({"ok": False, "error": "缺少字族名"}, 400)
            return
        if not exe:
            self._json({"ok": False, "error": "缺少要用的软件"}, 400)
            return
        # 可选 face：不带 / null = 默认字面；给了必须是 0 起的整数（bool 不算）
        raw_face = body.get("face")
        face_index = None
        if raw_face is not None:
            if isinstance(raw_face, bool) or not isinstance(raw_face, int) or raw_face < 0:
                self._json({"ok": False, "error": "字面编号不对"}, 400)
                return
            face_index = raw_face
        # 只允许用**当前已保存配置里**的软件：面板页面上写着什么不算数
        wanted = os.path.normcase(os.path.abspath(exe)) if exe else ""
        app = None
        for candidate in config.list_apps():
            saved_exe = str(candidate.get("exe") or "")
            if not saved_exe:
                continue
            if os.path.normcase(os.path.abspath(saved_exe)) == wanted or os.path.normcase(saved_exe) == os.path.normcase(exe):
                app = candidate
                break
        if app is None:
            self._json(
                {"ok": False, "error": "这个软件已经不在已保存的列表里了，请回到设置里重新保存"},
                400,
            )
            return
        api_get = _API_GET.get("fn")
        if not callable(api_get):
            self._json({"ok": False, "error": "插件还没和主程序握手完成，请稍后再试"}, 500)
            return
        try:
            result = launcher.open_family_with(
                app, family, api_get, face_index=face_index
            )
        except launcher.LaunchError as exc:
            self._json({"ok": False, "error": str(exc)}, 400)
            return
        except Exception as exc:  # noqa: BLE001
            self._json({"ok": False, "error": "打开失败：%s" % exc}, 500)
            return
        self._json({"ok": True, "app": result.get("app") or "", "style": result.get("style") or ""})


def inspect_exe(path):
    """校验一个候选 exe 路径，返回 `(显示名, 绝对路径, 错误消息)`；错误消息为空表示通过。"""
    raw = str(path or "").strip().strip('"').strip()
    if not raw:
        return "", "", "请填写软件的 exe 路径"
    raw = os.path.expandvars(os.path.expanduser(raw))
    try:
        exe = os.path.abspath(raw)
    except (OSError, ValueError):
        exe = raw
    if not exe.lower().endswith(".exe"):
        return "", "", "只能添加 .exe 可执行文件：%s" % exe
    if not os.path.isfile(exe):
        return "", "", "找不到这个文件：%s" % exe
    name = os.path.splitext(os.path.basename(exe))[0].strip() or "软件"
    return name, exe, ""


# ── 面板生命周期 ──────────────────────────────────────────────────────────


class Panel:
    """一个面板实例 = 一个随机 key + 一个临时端口 + 一个 reaper 线程。"""

    def __init__(self):
        self.key = secrets.token_urlsafe(24)
        self.last_hit = time.time()
        self.httpd = None
        self.port = 0
        self._stop = threading.Event()

    def start(self):
        # 端口给 0：让系统挑一个空闲的，不跟别的东西抢
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        httpd.daemon_threads = True
        httpd.panel = self
        self.httpd = httpd
        self.port = httpd.server_address[1]
        threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.3}, daemon=True
        ).start()
        threading.Thread(target=self._reaper, daemon=True).start()
        return self

    def _reaper(self):
        while not self._stop.wait(30):
            if time.time() - self.last_hit > IDLE_SECONDS:
                self.stop()
                return

    def hit(self):
        self.last_hit = time.time()

    def url(self):
        return "http://127.0.0.1:%d/?k=%s" % (self.port, self.key)

    def pick_url(self, family):
        return "http://127.0.0.1:%d/pick?k=%s&f=%s" % (
            self.port,
            self.key,
            urllib.parse.quote(str(family or ""), safe=""),
        )

    def alive(self):
        return bool(self.httpd) and not self._stop.is_set()

    def stop(self):
        if self._stop.is_set():
            return
        self._stop.set()
        try:
            self.httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        if _CURRENT.get("panel") is self:
            _CURRENT["panel"] = None


_CURRENT = {"panel": None}


def _ensure_panel():
    """拿到一个活着的面板（已经开着就复用同一个 key，不再起第二个端口）。"""
    panel = _CURRENT.get("panel")
    if panel is not None and panel.alive():
        return panel
    panel = Panel().start()
    _CURRENT["panel"] = panel
    return panel


def open_panel():
    """起服务并返回设置页 URL（已经开着就复用）。开窗口由调用方（main）决定。"""
    return _ensure_panel().url()


def open_pick_url(family):
    """起服务并返回「选择软件」页 URL（带上字族名）。开窗口同样由 main 决定。

    为什么不在这里自己开：主程序 ≥1.4.3 能开应用内窗口（观感就是一个应用窗口），
    老版本只能退回系统默认浏览器 —— 这个判断属于 main 的握手逻辑。
    """
    return _ensure_panel().pick_url(family)


def open_in_browser(url):
    """降级路径：主程序太老、处理不了 open-url 时，用系统默认浏览器打开。"""
    try:
        webbrowser.open(url, new=2)
    except Exception:  # noqa: BLE001
        try:
            os.startfile(url)  # noqa: S606 - 只可能是我们自己拼的 127.0.0.1 URL
        except Exception:  # noqa: BLE001
            pass
