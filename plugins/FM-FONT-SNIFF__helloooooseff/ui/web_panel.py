"""本地回环结果面板：没有 tkinter 时的正路，也是主规范推荐的做法。

为什么不是记事本
----------------
规范写明插件「自己弹面板 —— Tk 小窗口、Win32 对话框、开浏览器指向本地页面……都行」。
FontManager 的精简运行时没有 tkinter（没带 tcl86t.dll / tk86t.dll），
所以记事本那种降级会把「非绿色必须由用户确认」这条硬规则直接砍掉：
黄色红项一律不勾，用户没地方点头。这里改成起一个 127.0.0.1 页面，
表格、复选框、确认按钮都在网页里，交互能力与 Tk 面板对齐。
页面由 :mod:`ui.window` 用系统浏览器开成**独立窗口**，不贴在 FontManager 主界面里。

安全边界
--------
- 只绑 ``127.0.0.1``，端口由系统分配（0），不对外可达；
- 每个进程一个随机 token，放在 URL 里，POST 也必须带（挡住同机其它程序乱调）；
- 校验 ``Host`` 头必须是本机该端口（挡 DNS rebinding）；
- 请求体限长，json 解析失败一律 400，不带任何异常细节出去；
- **红项即使前端被绕过也会在服务端被拦**：没有 ``confirmed_red`` 就不写库。

生命周期
--------
服务线程是 daemon，随插件进程一起结束；不做空闲自动关闭——独立窗口可能开着放很久，
半路把端口关掉只会让用户点按钮时看到「连接被拒绝」。
"""

from __future__ import annotations

import html
import json

import execute
import state
from locales import t
from model import RED
from proto import log
from ui import pair, ps_ui, selection, web_server, window

# 一个进程只有一个面板服务：重复点「查看结果」只换内容，不再占新端口。
# server / port / token 是 :mod:`ui.web_server` 的镜像，方便测试与排错。
_HOLDER: dict = {"server": None, "url": "", "token": "", "result": None, "port": 0}


def _esc(value) -> str:
    return html.escape(str(value), quote=True)


def _counts_line(result) -> str:
    counts = result.counts()
    return t("win.summary", confirm=counts.get("needConfirm", 0),
             green=counts.get("green", 0), yellow=counts.get("yellow", 0),
             red=counts.get("red", 0))


# ── 渲染 ──────────────────────────────────────────────────────────────

_CSS = web_server.BASE_CSS + """
.sum{margin:8px 0 0;font-size:13px}
.sum b{font-weight:600}
.badge{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:4px;
       vertical-align:middle}
main{padding:0 0 8px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;
      vertical-align:top}
th{position:sticky;top:0;background:var(--soft);font-weight:600;font-size:12px;
   color:var(--dim);z-index:1}
td.chk,th.chk{width:34px;text-align:center}
td.diff,td.risk{color:var(--dim);font-size:12px;white-space:nowrap}
th.usage,td.usage{width:130px;color:var(--dim);font-size:12px}
tr.group td{background:var(--soft);font-weight:600;color:#475467}
tr.missing td.from,tr.missing td.to{color:var(--dim)}
input[type=checkbox]{width:15px;height:15px;cursor:pointer}
input[type=checkbox]:disabled{cursor:not-allowed;opacity:.35}
.g-green td.from::before,.g-yellow td.from::before,.g-red td.from::before{
  content:"";display:inline-block;width:8px;height:8px;border-radius:50%;
  margin-right:6px;vertical-align:middle}
.g-green td.from::before{background:var(--green)}
.g-yellow td.from::before{background:var(--yellow)}
.g-red td.from::before{background:var(--red)}
"""


def _row_html(index: int, need) -> str:
    left, right = pair.render_pair(need)
    tag = pair.tag_of(need)
    missing = need.lib is None
    attrs = (
        f'class="g-{_esc(tag)}{" missing" if missing else ""}" '
        f'data-i="{index}" data-grade="{_esc(need.grade)}" '
        f'data-lib="{0 if missing else 1}"'
    )
    box = (
        f'<input type="checkbox" class="row" {"disabled" if missing else ""}'
        f'{" checked" if (need.selected and not missing) else ""}>'
    )
    return (
        f"<tr {attrs}>"
        f'<td class="chk">{box}</td>'
        f'<td class="from">{_esc(left)}</td>'
        f'<td class="to">{_esc(right)}</td>'
        f'<td class="diff">{_esc(pair.render_diff(need))}</td>'
        f'<td class="risk">{_esc(pair.render_risk(need))}</td>'
        f'<td class="usage">{_esc(pair.usage_text(need))}</td>'
        "</tr>"
    )


def _body_html(result) -> str:
    if not result.needs:
        return f'<p class="empty">{_esc(t("win.noNeeds"))}</p>'
    # 行下标必须与 ``result.needs`` 的下标一致，否则多文档交错时提交会点错条目：
    # 渲染按文档分组，服务端按 needs 顺序取，两者不能各算一套。
    order = {id(need): i for i, need in enumerate(result.needs)}
    multi = len(result.docs) > 1
    parts = ['<table><thead><tr><th class="chk"></th>'
             f"<th>{_esc(t('win.colFrom'))}</th>"
             f"<th>{_esc(t('win.colTo'))}</th>"
             f"<th>{_esc(t('win.colDiff'))}</th>"
             f"<th>{_esc(t('win.colRisk'))}</th>"
             f"<th class=\"usage\">{_esc(t('web.colUsage'))}</th>"
             "</tr></thead><tbody>"]
    for doc in result.docs:
        if multi:
            parts.append(f'<tr class="group"><td colspan="6">▶ {_esc(doc.info.title)}</td></tr>')
        for need in result.needs_of(doc.info.id):
            parts.append(_row_html(order.get(id(need), 0), need))
    parts.append("</tbody></table>")
    return "".join(parts)


def render_page(result) -> str:
    """整页 HTML。所有外部文本都过 ``html.escape``，文档名里带 `<>` 也不会破版。"""
    titles = " / ".join(d.info.title for d in result.docs) or "—"
    apps = " / ".join(sorted({d.info.app for d in result.docs if d.info.app})) or "—"
    source = result.source or "—"
    script_consts = {
        "K": _HOLDER.get("token") or "",
        "MSG": {
            "noNeeds": t("win.noNeeds"),
            "busy": t("web.busy"),
            "confirmTpl": t("win.confirm", n="{n}"),
            "redAsk": t("web.redAsk", n="{n}"),
            "activated": t("win.activated", n="{n}"),
            "reopen": t("win.reopenHint"),
            "gate": t("win.gateHint"),
            "copyDone": t("win.copyDone"),
            "ignored": t("toast.ignored"),
            "closed": t("web.closed"),
            "already": t("win.alreadyActive"),
        },
        "COPY": pair.copy_list(result),
    }
    consts = json.dumps(script_consts, ensure_ascii=False)
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(t('win.title'))}</title><style>{_CSS}</style></head>
<body>
<header>
  <h1>{_esc(titles)}</h1>
  <p class="meta">{_esc(t('win.headerApp'))} {_esc(apps)} · {_esc(t('win.headerSource'))} {_esc(source)}</p>
  <p class="sum">{_esc(_counts_line(result))}</p>
</header>
<main>{_body_html(result)}</main>
<footer>
  <div id="hint"></div>
  <button id="all">{_esc(t('win.selectAll'))}</button>
  <button id="none">{_esc(t('web.clearAll'))}</button>
  <button id="copy">{_esc(t('win.copyList'))}</button>
  <button id="perm">{_esc(t('win.checkPerm'))}</button>
  <button id="ignore">{_esc(t('win.ignoreDoc'))}</button>
  <button id="close">{_esc(t('web.close'))}</button>
  <button id="apply" class="primary">{_esc(t('win.confirm', n=selection.selected_count(result.needs)))}</button>
</footer>
<script>
const C = {consts};
const $ = (id) => document.getElementById(id);
const hint = (text, kind) => {{ const el = $('hint'); el.textContent = text || '';
  el.className = kind || ''; }};
const pick = () => Array.from(document.querySelectorAll('input.row:checked'))
  .map((el) => Number(el.closest('tr').dataset.i));

function lockAll() {{ document.querySelectorAll('button, input.row')
  .forEach((el) => {{ el.disabled = true; }}); }}

async function post(path, body) {{
  const res = await fetch(path + '?k=' + encodeURIComponent(C.K), {{
    method: 'POST', headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify(body || {{}}),
  }});
  try {{ return await res.json(); }} catch (e) {{ return {{ok: false, error: 'HTTP ' + res.status}}; }}
}}

function broadcast(text, kind) {{
  // 勾选变了就更新按钮上的数字
  hint(text, kind);
  $('apply').textContent = C.MSG.confirmTpl.replace('{{n}}', pick().length);
}}

document.querySelectorAll('input.row').forEach((box) => {{
  box.addEventListener('change', () => broadcast(''));
}});

$('all').onclick = () => {{
  document.querySelectorAll('input.row').forEach((box) => {{
    const tr = box.closest('tr');
    if (tr.dataset.lib === '0') return;
    box.checked = tr.dataset.grade !== 'red';   // 红项「全选」也不勾
  }});
  broadcast('');
}};

$('none').onclick = () => {{
  document.querySelectorAll('input.row').forEach((box) => {{ box.checked = false; }});
  broadcast('');
}};

$('copy').onclick = async () => {{
  try {{ await navigator.clipboard.writeText(C.COPY); hint(C.MSG.copyDone, 'good'); }}
  catch (e) {{
    const ta = document.createElement('textarea');
    ta.value = C.COPY; document.body.appendChild(ta); ta.select();
    try {{ document.execCommand('copy'); hint(C.MSG.copyDone, 'good'); }}
    catch (err) {{ hint('复制失败，请手动选择清单', 'bad'); }}
    document.body.removeChild(ta);
  }}
}};

$('perm').onclick = async () => {{
  hint(C.MSG.busy);
  const r = await post('/api/perm', {{}});
  hint(r.text || r.error || '', r.ok ? 'good' : 'bad');
}};

$('ignore').onclick = async () => {{
  const r = await post('/api/ignore', {{}});
  hint(r.ok ? C.MSG.ignored : (r.error || ''), r.ok ? 'good' : 'bad');
  if (r.ok) lockAll();
}};

$('close').onclick = () => {{
  window.close();
  document.body.innerHTML = '<p class="empty">' + C.MSG.closed + '</p>';
}};

$('apply').onclick = async () => {{
  const index = pick();
  if (!index.length) {{ hint(C.MSG.noNeeds, 'bad'); return; }}
  hint(C.MSG.busy);
  let body = {{pick: index}};
  let r = await post('/api/apply', body);
  if (r.red) {{
    if (!confirm(C.MSG.redAsk.replace('{{n}}', r.n))) {{ hint(''); return; }}
    body.confirmed_red = true;
    r = await post('/api/apply', body);
  }}
  if (r.ok && r.already) {{ hint(C.MSG.already, ''); lockAll(); return; }}
  if (r.ok) {{
    hint(C.MSG.activated.replace('{{n}}', r.count) + ' ' + C.MSG.reopen, 'good');
    lockAll();
    return;
  }}
  if (r.gate) {{ hint(C.MSG.gate, 'bad'); return; }}
  hint(r.error || '失败', 'bad');
}};

broadcast('');
</script>
</body></html>
"""


# ── 服务端动作 ────────────────────────────────────────────────────────

def _do_apply(body: dict) -> dict:
    result = _HOLDER.get("result")
    if result is None:
        return {"ok": False, "error": "没有可用的嗅探结果"}
    needs = result.needs
    picks = []
    for item in body.get("pick") or ():
        if isinstance(item, bool) or not isinstance(item, int):
            continue
        if 0 <= item < len(needs):
            picks.append(needs[item])

    chosen = [n for n in picks if n.lib is not None]
    # 先校验再改状态：空提交/全无候选时不能把用户已经勾好的选择清掉
    if not chosen:
        return {"ok": False, "error": t("win.noNeeds")}

    reds = [n for n in chosen if n.grade == RED]
    if reds and not body.get("confirmed_red"):
        # 服务端兜底：前端被绕过也绝不会在用户没点头时写库
        return {"ok": False, "red": True, "n": len(reds)}

    for need in needs:
        need.selected = False
    for need in chosen:
        need.selected = True

    title = result.docs[0].info.title if result.docs else ""
    try:
        info = execute.activate(chosen, scope="session", doc_title=title)
    except execute.GateError:
        return {"ok": False, "gate": True}
    except Exception as exc:
        log(f"面板启用失败：{type(exc).__name__}: {exc}")
        return {"ok": False, "error": str(exc) or type(exc).__name__}

    count = len(info.get("paths") or ())
    return {"ok": True, "count": count, "already": count == 0}


def _do_perm() -> dict:
    try:
        import selfcheck
        info = selfcheck.run()
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": not info.get("error"), "text": selfcheck.summary_line(info)}


def _do_ignore() -> dict:
    result = _HOLDER.get("result")
    if result is None:
        return {"ok": False, "error": "没有可用的嗅探结果"}
    for doc in result.docs:
        state.ignore_add("doc", doc.info.id)
    return {"ok": True}


def _render() -> str:
    result = _HOLDER.get("result")
    if result is None:
        return '<!doctype html><meta charset="utf-8"><p class="empty">没有可用的结果</p>'
    return render_page(result)


def _ensure_server() -> str:
    """注册路由并确保服务在跑，返回带 token 的面板地址。

    服务本身（绑定、token、Host 校验、请求体限长）在 :mod:`ui.web_server`，
    设置页也挂在同一个端口上——安全边界只有一处实现。
    """
    web_server.page("/", _render)
    web_server.route("/api/apply", _do_apply)
    web_server.route("/api/perm", _do_perm)
    web_server.route("/api/ignore", _do_ignore)
    url = web_server.url_for("/")
    _HOLDER.update(url=url, token=web_server.STATE.get("token") or "",
                   port=web_server.STATE.get("port") or 0,
                   server=web_server.STATE.get("server"))
    return url


def open_panel(result, on_done=None) -> None:
    """起服务并开**独立窗口**；起不来退回文本清单（绝不让插件崩）。"""
    try:
        _HOLDER["result"] = result
        url = _ensure_server()
    except Exception as exc:
        log(f"本地面板启动失败：{type(exc).__name__}: {exc}")
        ps_ui.degraded_panel(result)
        if on_done:
            on_done()
        return
    window.open_standalone(url, t("win.title"))
    if on_done:
        on_done()


def warm() -> None:
    """插件启动后先把回环服务与路由注册好：第一次弹面板时省掉绑定端口的开销。"""
    try:
        _ensure_server()
    except Exception as exc:
        log(f"面板服务预热失败：{type(exc).__name__}: {exc}")
