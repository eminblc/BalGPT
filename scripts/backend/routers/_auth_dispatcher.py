"""Auth state handler'ları ve registry (OCP-3) (SRP).

Sorumluluk: Matematiksel auth, admin TOTP, TOTP, guardrail onayı akışlarını yönetmek.
Genel mesaj dispatch: _dispatcher.py

DIP-V2: handle_auth_flow() ve tüm dahili handler'lar messenger bağımlılığını
parametre olarak alır. Test izolasyonu için mock messenger geçilebilir;
verilmezse get_messenger() lazy fallback çalışır.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine
from typing import Any

from ..guards import get_session_mgr
from ..adapters.messenger import AbstractMessenger
from ..adapters.messenger.messenger_factory import get_messenger
from ..store.message_logger import log_outbound
from ..i18n import t
from . import _auth_flows
from ._desktop_privileged_auth import handle_desktop_privileged_totp_auth

logger = logging.getLogger(__name__)

_CANCEL_WORDS = frozenset(("iptal", "cancel", "vazgeç", "/cancel"))


def _messenger(injected: AbstractMessenger | None) -> AbstractMessenger:
    """Enjekte edilen messenger'ı veya singleton fallback'i döndürür."""
    return injected if injected is not None else get_messenger()


def _auth_msg(text: str, msg_id: str, msg_ts: float | None) -> dict:
    """_auth_flows doğrulayıcılarına verilen sentetik mesaj dict'ini üretir.

    SEC-AUTH-4: Burası `timestamp` alanını da taşımak zorunda — RWEB-CONC-4'ün
    bayat webhook koruması (`_auth_flows.handle_totp`) mesajın webhook zaman
    damgasını okur; alan yoksa kontrol sessizce devre dışı kalır ve kuyrukta
    bekleyip geç işlenen bir kod yine brute-force sayacını doldurur.
    Zaman damgası olmayan kanallarda (ör. web chat) alan eklenmez → eski
    davranış (kontrol atlanır) korunur.
    """
    msg: dict = {"text": {"body": text}, "id": msg_id}
    if msg_ts is not None:
        msg["timestamp"] = msg_ts
    return msg


async def _handle_math_auth(
    sender: str, text: str, msg_type: str, msg_id: str, session: dict,
    messenger: AbstractMessenger | None = None, msg_ts: float | None = None,
) -> None:
    m = _messenger(messenger)
    lang = session.get("lang", "tr")
    if msg_type == "text" and text.strip().lower() in _CANCEL_WORDS:
        async with get_session_mgr().lock(sender):
            session.clear_math_challenge()
            session.pop("pending_command", None)
            session.pop("pending_bridge_message", None)
        await m.send_text(sender, t("cancel.generic", lang))
        return
    # SEC-SCAN2-R4: Lock yalnızca session state flag kontrolü için alınır.
    # _auth_flows.handle_math_challenge lock dışında çağrılır — bu fonksiyon
    # kendi içinde send_text ve forward_locked çağırabilir; lock içinde yapılması
    # deadlock'a yol açar (forward_locked aynı sender için lock almaya çalışır).
    active = False
    async with get_session_mgr().lock(sender):
        active = bool(session.get("awaiting_math_challenge"))
    if active:
        try:
            await _auth_flows.handle_math_challenge(
                sender, _auth_msg(text, msg_id, msg_ts), session
            )
        except Exception:
            logger.exception("handle_math_challenge hatası: sender=%s", sender[:6])


async def _handle_totp_auth(
    sender: str, text: str, msg_type: str, msg_id: str, session: dict,
    messenger: AbstractMessenger | None = None, msg_ts: float | None = None,
) -> None:
    m = _messenger(messenger)
    lang = session.get("lang", "tr")
    if msg_type == "text" and text.strip().lower() in _CANCEL_WORDS:
        async with get_session_mgr().lock(sender):
            session.clear_totp()
        await m.send_text(sender, t("cancel.generic", lang))
        return
    # SEC-SCAN2-R4: Lock yalnızca session state flag kontrolü için alınır.
    # handle_totp lock dışında çağrılır — forward_locked aynı lock'u almaya çalışır;
    # lock içinde çağrılması deadlock'a neden olur.
    active = False
    async with get_session_mgr().lock(sender):
        active = bool(session.get("awaiting_totp"))
    if active:
        try:
            await _auth_flows.handle_totp(
                sender, _auth_msg(text, msg_id, msg_ts), session
            )
        except Exception:
            logger.exception("handle_totp hatası: sender=%s", sender[:6])


async def _handle_desktop_totp_auth(
    sender: str, text: str, msg_type: str, msg_id: str, session: dict,
    messenger: AbstractMessenger | None = None, msg_ts: float | None = None,
) -> None:
    """Desktop gate TOTP — sunucu tarafı akış (DESK-TOTP-2).

    LLM değil, sunucu TOTP'u yönetir: gate kilitliyse /internal/desktop çağrısında
    sunucu bu session state'i set eder ve WA mesajı gönderir.
    """
    from ._desktop_totp_gate import clear_totp_request_sent

    m = _messenger(messenger)
    lang = session.get("lang", "tr")
    if msg_type == "text" and text.strip().lower() in _CANCEL_WORDS:
        async with get_session_mgr().lock(sender):
            session.clear_desktop_totp()
            clear_totp_request_sent()
        await m.send_text(sender, t("cancel.generic", lang))
        return
    # SEC-SCAN2-R4: Lock yalnızca session state flag kontrolü için alınır.
    active = False
    async with get_session_mgr().lock(sender):
        active = bool(session.get("awaiting_desktop_totp"))
    if active:
        try:
            await _auth_flows.handle_desktop_totp(
                sender, _auth_msg(text, msg_id, msg_ts), session
            )
        except Exception:
            logger.exception("handle_desktop_totp hatası: sender=%s", sender[:6])


async def _handle_guardrail_confirm(
    sender: str, text: str, msg_type: str, msg_id: str, session: dict,
    messenger: AbstractMessenger | None = None, msg_ts: float | None = None,
) -> None:
    m           = _messenger(messenger)
    lang        = session.get("lang", "tr")
    context_id  = session.get("active_context", "main")
    body_lower  = text.strip().lower() if msg_type == "text" else ""

    if body_lower in _CANCEL_WORDS or body_lower in ("hayır", "hayir", "no"):
        async with get_session_mgr().lock(sender):
            session.clear_guardrail()
        await m.send_text(sender, t("cancel.generic", lang))
        log_outbound(sender, "text", "guardrail_cancelled", context_id=context_id)
        return

    if body_lower in ("evet", "yes", "devam", "devam et", "onayla"):
        async with get_session_mgr().lock(sender):
            action = session.pop("pending_guardrail_action", "")
            session.clear_guardrail()
            dict.__setitem__(session, "pending_bridge_message", action)
            session.start_totp(cmd="")
        await m.send_text(sender, t("auth.guardrail.totp_prompt", lang))
        log_outbound(sender, "text", "guardrail_totp_prompt", context_id=context_id)
        return

    await m.send_text(sender, t("auth.guardrail.ask_yn", lang))


async def _handle_command_confirm(
    sender: str, text: str, msg_type: str, msg_id: str, session: dict,
    messenger: AbstractMessenger | None = None, msg_ts: float | None = None,
) -> None:
    """OWNER_CONFIRM akışı — TOTP'suz evet/hayır onayı (PUBGATE-CONFIRM-1).

    Fail-safe yöndeki acil komutlar (ör. /public-off) TOTP brute-force
    kilidine takılmamalı; yalnızca owner + açık onay yeterli.
    """
    m          = _messenger(messenger)
    lang       = session.get("lang", "tr")
    context_id = session.get("active_context", "main")
    body_lower = text.strip().lower() if msg_type == "text" else ""

    if body_lower in _CANCEL_WORDS or body_lower in ("hayır", "hayir", "no"):
        async with get_session_mgr().lock(sender):
            session.clear_confirm_command()
        await m.send_text(sender, t("cancel.generic", lang))
        log_outbound(sender, "text", "confirm_cancelled", context_id=context_id)
        return

    if body_lower in ("evet", "yes", "devam", "devam et", "onayla"):
        async with get_session_mgr().lock(sender):
            pending = session.get("pending_command", "")
            session.clear_confirm_command()
        if pending:
            from ..guards.commands import registry as cmd_registry

            cmd = pending.split()[0].lower()
            command = cmd_registry.get(cmd)
            if command is not None:
                arg = pending[len(cmd):].strip()
                try:
                    await command.execute(sender, arg, session)
                except Exception:
                    logger.exception("confirm command hatası: cmd=%s", cmd)
                return
        await m.send_text(sender, t("cancel.generic", lang))
        return

    await m.send_text(sender, t("auth.confirm.ask_yn", lang))


# OCP-3: Yeni auth adımı = yeni handler + bu dict'e kayıt. Dispatcher'a dokunma.
_HandlerFn = Callable[..., Coroutine[Any, Any, None]]

_AUTH_FLOW_REGISTRY: dict[str, _HandlerFn] = {
    "awaiting_math_challenge":    _handle_math_auth,
    "awaiting_totp":              _handle_totp_auth,
    "awaiting_guardrail_confirm": _handle_guardrail_confirm,
    # DESK-TOTP-2: Desktop gate TOTP — sunucu tarafı akış
    "awaiting_desktop_totp":      _handle_desktop_totp_auth,
    # PUBGATE-CONFIRM-1: OWNER_CONFIRM — TOTP'suz evet/hayır onayı
    "awaiting_confirm_command":   _handle_command_confirm,
    # SEC-SKILL-P16A-011: sudo_exec/run için komut başına tek kullanımlık onay
    "awaiting_desktop_privileged_totp": handle_desktop_privileged_totp_auth,
}


def has_active_auth_flow(session: dict) -> bool:
    """Session'da aktif auth state var mı? (kilit bypass kontrolü için)"""
    return any(session.get(k) for k in _AUTH_FLOW_REGISTRY)


async def handle_auth_flow(
    sender: str,
    text: str,
    msg_type: str,
    msg_id: str,
    session: dict,
    messenger: AbstractMessenger | None = None,
    msg_ts: float | None = None,
) -> bool:
    """Aktif auth state varsa ilgili handler'ı çalıştırır.

    Args:
        messenger: Opsiyonel inject edilmiş messenger. None ise get_messenger() kullanılır.
                   Test izolasyonu için mock messenger geçilebilir.
        msg_ts:    Mesajın platform tarafındaki zaman damgası (unix saniye, UTC).
                   SEC-AUTH-4: doğrulayıcıya iletilir; RWEB-CONC-4 bayat-mesaj
                   kontrolü buna dayanır. None ise kontrol atlanır.

    Returns:
        True  — auth handler çalıştı (ya da metin dışı mesaj tüketildi);
                caller return etmeli.
        False — aktif auth state yok; normal dispatch devam etmeli.
    """
    for session_key, auth_handler in _AUTH_FLOW_REGISTRY.items():
        if session.get(session_key):
            # BUG-RTE-3: Metin taşımayan mesajlar (sticker, buton/interactive,
            # medya, reaction) router katmanında text="" ile gelir; doğrudan
            # handler'a verilirse doğrulayıcılara boş kod/yanıt olarak ulaşır ve
            # SAHTE başarısız deneme sayılır (TOTP fail_count → 15 dk kilit,
            # math sayacı → işlemin iptali). Bu mesajlar burada tüketilmeye
            # devam eder — BUG-RTE-1 kapısının "auth beklerken hiçbir mesaj
            # normal dispatch'e düşmez" garantisi korunur — yalnızca deneme
            # olarak sayılmaz; kullanıcıya metin yanıtı beklendiği hatırlatılır.
            if msg_type != "text":
                logger.info(
                    "Auth akışında metin dışı mesaj yok sayıldı: state=%s type=%s sender=%s",
                    session_key, msg_type, sender[:6],
                )
                await _messenger(messenger).send_text(
                    sender, t("auth.text_only", session.get("lang", "tr"))
                )
                return True
            await auth_handler(
                sender, text, msg_type, msg_id, session, messenger, msg_ts=msg_ts
            )
            return True
    return False
