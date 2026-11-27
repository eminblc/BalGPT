"""OWNER-APPROVAL-1 — sahip onayı: kayıt defteri, servis, iç uç ve kilitsiz düğme yönlendirmesi."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from backend.features.owner_approval import (
    APPROVE_PREFIX,
    DENY_PREFIX,
    AnswerOutcome,
    ApprovalStatus,
    OwnerApprovalRegistry,
    OwnerApprovalService,
    TooManyPendingError,
)
from backend.features.owner_approval.registry import MAX_PENDING, MAX_TTL_SECONDS, MIN_TTL_SECONDS

OWNER = "424242"


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def _service(clock: _Clock | None = None, messenger: MagicMock | None = None):
    registry = OwnerApprovalRegistry(clock=clock or _Clock())
    messenger = messenger or MagicMock(send_buttons=AsyncMock(), send_text=AsyncMock())
    translate = lambda key, lang, **kw: f"{key}|{kw.get('title', '')}|{kw.get('details', '')}"  # noqa: E731
    return OwnerApprovalService(registry, lambda: messenger, lambda: OWNER, translate), messenger


def _token_from(messenger: MagicMock, prefix: str = APPROVE_PREFIX) -> str:
    buttons = messenger.send_buttons.await_args.args[2]
    reply_id = next(b["id"] for b in buttons if b["id"].startswith(prefix))
    return reply_id


# ── Kayıt defteri ──────────────────────────────────────────────────

def test_request_id_and_answer_token_differ_and_view_hides_token():
    registry = OwnerApprovalRegistry(clock=_Clock())
    record = registry.create("koşu", 600)
    assert record.request_id != record.answer_token
    view = record.public_view(record.created_at)
    assert "answer_token" not in view
    assert record.answer_token not in str(view)
    assert view["status"] == "pending"


def test_request_id_cannot_answer():
    registry = OwnerApprovalRegistry(clock=_Clock())
    record = registry.create("koşu", 600)
    outcome, _ = registry.answer(record.request_id, approved=True)
    assert outcome is AnswerOutcome.UNKNOWN
    assert registry.get(record.request_id).status is ApprovalStatus.PENDING


def test_first_answer_wins():
    registry = OwnerApprovalRegistry(clock=_Clock())
    record = registry.create("koşu", 600)
    assert registry.answer(record.answer_token, approved=False)[0] is AnswerOutcome.DENIED
    assert registry.answer(record.answer_token, approved=True)[0] is AnswerOutcome.ALREADY_CLOSED
    assert registry.get(record.request_id).status is ApprovalStatus.DENIED


def test_expired_request_cannot_be_approved():
    clock = _Clock()
    registry = OwnerApprovalRegistry(clock=clock)
    record = registry.create("koşu", 60)
    clock.now += 61
    assert registry.get(record.request_id).status is ApprovalStatus.EXPIRED
    assert registry.answer(record.answer_token, approved=True)[0] is AnswerOutcome.EXPIRED
    assert registry.get(record.request_id).status is ApprovalStatus.EXPIRED


def test_ttl_is_clamped():
    clock = _Clock()
    registry = OwnerApprovalRegistry(clock=clock)
    short = registry.create("a", 1)
    long = registry.create("b", 10 ** 6)
    assert short.expires_at - short.created_at == MIN_TTL_SECONDS
    assert long.expires_at - long.created_at == MAX_TTL_SECONDS


def test_pending_limit():
    registry = OwnerApprovalRegistry(clock=_Clock())
    for i in range(MAX_PENDING):
        registry.create(f"r{i}", 600)
    with pytest.raises(TooManyPendingError):
        registry.create("one too many", 600)


async def test_wait_returns_when_answered():
    registry = OwnerApprovalRegistry()
    record = registry.create("koşu", 600)

    async def _answer_later():
        await asyncio.sleep(0.05)
        registry.answer(record.answer_token, approved=True)

    task = asyncio.create_task(_answer_later())
    result = await registry.wait(record.request_id, 5)
    await task
    assert result.status is ApprovalStatus.APPROVED


async def test_wait_times_out_still_pending():
    registry = OwnerApprovalRegistry()
    record = registry.create("koşu", 600)
    result = await registry.wait(record.request_id, 0.05)
    assert result.status is ApprovalStatus.PENDING


# ── Servis ─────────────────────────────────────────────────────────

async def test_request_sends_two_buttons_to_owner_with_details():
    service, messenger = _service()
    record = await service.request("Executor başlat", ["proje: demo", "paralel: 3"], 600)
    to, text, buttons = messenger.send_buttons.await_args.args
    assert to == OWNER
    assert "paralel: 3" in text
    assert [b["id"] for b in buttons] == [
        f"{APPROVE_PREFIX}{record.answer_token}", f"{DENY_PREFIX}{record.answer_token}",
    ]
    assert all(len(b["id"].encode()) <= 64 for b in buttons)  # Telegram callback_data sınırı


async def test_owner_approves():
    service, messenger = _service()
    record = await service.request("koşu", [], 600)
    outcome = await service.answer(OWNER, _token_from(messenger))
    assert outcome is AnswerOutcome.APPROVED
    assert service.registry.get(record.request_id).status is ApprovalStatus.APPROVED
    messenger.send_text.assert_awaited_once()


async def test_owner_denies():
    service, messenger = _service()
    record = await service.request("koşu", [], 600)
    assert await service.answer(OWNER, _token_from(messenger, DENY_PREFIX)) is AnswerOutcome.DENIED
    assert service.registry.get(record.request_id).status is ApprovalStatus.DENIED


async def test_non_owner_answer_is_ignored():
    service, messenger = _service()
    record = await service.request("koşu", [], 600)
    assert await service.answer("999", _token_from(messenger)) is AnswerOutcome.UNKNOWN
    assert service.registry.get(record.request_id).status is ApprovalStatus.PENDING
    messenger.send_text.assert_not_awaited()


async def test_delivery_failure_closes_request_as_denied():
    messenger = MagicMock(send_buttons=AsyncMock(side_effect=RuntimeError("tg down")), send_text=AsyncMock())
    service, _ = _service(messenger=messenger)
    with pytest.raises(RuntimeError):
        await service.request("koşu", [], 600)
    statuses = [s.record.status for s in service.registry._slots.values()]
    assert statuses == [ApprovalStatus.DENIED]


# ── İç uç ──────────────────────────────────────────────────────────

def _app():
    from backend.routers.internal_approval_router import router
    app = FastAPI()
    app.include_router(router)
    return app


async def test_endpoint_request_then_status_without_token():
    service, messenger = _service(clock=None)
    service.registry._clock = __import__("time").time
    with patch("backend.routers.internal_approval_router.get_owner_approval_service", return_value=service):
        async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://127.0.0.1") as client:
            resp = await client.post("/internal/approval/request", json={"title": "Executor", "details": ["a"]})
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "pending"
            assert "answer_token" not in body
            rid = body["request_id"]
            await service.answer(OWNER, _token_from(messenger))
            status = await client.get(f"/internal/approval/{rid}", params={"wait": 1})
            assert status.json()["status"] == "approved"
            missing = await client.get("/internal/approval/nope")
            assert missing.status_code == 404


async def test_endpoint_delivery_failure_is_502():
    messenger = MagicMock(send_buttons=AsyncMock(side_effect=RuntimeError("down")), send_text=AsyncMock())
    service, _ = _service(messenger=messenger)
    with patch("backend.routers.internal_approval_router.get_owner_approval_service", return_value=service):
        async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://127.0.0.1") as client:
            resp = await client.post("/internal/approval/request", json={"title": "Executor"})
    assert resp.status_code == 502


async def test_endpoint_has_no_answer_route():
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://127.0.0.1") as client:
        resp = await client.post("/internal/approval/abc/answer", json={"approved": True})
    assert resp.status_code in (404, 405)


def test_endpoint_rejects_non_localhost():
    from backend.routers.internal_approval_router import _require_localhost
    req = MagicMock()
    req.scope = {}
    req.client.host = "192.168.1.50"
    with pytest.raises(HTTPException) as exc:
        _require_localhost(req)
    assert exc.value.status_code == 403


# ── Dağıtıcı: kilitsiz düğme kaydı ────────────────────────────────

def test_dispatcher_routes_lock_free_buttons():
    from backend.routers import _dispatcher
    assert _dispatcher._lock_free_button_handler("oappr_ok:abc") is _dispatcher._resolve_owner_approval_button
    assert _dispatcher._lock_free_button_handler("oappr_no:abc") is _dispatcher._resolve_owner_approval_button
    assert _dispatcher._lock_free_button_handler("login_ok:abc") is _dispatcher._resolve_login_button
    assert _dispatcher._lock_free_button_handler("login_no:abc") is _dispatcher._resolve_login_button
    assert _dispatcher._lock_free_button_handler("backlog_status") is None


async def test_login_button_still_resolves_login_approval():
    from backend.routers import _dispatcher
    with patch("backend.guards.runtime_state.resolve_login_approval") as resolve:
        await _dispatcher._resolve_login_button(OWNER, "login_no:deadbeef")
    resolve.assert_called_once_with("deadbeef", False)


def test_locale_keys_exist_in_all_languages():
    from backend.i18n import t
    for lang in ("tr", "en"):
        for key in ("prompt", "btn_yes", "btn_no", "answer_approved", "answer_denied",
                    "answer_expired", "answer_already_closed", "answer_unknown"):
            assert t(f"owner_approval.{key}", lang, title="x", details="y", minutes=1) != f"owner_approval.{key}"


def test_feature_registry_mounts_approval_router():
    from backend.features._registry import _build_registry
    modules = [m.get("router_module") for m in _build_registry()]
    assert "backend.routers.internal_approval_router" in modules
