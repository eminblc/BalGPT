"""RCC-10 — `POST /remote-cc/tools/{tool}` dispatch route testleri.

Kapsam: `_require_tool_scope` (bilinmeyen tool → 404, yetersiz scope → 403,
yeterli scope → claims pass-through — `test_remote_cc_jobs.py::
test_require_jobs_read_*` ile aynı desen), `_tool_error_to_http` (registry'nin
sabit hataları vs. tool-özel hatalar için status haritalama) ve `call_tool`
route handler'ının (audit stash + `registry.dispatch()` çağrısı + hata
çevirisi) akışı. `_tools.py`'nin kendi tool `execute()` mantığı
`test_remote_cc_tools.py`'de zaten test ediliyor — burada yalnızca bu dosyanın
kendi sorumluluğu (HTTP/scope katmanı) test edilir.
"""
from __future__ import annotations

import inspect
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException


def _claims(scope=()):
    from backend.guards.remote_cc_auth import RemoteCcTokenClaims
    return RemoteCcTokenClaims(sub="dev-machine", scope=tuple(scope), jti="jti-1", iat=0, exp=0)


# ══════════════════════════════════════════════════════════════════
# _require_tool_scope — dispatch'ten ÖNCE scope kontrolü
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_require_tool_scope_rejects_unknown_tool():
    from backend.routers.remote_cc import _tools_dispatch

    with patch.object(_tools_dispatch.registry, "get", return_value=None):
        with pytest.raises(HTTPException) as exc_info:
            await _tools_dispatch._require_tool_scope("ghost_tool", _claims(scope=["chat"]))
    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "tool_not_found"


@pytest.mark.asyncio
async def test_require_tool_scope_rejects_insufficient_scope():
    from backend.routers.remote_cc import _tools_dispatch

    fake_tool = MagicMock(required_scope="backlog:run")
    with patch.object(_tools_dispatch.registry, "get", return_value=fake_tool):
        with pytest.raises(HTTPException) as exc_info:
            await _tools_dispatch._require_tool_scope("backlog_run", _claims(scope=["chat"]))
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "insufficient_scope"


@pytest.mark.asyncio
async def test_require_tool_scope_accepts_granted_scope():
    from backend.routers.remote_cc import _tools_dispatch

    fake_tool = MagicMock(required_scope="backlog:run")
    claims = _claims(scope=["backlog:run", "chat"])
    with patch.object(_tools_dispatch.registry, "get", return_value=fake_tool):
        result = await _tools_dispatch._require_tool_scope("backlog_run", claims)
    assert result is claims


# ══════════════════════════════════════════════════════════════════
# _tool_error_to_http — sabit registry hataları vs. tool-özel hatalar (OCP)
# ══════════════════════════════════════════════════════════════════

def test_tool_error_to_http_maps_tool_not_found_to_404():
    from backend.routers.remote_cc._tools import RemoteCcToolError
    from backend.routers.remote_cc._tools_dispatch import _tool_error_to_http

    http_exc = _tool_error_to_http(RemoteCcToolError("tool_not_found", "Bilinmeyen tool"))
    assert http_exc.status_code == 404
    assert http_exc.detail == {"code": "tool_not_found", "message": "Bilinmeyen tool"}


def test_tool_error_to_http_maps_invalid_params_to_422():
    from backend.routers.remote_cc._tools import RemoteCcToolError
    from backend.routers.remote_cc._tools_dispatch import _tool_error_to_http

    http_exc = _tool_error_to_http(RemoteCcToolError("invalid_params", "value int olmalı"))
    assert http_exc.status_code == 422
    assert http_exc.detail == {"code": "invalid_params", "message": "value int olmalı"}


def test_tool_error_to_http_maps_tool_specific_code_to_400():
    """`project_not_found`/`not_a_repo`/vb. — hiçbiri bu dosyada ayrıca haritalanmaz (OCP):
    yeni bir tool yeni bir hata kodu eklese bile bu dosya hiç değişmez."""
    from backend.routers.remote_cc._tools import RemoteCcToolError
    from backend.routers.remote_cc._tools_dispatch import _tool_error_to_http

    http_exc = _tool_error_to_http(RemoteCcToolError("project_not_found", "Proje yok"))
    assert http_exc.status_code == 400
    assert http_exc.detail == {"code": "project_not_found", "message": "Proje yok"}

    http_exc2 = _tool_error_to_http(RemoteCcToolError("some_brand_new_future_code", "??"))
    assert http_exc2.status_code == 400


# ══════════════════════════════════════════════════════════════════
# call_tool — route handler
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_call_tool_dispatches_and_returns_result():
    from backend.routers.remote_cc import _tools_dispatch

    dispatch_mock = AsyncMock(return_value={"job_id": "job-1", "status": "queued"})
    with patch.object(_tools_dispatch, "registry", MagicMock(dispatch=dispatch_mock)), \
         patch.object(_tools_dispatch, "stash_audit_state") as stash_mock:
        result = await _tools_dispatch.call_tool(
            "backlog_run", {"project_id": "demo"}, _claims(scope=["backlog:run"]), request=None,
        )

    assert result == {"job_id": "job-1", "status": "queued"}
    dispatch_mock.assert_awaited_once_with(
        "backlog_run", {"project_id": "demo"}, caller_client_id="dev-machine", caller_ip="?",
    )
    stash_mock.assert_called_once_with(None, tool="backlog_run")


@pytest.mark.asyncio
async def test_call_tool_empty_dict_payload_reaches_dispatch():
    """Body(default_factory=dict) — gövdesiz istek `{}` olarak dispatch'e ulaşır."""
    from backend.routers.remote_cc import _tools_dispatch

    dispatch_mock = AsyncMock(return_value={"runs": []})
    with patch.object(_tools_dispatch, "registry", MagicMock(dispatch=dispatch_mock)), \
         patch.object(_tools_dispatch, "stash_audit_state"):
        result = await _tools_dispatch.call_tool(
            "agents_active", {}, _claims(scope=["agents:read"]), request=None,
        )

    assert result == {"runs": []}
    dispatch_mock.assert_awaited_once_with(
        "agents_active", {}, caller_client_id="dev-machine", caller_ip="?",
    )


@pytest.mark.asyncio
async def test_call_tool_translates_tool_error_to_http_exception():
    from backend.routers.remote_cc import _tools_dispatch
    from backend.routers.remote_cc._tools import RemoteCcToolError

    dispatch_mock = AsyncMock(side_effect=RemoteCcToolError("project_not_found", "Proje bulunamadı: 'x'"))
    with patch.object(_tools_dispatch, "registry", MagicMock(dispatch=dispatch_mock)), \
         patch.object(_tools_dispatch, "stash_audit_state"):
        with pytest.raises(HTTPException) as exc_info:
            await _tools_dispatch.call_tool(
                "backlog_status", {"project_id": "x"}, _claims(scope=["backlog:read"]), request=None,
            )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == {"code": "project_not_found", "message": "Proje bulunamadı: 'x'"}


def test_call_tool_payload_param_has_default_for_bodyless_requests():
    """FastAPI imza kontratı: `payload` parametresinin varsayılanı var → gövdesiz POST 422 vermez."""
    from backend.routers.remote_cc._tools_dispatch import call_tool

    sig = inspect.signature(call_tool)
    assert sig.parameters["payload"].default is not inspect.Parameter.empty


# ══════════════════════════════════════════════════════════════════
# Router wiring — guard zinciri + loopback muafiyeti yok
# ══════════════════════════════════════════════════════════════════

def test_tools_dispatch_router_registers_single_post_route():
    from backend.routers.remote_cc import _tools_dispatch

    assert [(r.path, r.methods) for r in _tools_dispatch.router.routes] == [("/tools/{tool}", {"POST"})]


def test_tools_dispatch_route_depends_on_require_tool_scope():
    """Scope kontrolü route seviyesinde, `registry.dispatch()`'ten ÖNCE — FastAPI bunu
    handler gövdesi hiç çalışmadan garanti eder (dependant zincirinde `_require_tool_scope`)."""
    from backend.routers.remote_cc import _tools_dispatch

    route = next(r for r in _tools_dispatch.router.routes if r.path == "/tools/{tool}")
    assert _tools_dispatch._require_tool_scope in [d.call for d in route.dependant.dependencies]


def test_require_tool_scope_depends_on_jwt_guard():
    """`_require_tool_scope`, `_jobs.py`/`_chat.py` ile aynı zincir: JWT guard'dan sonra çalışır."""
    from backend.routers.remote_cc import _jwt_guard, _tools_dispatch

    claims_param = inspect.signature(_tools_dispatch._require_tool_scope).parameters["claims"]
    assert claims_param.default.dependency is _jwt_guard.remote_cc_jwt_guard


def test_remote_cc_router_includes_tools_dispatch_route():
    from backend.routers import remote_cc

    assert "/tools/{tool}" in {r.path for r in remote_cc.router.routes}


def _all_dependant_calls(dependant):
    """Bir route'un tüm dependency zincirini (iç içe) düz bir listeye çıkarır."""
    calls = [dependant.call] if dependant.call else []
    for sub in dependant.dependencies:
        calls.extend(_all_dependant_calls(sub))
    return calls


def test_tools_dispatch_route_has_no_loopback_bypass_dependency():
    """KRİTİK — `__init__.py` docstring'indeki kural: loopback/localhost muafiyeti YASAK.
    Zincirde yalnızca JWT guard + scope kontrolü olmalı, `require_api_key_or_localhost`
    (veya benzeri bir bypass) OLMAMALI."""
    from backend.routers.remote_cc import _jwt_guard, _tools_dispatch

    route = next(r for r in _tools_dispatch.router.routes if r.path == "/tools/{tool}")
    names = {c.__name__ for c in _all_dependant_calls(route.dependant) if c is not None}

    assert not any("localhost" in n or "api_key" in n for n in names)
    assert _tools_dispatch._require_tool_scope.__name__ in names
    assert _jwt_guard.remote_cc_jwt_guard.__name__ in names
