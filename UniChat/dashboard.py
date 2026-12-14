"""UniChat 的 Dashboard 视窗与 HTTP API。

API（实际路径带模块前缀 `/UniChat`）：
- GET  `/UniChat/api/groups`
- GET  `/UniChat/api/stats`
- POST `/UniChat/api/global`         {"enabled": bool}
- POST `/UniChat/api/group/toggle`   {"gid": str, "enabled": bool}
- POST `/UniChat/api/group/approve`  {"gid": str, "index": int}
- POST `/UniChat/api/group/delete`   {"gid": str}
"""

from __future__ import annotations

import time
from typing import Any, Dict, Tuple

from . import auth

VIEW_ID = "UniChat"
ICON_SVG = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M21 11.5a8.4 8.4 0 0 1-9 8.4 8.9 8.9 0 0 1-3.8-.9L3 21l1.9-4.9a8.4 8.4 0 1 1 16.1-4.6z"/>'
    "</svg>"
)

CSS = """
.uc-toolbar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}
.uc-table{width:100%;border-collapse:collapse;font-size:13px}
.uc-table th,.uc-table td{padding:8px 10px;text-align:left;border-bottom:1px solid var(--bd)}
.uc-table th{color:var(--tx-s);font-weight:500}
.uc-badge{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;background:var(--bg-s);color:var(--tx-s)}
.uc-on{color:var(--ok-c)}
.uc-off{color:var(--er-c)}
.uc-hint{color:var(--tx-t);font-size:12px;margin-top:10px}
"""

HTML = """
<h1 class="page-title">网际互通管理</h1>
<p style="color:var(--tx-s);margin-bottom:16px">在这里，你可以管理互通组的开关、审批与删除。</p>
<div class="card">
  <div class="card-header">互通组</div>
  <div class="card-body">
    <div class="uc-toolbar">
      <button class="btn btn-primary" onclick="unichatRefresh()">刷新</button>
      <button class="btn btn-secondary" onclick="unichatGlobal(true)">全局开启</button>
      <button class="btn btn-secondary" onclick="unichatGlobal(false)">全局关闭</button>
      <span class="uc-badge" id="unichat-global">全局状态：--</span>
    </div>
    <div id="unichat-groups" style="color:var(--tx-s)">加载中...</div>
    <div class="uc-hint">在本界面操作时请一定三思，<strong>每一个动作都会影响同步</strong>！</div>
  </div>
</div>
"""

JS = """
async function loadUniChatView(){ await unichatRefresh(); }
async function unichatApi(path, body){
  var tk = localStorage.getItem('__ep_tk__') || '';
  var opt = { headers: { 'Authorization': 'Bearer ' + tk } };
  if (body) {
    opt.method = 'POST';
    opt.headers['Content-Type'] = 'application/json';
    opt.body = JSON.stringify(body);
  }
  var resp = await fetch('/UniChat/api/' + path, opt);
  var data = {};
  try { data = await resp.json(); } catch (e) { data = {}; }
  if (!resp.ok) {
    throw new Error(data.message || ('HTTP ' + resp.status));
  }
  return data;
}
function unichatEsc(v){
  return String(v == null ? '' : v).replace(/[&<>"']/g, function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
  });
}
async function unichatRefresh(){
  var box = document.getElementById('unichat-groups');
  if (!box) return;
  try {
    var data = await unichatApi('groups');
    var badge = document.getElementById('unichat-global');
    if (badge) badge.textContent = '全局状态：' + (data.global ? '开' : '关');
    var groups = data.groups || [];
    if (!groups.length) { box.innerHTML = '<p>暂无互通组</p>'; return; }
    var rows = groups.map(function(g){
      var eps = (g.endpoints || []).map(function(e){
        return unichatEsc(e.label) + (e.status === 'pending' ? '(待审批)' : '');
      }).join('<br>');
      return '<tr>' +
        '<td>' + unichatEsc(g.gid) + '</td>' +
        '<td>' + unichatEsc(g.name) + '</td>' +
        '<td>' + unichatEsc(g.direction) + '</td>' +
        '<td class="' + (g.enabled ? 'uc-on' : 'uc-off') + '">' + (g.enabled ? '开' : '关') + '</td>' +
        '<td>' + (g.pending || 0) + '</td>' +
        '<td>' + eps + '</td>' +
        '<td>' +
          '<button class="btn btn-secondary" onclick="unichatToggle(\\'' + unichatEsc(g.gid) + '\\',' + (g.enabled ? 'false' : 'true') + ')">' + (g.enabled ? '关闭' : '开启') + '</button> ' +
          '<button class="btn btn-secondary" onclick="unichatApprove(\\'' + unichatEsc(g.gid) + '\\')">审批</button> ' +
          '<button class="btn btn-danger" onclick="unichatDelete(\\'' + unichatEsc(g.gid) + '\\')">删除</button>' +
        '</td>' +
      '</tr>';
    }).join('');
    box.innerHTML = '<table class="uc-table"><thead><tr>' +
      '<th>组号</th><th>名称</th><th>方向</th><th>开关</th><th>待审批</th><th>成员会话</th><th>操作</th>' +
      '</tr></thead><tbody>' + rows + '</tbody></table>';
  } catch (e) {
    box.textContent = '加载失败: ' + e.message;
  }
}
async function unichatToggle(gid, enabled){
  try {
    await unichatApi('group/toggle', { gid: gid, enabled: enabled });
    await unichatRefresh();
  } catch (e) { alert('操作失败: ' + e.message); }
}
async function unichatApprove(gid){
  var idx = prompt('审批序号（1 起）', '1');
  if (!idx) return;
  try {
    await unichatApi('group/approve', { gid: gid, index: parseInt(idx, 10) });
    await unichatRefresh();
  } catch (e) { alert('审批失败: ' + e.message); }
}
async function unichatDelete(gid){
  if (!confirm('确认删除互通组 ' + gid + '？')) return;
  try {
    await unichatApi('group/delete', { gid: gid });
    await unichatRefresh();
  } catch (e) { alert('删除失败: ' + e.message); }
}
async function unichatGlobal(enabled){
  try {
    await unichatApi('global', { enabled: enabled });
    await unichatRefresh();
  } catch (e) { alert('操作失败: ' + e.message); }
}
"""


# ------------------------------------------------------------------ 响应
def _unauthorized() -> Tuple[Dict[str, Any], int]:
    return {"error": "unauthorized", "message": "缺少或无效的 Bearer 令牌"}, 401


async def _body(request) -> Dict[str, Any]:
    try:
        data = await request.json()
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {}


# ------------------------------------------------------------------ 接口
async def api_groups(host, request):
    if not await auth.authorize(host, request, require_admin=False):
        return _unauthorized()
    groups = []
    for group in host.store.all():
        groups.append(
            {
                "gid": group.gid,
                "name": group.name,
                "direction": group.direction,
                "enabled": group.enabled,
                "pending": len(group.pending_endpoints),
                "endpoints": [
                    {
                        "label": endpoint.label,
                        "platform": endpoint.platform,
                        "target_id": endpoint.target_id,
                        "status": endpoint.status,
                    }
                    for endpoint in group.endpoints
                ],
            }
        )
    return {"groups": groups, "global": host.store.global_enabled()}


async def api_stats(host, request):
    if not await auth.authorize(host, request, require_admin=False):
        return _unauthorized()
    stats = dict(host.relay.stats)
    stats.update(
        {
            "groups": len(host.store.gids()),
            "global": host.store.global_enabled(),
            "msgmap": host.relay.msgmap.size,
            "uptime": int(time.time() - host.started_at),
        }
    )
    return {"stats": stats}


async def api_global(host, request):
    if not await auth.authorize(host, request, require_admin=True):
        return _unauthorized()
    data = await _body(request)
    if not isinstance(data.get("enabled"), bool):
        return {"error": "bad_request", "message": "enabled 必须是布尔值"}, 400
    host.store.set_global(data["enabled"])
    return {"ok": True, "global": host.store.global_enabled()}


async def api_toggle(host, request):
    if not await auth.authorize(host, request, require_admin=True):
        return _unauthorized()
    data = await _body(request)
    gid = str(data.get("gid") or "")
    if not isinstance(data.get("enabled"), bool):
        return {"error": "bad_request", "message": "enabled 必须是布尔值"}, 400
    outcome = host.store.toggle(gid, data["enabled"])
    if outcome.status == "not_found":
        return {"error": "not_found", "message": "组不存在"}, 404
    if outcome.status != "updated" or outcome.group is None:
        return {
            "error": "bad_request",
            "message": outcome.detail or outcome.status,
        }, 400
    return {
        "ok": True,
        "gid": gid,
        "enabled": outcome.group.enabled,
    }


async def api_approve(host, request):
    if not await auth.authorize(host, request, require_admin=True):
        return _unauthorized()
    data = await _body(request)
    gid = str(data.get("gid") or "")
    if not host.store.get(gid):
        return {"error": "not_found", "message": "组不存在"}, 404
    try:
        index = int(data.get("index") or 0)
    except (TypeError, ValueError):
        index = 0
    outcome = host.store.approve(gid, index)
    if outcome.status != "active":
        return {
            "error": "bad_request",
            "message": outcome.detail or outcome.status,
        }, 400
    return {"ok": True, "gid": gid}


async def api_delete(host, request):
    if not await auth.authorize(host, request, require_admin=True):
        return _unauthorized()
    data = await _body(request)
    gid = str(data.get("gid") or "")
    outcome = host.store.delete(gid)
    if outcome.status == "not_found":
        return {"error": "not_found", "message": "组不存在"}, 404
    if outcome.status != "deleted":
        return {
            "error": "bad_request",
            "message": outcome.detail or outcome.status,
        }, 400
    host.relay.forget_group(gid)
    return {"ok": True, "gid": gid}


# ------------------------------------------------------------ 视窗注册
def register_view(host) -> bool:
    try:
        dashboard = getattr(host.sdk, "Dashboard", None)
    except Exception:
        dashboard = None
    if not dashboard:
        return False
    try:
        dashboard.register_view(
            id=VIEW_ID,
            title="网际互通管理",
            title_en="Manage UniChat",
            icon_svg=ICON_SVG,
            html_content=HTML,
            js_content=JS,
            css_content=CSS,
            loader="loadUniChatView",
            group="group_tools",
        )
        return True
    except Exception as exc:
        host.logger.warning(f"注册仪表板视窗失败: {exc}")
        return False


def unregister_view(host) -> None:
    try:
        dashboard = getattr(host.sdk, "Dashboard", None)
        if dashboard:
            dashboard.unregister_view(VIEW_ID)
    except Exception:
        pass
