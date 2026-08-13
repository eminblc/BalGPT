"""RCC-9 — `POST /remote-cc/mcp` (MCP streamable HTTP wrapper) testleri.

Kapsam: `_handle_initialize`/`_handle_tools_list`/`_handle_tools_call` (JSON-RPC
metot handler'ları), `_handle_message` (metot yönlendirme + notification
ayrımı), `mcp_endpoint` (ham gövde ayrıştırma + HTTP zarfı) ve router wiring
(guard zinciri, loopback muafiyeti yok). `_tools.py`'nin kendi tool
`execute()` mantığı `test_remote_cc_tools.py`'de zaten test ediliyor — burada
yalnızca bu dosyanın kendi sorumluluğu (JSON-RPC/MCP katmanı) test edilir,
`test_remote_cc_tools_dispatch.py` (RCC-10) ile aynı desen.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _claims(scope=(), token_use="api"):
    from backend.guards.remote_cc_auth import RemoteCcTokenClaims
    return RemoteCcTokenClaims(
        sub="dev-machine", scope=tuple(scope), jti="jti-1", iat=0, exp=0, token_use=token_use,
    )


def _fake_tool(tool_id="backlog_run", required_scope="backlog:run"):
    return MagicMock(tool_id=tool_id, required_scope=required_scope)


def _fake_mcp_request(body):
    async def _json():
        if isinstance(body, Exception):
            raise body
        return body
    return SimpleNamespace(json=_json, state=SimpleNamespace())


# ══════════════════════════════════════════════════════════════════
# _handle_initialize
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_handle_message_initialize_echoes_client_protocol_version():
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        _claims(),
    )
    assert result["result"]["protocolVersion"] == "2025-03-26"
    assert result["result"]["capabilities"] == {"tools": {}}
    assert result["result"]["serverInfo"]["name"] == "99-root-remote-cc"


@pytest.mark.asyncio
async def test_handle_message_initialize_falls_back_without_client_version():
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, _claims())
    assert result["result"]["protocolVersion"] == _mcp._PROTOCOL_VERSION_FALLBACK


# ══════════════════════════════════════════════════════════════════
# _handle_message — notification ayrımı + metot yönlendirme
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_handle_message_notification_returns_none():
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_message(
        {"jsonrpc": "2.0", "method": "notifications/initialized"}, _claims(),
    )
    assert result is None


@pytest.mark.asyncio
async def test_handle_message_notification_with_unknown_method_still_returns_none():
    """id yoksa method ne olursa olsun yanıt YOK — spec'in notification kuralı."""
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_message({"jsonrpc": "2.0", "method": "whatever"}, _claims())
    assert result is None


@pytest.mark.asyncio
async def test_handle_message_ping():
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_message({"jsonrpc": "2.0", "id": 5, "method": "ping"}, _claims())
    assert result == {"jsonrpc": "2.0", "id": 5, "result": {}}


@pytest.mark.asyncio
async def test_handle_message_unknown_method_is_method_not_found():
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_message({"jsonrpc": "2.0", "id": 9, "method": "resources/list"}, _claims())
    assert result == {
        "jsonrpc": "2.0", "id": 9,
        "error": {"code": -32601, "message": "Method not found: resources/list"},
    }


@pytest.mark.asyncio
async def test_handle_message_non_dict_params_normalized_to_empty_dict():
    """`params` bir liste/scalar olsa bile handler'lar `.get()` çağırabilmeli — çökmemeli."""
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": ["not", "a", "dict"]}, _claims(),
    )
    assert result["result"]["protocolVersion"] == _mcp._PROTOCOL_VERSION_FALLBACK


# ══════════════════════════════════════════════════════════════════
# tools/list — registry.all_ids() üzerinden gerçek tool'larla scope filtresi
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_tools_list_returns_all_four_tools_with_full_scope():
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        _claims(scope=["backlog:run", "backlog:read", "git:push", "agents:read"]),
    )
    names = {t["name"] for t in result["result"]["tools"]}
    assert names == {"backlog_run", "backlog_status", "git_push", "agents_active"}


@pytest.mark.asyncio
async def test_tools_list_filters_by_granted_scope():
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, _claims(scope=["agents:read"]),
    )
    names = {t["name"] for t in result["result"]["tools"]}
    assert names == {"agents_active"}


@pytest.mark.asyncio
async def test_tools_list_empty_scope_hides_every_tool():
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, _claims(scope=[]))
    assert result["result"]["tools"] == []


@pytest.mark.asyncio
async def test_tools_list_entry_has_description_and_json_schema():
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, _claims(scope=["backlog:read"]),
    )
    tools = result["result"]["tools"]
    assert len(tools) == 1
    tool = tools[0]
    assert tool["name"] == "backlog_status"
    assert tool["description"]
    assert "\n" not in tool["description"]
    assert tool["inputSchema"]["type"] == "object"
    assert "project_id" in tool["inputSchema"]["properties"]
    assert "project_id" in tool["inputSchema"].get("required", [])


def test_tool_description_uses_first_docstring_line_only():
    """Çok satırlı docstring'lerde (örn. GitPushTool) yalnızca ilk satır kullanılır."""
    from backend.routers.remote_cc._mcp import _tool_description
    from backend.routers.remote_cc._tools import GitPushTool

    desc = _tool_description(GitPushTool())
    assert desc == "Bir projenin mevcut branch'ini remote'a push'lar — force YOK."


# ══════════════════════════════════════════════════════════════════
# tools/call — scope kontrolü dispatch'ten ÖNCE, hata modeli (protokol vs execution)
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_tools_call_dispatches_and_wraps_result_as_text_content():
    from backend.routers.remote_cc import _mcp

    dispatch_mock = AsyncMock(return_value={"job_id": "job-1", "status": "queued"})
    with patch.object(_mcp.registry, "get", return_value=_fake_tool()), \
         patch.object(_mcp.registry, "dispatch", dispatch_mock), \
         patch.object(_mcp, "stash_audit_state") as stash_mock:
        result = await _mcp._handle_tools_call(
            1, {"name": "backlog_run", "arguments": {"project_id": "demo"}},
            _claims(scope=["backlog:run"]), request=None,
        )

    expected_text = json.dumps({"job_id": "job-1", "status": "queued"}, ensure_ascii=False)
    assert result == {
        "jsonrpc": "2.0", "id": 1,
        "result": {"content": [{"type": "text", "text": expected_text}], "isError": False},
    }
    dispatch_mock.assert_awaited_once_with(
        "backlog_run", {"project_id": "demo"}, caller_client_id="dev-machine", caller_ip="?",
    )
    stash_mock.assert_called_once_with(None, tool="backlog_run")


@pytest.mark.asyncio
async def test_tools_call_missing_arguments_defaults_to_empty_dict():
    from backend.routers.remote_cc import _mcp

    dispatch_mock = AsyncMock(return_value={"runs": []})
    with patch.object(_mcp.registry, "get", return_value=_fake_tool(tool_id="agents_active", required_scope="agents:read")), \
         patch.object(_mcp.registry, "dispatch", dispatch_mock):
        await _mcp._handle_tools_call(
            1, {"name": "agents_active"}, _claims(scope=["agents:read"]), request=None,
        )
    dispatch_mock.assert_awaited_once_with(
        "agents_active", {}, caller_client_id="dev-machine", caller_ip="?",
    )


@pytest.mark.asyncio
async def test_tools_call_rejects_missing_name():
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_tools_call(1, {}, _claims(), request=None)
    assert result == {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "'name' alanı zorunlu (string)"}}


@pytest.mark.asyncio
async def test_tools_call_rejects_non_dict_arguments():
    from backend.routers.remote_cc import _mcp

    result = await _mcp._handle_tools_call(
        1, {"name": "agents_active", "arguments": ["nope"]}, _claims(scope=["agents:read"]), request=None,
    )
    assert result["error"]["code"] == -32602


@pytest.mark.asyncio
async def test_tools_call_unknown_and_insufficient_scope_give_identical_message():
    """Bilinmeyen tool'la yetersiz scope'lu tool AYNI hatayı vermeli — sızıntı yok."""
    from backend.routers.remote_cc import _mcp

    with patch.object(_mcp.registry, "get", return_value=None):
        unknown = await _mcp._handle_tools_call(1, {"name": "ghost"}, _claims(scope=["chat"]), request=None)

    with patch.object(_mcp.registry, "get", return_value=_fake_tool(tool_id="ghost", required_scope="backlog:run")):
        forbidden = await _mcp._handle_tools_call(1, {"name": "ghost"}, _claims(scope=["chat"]), request=None)

    assert unknown["error"] == forbidden["error"] == {"code": -32602, "message": "Bilinmeyen tool: 'ghost'"}


@pytest.mark.asyncio
async def test_tools_call_insufficient_scope_never_reaches_dispatch():
    from backend.routers.remote_cc import _mcp

    dispatch_mock = AsyncMock()
    with patch.object(_mcp.registry, "get", return_value=_fake_tool(required_scope="backlog:run")), \
         patch.object(_mcp.registry, "dispatch", dispatch_mock):
        await _mcp._handle_tools_call(1, {"name": "backlog_run"}, _claims(scope=["chat"]), request=None)

    dispatch_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_tools_call_stable_registry_error_becomes_protocol_error():
    """`tool_not_found`/`invalid_params` — registry.dispatch()'in tool-bağımsız hataları
    → JSON-RPC protokol hatası, `_tools_dispatch.py`'nin 404/422 haritasıyla aynı ayrım."""
    from backend.routers.remote_cc import _mcp
    from backend.routers.remote_cc._tools import RemoteCcToolError

    dispatch_mock = AsyncMock(side_effect=RemoteCcToolError("invalid_params", "value int olmalı"))
    with patch.object(_mcp.registry, "get", return_value=_fake_tool()), \
         patch.object(_mcp.registry, "dispatch", dispatch_mock), \
         patch.object(_mcp, "stash_audit_state"):
        result = await _mcp._handle_tools_call(
            2, {"name": "backlog_run", "arguments": {}}, _claims(scope=["backlog:run"]), request=None,
        )

    assert result == {"jsonrpc": "2.0", "id": 2, "error": {"code": -32602, "message": "value int olmalı"}}


@pytest.mark.asyncio
async def test_tools_call_business_error_becomes_is_error_result_not_protocol_error():
    """`project_not_found`/vb. tool-özel hatalar — `isError=true` sonucu, protokol hatası DEĞİL
    (`_tools_dispatch.py`'nin genel 400 durumuyla aynı OCP gerekçesi)."""
    from backend.routers.remote_cc import _mcp
    from backend.routers.remote_cc._tools import RemoteCcToolError

    dispatch_mock = AsyncMock(side_effect=RemoteCcToolError("project_not_found", "Proje bulunamadı: 'x'"))
    with patch.object(_mcp.registry, "get", return_value=_fake_tool(tool_id="backlog_status", required_scope="backlog:read")), \
         patch.object(_mcp.registry, "dispatch", dispatch_mock), \
         patch.object(_mcp, "stash_audit_state"):
        result = await _mcp._handle_tools_call(
            3, {"name": "backlog_status", "arguments": {"project_id": "x"}},
            _claims(scope=["backlog:read"]), request=None,
        )

    assert result == {
        "jsonrpc": "2.0", "id": 3,
        "result": {"content": [{"type": "text", "text": "Proje bulunamadı: 'x'"}], "isError": True},
    }


@pytest.mark.asyncio
async def test_tools_call_accepts_both_api_and_mcp_token_use():
    """RCC-9 tasarım kararı: `/mcp`, `token_use`'a göre ayrım YAPMAZ — bkz. `_mcp.py` docstring'i."""
    from backend.routers.remote_cc import _mcp

    dispatch_mock = AsyncMock(return_value={"runs": []})
    with patch.object(_mcp.registry, "get", return_value=_fake_tool(tool_id="agents_active", required_scope="agents:read")), \
         patch.object(_mcp.registry, "dispatch", dispatch_mock):
        for token_use in ("api", "mcp"):
            claims = _claims(scope=["agents:read"], token_use=token_use)
            result = await _mcp._handle_tools_call(1, {"name": "agents_active"}, claims, request=None)
            assert result["result"]["isError"] is False


# ══════════════════════════════════════════════════════════════════
# mcp_endpoint — ham gövde ayrıştırma + HTTP zarfı
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_mcp_endpoint_parse_error_returns_400():
    from backend.routers.remote_cc import _mcp

    request = _fake_mcp_request(ValueError("bad json"))
    response = await _mcp.mcp_endpoint(request, claims=_claims())
    assert response.status_code == 400
    assert json.loads(response.body)["error"]["code"] == -32700


@pytest.mark.asyncio
async def test_mcp_endpoint_missing_method_returns_400_invalid_request():
    from backend.routers.remote_cc import _mcp

    request = _fake_mcp_request({"jsonrpc": "2.0", "id": 1})
    response = await _mcp.mcp_endpoint(request, claims=_claims())
    assert response.status_code == 400
    assert json.loads(response.body)["error"]["code"] == -32600


@pytest.mark.asyncio
async def test_mcp_endpoint_wrong_jsonrpc_version_returns_400():
    from backend.routers.remote_cc import _mcp

    request = _fake_mcp_request({"jsonrpc": "1.0", "id": 1, "method": "ping"})
    response = await _mcp.mcp_endpoint(request, claims=_claims())
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_mcp_endpoint_notification_returns_202_empty_body():
    from backend.routers.remote_cc import _mcp

    request = _fake_mcp_request({"jsonrpc": "2.0", "method": "notifications/initialized"})
    response = await _mcp.mcp_endpoint(request, claims=_claims())
    assert response.status_code == 202
    assert response.body == b""


@pytest.mark.asyncio
async def test_mcp_endpoint_valid_request_returns_200_json_envelope():
    from backend.routers.remote_cc import _mcp

    request = _fake_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    response = await _mcp.mcp_endpoint(request, claims=_claims())
    assert response.status_code == 200
    assert response.media_type == "application/json"
    assert json.loads(response.body) == {"jsonrpc": "2.0", "id": 1, "result": {}}


@pytest.mark.asyncio
async def test_mcp_endpoint_tools_call_stashes_tool_on_request_state():
    from backend.routers.remote_cc import _mcp

    dispatch_mock = AsyncMock(return_value={"runs": []})
    request = _fake_mcp_request({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "agents_active", "arguments": {}},
    })
    with patch.object(_mcp.registry, "get", return_value=_fake_tool(tool_id="agents_active", required_scope="agents:read")), \
         patch.object(_mcp.registry, "dispatch", dispatch_mock):
        response = await _mcp.mcp_endpoint(request, claims=_claims(scope=["agents:read"]))

    assert response.status_code == 200
    assert request.state.remote_cc_tool == "agents_active"


# ══════════════════════════════════════════════════════════════════
# Router wiring — guard zinciri + loopback muafiyeti yok
# ══════════════════════════════════════════════════════════════════

def test_mcp_router_registers_single_post_route():
    from backend.routers.remote_cc import _mcp

    assert [(r.path, r.methods) for r in _mcp.router.routes] == [("/mcp", {"POST"})]


def test_mcp_route_depends_on_jwt_guard():
    from backend.routers.remote_cc import _jwt_guard, _mcp

    route = next(r for r in _mcp.router.routes if r.path == "/mcp")
    assert _jwt_guard.remote_cc_jwt_guard in [d.call for d in route.dependant.dependencies]


def test_remote_cc_router_includes_mcp_route():
    from backend.routers import remote_cc

    assert "/mcp" in {r.path for r in remote_cc.router.routes}


def _all_dependant_calls(dependant):
    """Bir route'un tüm dependency zincirini (iç içe) düz bir listeye çıkarır."""
    calls = [dependant.call] if dependant.call else []
    for sub in dependant.dependencies:
        calls.extend(_all_dependant_calls(sub))
    return calls


def test_mcp_route_has_no_loopback_bypass_dependency():
    """KRİTİK — `__init__.py` docstring'indeki kural: loopback/localhost muafiyeti YASAK."""
    from backend.routers.remote_cc import _jwt_guard, _mcp

    route = next(r for r in _mcp.router.routes if r.path == "/mcp")
    names = {c.__name__ for c in _all_dependant_calls(route.dependant) if c is not None}

    assert not any("localhost" in n or "api_key" in n for n in names)
    assert _jwt_guard.remote_cc_jwt_guard.__name__ in names
