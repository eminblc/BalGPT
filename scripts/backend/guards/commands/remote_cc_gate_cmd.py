"""/cc-on, /cc-off, /cc-status komutları — RCC-2.

Uzak Claude Code erişim yüzeyini (`/remote-cc/*`) aç/kapatır (bkz.
`features/remote_cc/service.py`, `routers/remote_cc/`). Zaman pencereli
otomatik kapanış VAR (git_gate'ten farkı, public_gate'e benzer):
`settings.remote_cc_gate_idle_minutes` boyunca istek gelmezse kapı
kendiliğinden kapanır (idle-watcher, `RemoteCcGateService.start_idle_watcher()`);
`remote_cc_gate_idle_minutes=0` → idle-timeout devre dışı.

`/cc-on` → Perm.OWNER_TOTP (dışa açan yön, güçlü doğrulama).
`/cc-off` → Perm.OWNER_CONFIRM (kill-switch — PUBGATE-CONFIRM-1 ile aynı
gerekçe: TOTP brute-force kilidi acil kapatmayı engellememeli).
`/cc-status` → Perm.OWNER (salt okunur).
"""
from __future__ import annotations

from .registry import registry
from ..permission import Perm


class RemoteCcGateOnCommand:
    cmd_id      = "/cc-on"
    perm        = Perm.OWNER_TOTP
    label       = "Remote CC Erişimini Aç"
    description = "Uzak Claude Code erişim yüzeyini (/remote-cc/*) açar."
    usage       = "/cc-on"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...config import settings
        from ...features.remote_cc import get_remote_cc_gate_service
        from ...i18n import t

        lang = session.get("lang", "tr")
        get_remote_cc_gate_service().open()

        if not settings.remote_cc_enabled:
            msg = t("remote_cc.opened_but_disabled", lang)
        else:
            endpoint = (
                f"https://{settings.remote_public_hostname}/remote-cc"
                if settings.remote_public_hostname else "/remote-cc"
            )
            msg = t(
                "remote_cc.opened", lang,
                idle_minutes=settings.remote_cc_gate_idle_minutes,
                endpoint=endpoint,
            )
        await get_messenger().send_text(sender, msg)


class RemoteCcGateOffCommand:
    cmd_id      = "/cc-off"
    # Kill-switch — TOTP'suz (bkz. modül docstring, PUBGATE-CONFIRM-1 emsali).
    perm        = Perm.OWNER_CONFIRM
    label       = "Remote CC Erişimini Kapat"
    description = "Uzak Claude Code erişim yüzeyini (/remote-cc/*) kapatır."
    usage       = "/cc-off"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...features.remote_cc import get_remote_cc_gate_service
        from ...i18n import t

        get_remote_cc_gate_service().close()
        lang = session.get("lang", "tr")
        await get_messenger().send_text(sender, t("remote_cc.closed", lang))


class RemoteCcGateStatusCommand:
    cmd_id      = "/cc-status"
    perm        = Perm.OWNER
    label       = "Remote CC Erişim Durumu"
    description = "/remote-cc/* şu an açık mı, ne kadar sürede hareketsizlikten kapanacağını gösterir."
    usage       = "/cc-status"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...config import settings
        from ...features.remote_cc import get_remote_cc_gate_service
        from ...i18n import t

        lang = session.get("lang", "tr")
        status = get_remote_cc_gate_service().status()
        idle_minutes = settings.remote_cc_gate_idle_minutes

        if not status["open"]:
            msg = t("remote_cc.status_closed", lang)
        elif idle_minutes <= 0:
            msg = t("remote_cc.status_open_no_timeout", lang)
        else:
            remaining_minutes = max(0, idle_minutes - int(status["idle_seconds"] // 60))
            msg = t("remote_cc.status_open", lang, remaining_minutes=remaining_minutes)

        await get_messenger().send_text(sender, msg)


registry.register(RemoteCcGateOnCommand())
registry.register(RemoteCcGateOffCommand())
registry.register(RemoteCcGateStatusCommand())
