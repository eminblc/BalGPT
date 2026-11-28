"""Ayrıcalıklı masaüstü eylemi onayı — sahibin messenger'dan girdiği tek komutluk TOTP.

`_desktop_privileged_gate` bekleyen bir `sudo_exec` / `run` isteğini sahibe
gösterip `awaiting_desktop_privileged_totp` durumunu açar; bu modül sahibin
yanıtını işler (SEC-SKILL-P16A-011). `_auth_dispatcher._AUTH_FLOW_REGISTRY`'ye
kayıtlıdır (OCP-3).
"""
from __future__ import annotations

import logging

from ..adapters.messenger import AbstractMessenger
from ..adapters.messenger.messenger_factory import get_messenger
from ..guards import get_session_mgr
from ..i18n import t
from ..store.message_logger import log_inbound, log_outbound
from ._desktop_privileged_gate import ApproveResult, get_desktop_privileged_gate

logger = logging.getLogger(__name__)

_CANCEL_WORDS = frozenset(("iptal", "cancel", "vazgeç", "/cancel", "hayır", "hayir", "no"))


async def handle_desktop_privileged_totp_auth(
    sender: str, text: str, msg_type: str, msg_id: str, session: dict,
    messenger: AbstractMessenger | None = None, msg_ts: float | None = None,
) -> None:
    m = messenger if messenger is not None else get_messenger()
    lang = session.get("lang", "tr")
    gate = get_desktop_privileged_gate()
    body = text.strip() if msg_type == "text" else ""

    if body.lower() in _CANCEL_WORDS:
        async with get_session_mgr().lock(sender):
            session.clear_desktop_privileged_totp()
        cancelled = gate.cancel()
        if cancelled is not None:
            logger.warning(
                "desktop_privileged_auth: sahip reddetti action=%s argv=%s",
                cancelled.action, list(cancelled.argv)[:4],
            )
        await m.send_text(sender, t("auth.desktop_privileged.denied", lang))
        log_outbound(sender, "text", "desktop_privileged_denied")
        return

    async with get_session_mgr().lock(sender):
        active = bool(session.get("awaiting_desktop_privileged_totp"))
    if not active:
        return

    log_inbound(msg_id, sender, "desktop_privileged_totp", content="[REDACTED]")
    outcome = await gate.approve_with_code(body)

    if outcome.result is ApproveResult.INVALID:
        # Bayrak açık kalır — sahip yeniden deneyebilir.
        await m.send_text(sender, t("auth.desktop_privileged.invalid", lang))
        log_outbound(sender, "text", "desktop_privileged_fail")
        return

    async with get_session_mgr().lock(sender):
        session.clear_desktop_privileged_totp()

    if outcome.result is ApproveResult.APPROVED and outcome.request is not None:
        logger.warning(
            "desktop_privileged_auth: sahip onayladı action=%s argv=%s caller=%s",
            outcome.request.action, list(outcome.request.argv)[:4], outcome.request.caller,
        )
        await m.send_text(
            sender,
            t("auth.desktop_privileged.ok", lang, cmd=outcome.request.display_command),
        )
        log_outbound(sender, "text", "desktop_privileged_ok")
    elif outcome.result is ApproveResult.LOCKOUT:
        await m.send_text(
            sender, t("auth.desktop_privileged.lockout", lang, minutes=outcome.lockout_minutes),
        )
        log_outbound(sender, "text", "desktop_privileged_lockout")
    else:
        await m.send_text(sender, t("auth.desktop_privileged.none_pending", lang))
        log_outbound(sender, "text", "desktop_privileged_none_pending")
