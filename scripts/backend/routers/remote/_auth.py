"""`/remote/login` — parola + TOTP (REMOTE-CF-3) → Telegram onay akışı (REMOTE-CF-6).

RWEB-REFAC-1: `remote_client_router.py`'den ayrıştırıldı (SRP); davranış aynı.
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ...adapters.messenger.messenger_factory import get_messenger
from ...config import settings
from ...guards import get_remote_auth_guard
from ...guards.runtime_state import create_pending_login_approval, pop_pending_login_approval
from ._shared import _HTTP_GUARDS

router = APIRouter(prefix="/remote")


class _LoginRequest(BaseModel):
    username: str
    password: str
    totp_code: str


def _client_ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else "?"
    )


@router.post("/login", dependencies=_HTTP_GUARDS)
async def login(payload: _LoginRequest, request: Request) -> JSONResponse:
    """Parola + TOTP (REMOTE-CF-3) → Telegram Evet/Hayır onayı (REMOTE-CF-6) → session cookie.

    Parola+TOTP doğru geçse bile session HEMEN açılmaz — owner'a Telegram'dan
    Evet/Hayır butonlu onay isteği gönderilir ve bu istek (`asyncio.Event.wait()`
    ile, aynı process içinde) owner'ın cevabını bekler. "Hayır" ya da süre
    aşımı → giriş reddedilir; "Hayır" ayrıca ban'ı tetikler (1. red 24 saat,
    2. red kalıcı — `remote_ban_reject`, kimlik bilgileri zaten doğru
    geçtiğinden bu normal yanlış-parola denemesinden çok daha ciddi bir sinyaldir).
    """
    from ...store.sqlite_store import remote_ban_reject
    from ...guards.runtime_state import get_pending_login_approval
    from ...i18n import t

    guard = get_remote_auth_guard()
    ip = _client_ip(request)
    user_agent = request.headers.get("user-agent", "")

    result = await guard.login(
        payload.username, payload.password, payload.totp_code, ip, user_agent
    )
    if not result.success or not result.session_token:
        return JSONResponse({"success": False}, status_code=401)

    ban_key = f"{ip}:{payload.username}"
    pid = create_pending_login_approval(ip, user_agent)
    ts = time.strftime("%d.%m.%Y %H:%M:%S", time.localtime())
    try:
        if settings.owner_id:
            await get_messenger().send_buttons(
                settings.owner_id,
                t(
                    "remote.login_approval_prompt", settings.default_language,
                    account=payload.username, ip=ip, ua=user_agent, ts=ts,
                ),
                [
                    {"id": f"login_ok:{pid}", "title": t("remote.login_approval_btn_yes", settings.default_language)},
                    {"id": f"login_no:{pid}", "title": t("remote.login_approval_btn_no", settings.default_language)},
                ],
            )

        import asyncio
        pending = get_pending_login_approval(pid)
        assert pending is not None, "create_pending_login_approval hemen sonra kayıp olamaz"
        try:
            await asyncio.wait_for(pending.event.wait(), timeout=settings.remote_login_approval_timeout_seconds)
        except asyncio.TimeoutError:
            from ...store.sqlite_store import remote_ban_record_failure
            await remote_ban_record_failure(ban_key)
            if settings.owner_id:
                await get_messenger().send_text(
                    settings.owner_id,
                    t("remote.login_approval_timeout", settings.default_language,
                      account=payload.username, ip=ip, ts=ts),
                )
            return JSONResponse({"success": False}, status_code=401)

        if not pending.approved:
            _ban_count, _banned_until, permanent = await remote_ban_reject(ban_key)
            if settings.owner_id:
                key = "remote.login_denied_permanent" if permanent else "remote.login_denied"
                await get_messenger().send_text(
                    settings.owner_id,
                    t(key, settings.default_language, account=payload.username, ip=ip, ts=ts, ban_key=ban_key),
                )
            return JSONResponse({"success": False}, status_code=401)

        from ...store.sqlite_store import remote_ban_reset
        await remote_ban_reset(ban_key)
        if settings.owner_id:
            await get_messenger().send_text(
                settings.owner_id,
                t("remote.login_approved", settings.default_language, account=payload.username, ip=ip, ts=ts),
            )
        resp = JSONResponse({"success": True})
        guard.sessions.set_cookie(resp, result.session_token)
        return resp
    finally:
        pop_pending_login_approval(pid)
