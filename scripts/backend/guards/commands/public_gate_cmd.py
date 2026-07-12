"""/public-on, /public-off ve /public-extend komutları — public remote erişim
kill-switch (REMOTE-CF-4 / REMOTE-CF-5).

Varsayılan kapalı: `/remote/*` yalnızca kapı `/public-on` ile açık olduğu
sürece erişilebilir (bkz. `routers/_public_gate_guard.py`). `/public-off`
veya 60 dk activity-idle-timeout (main.py lifespan döngüsü) ile tekrar
kapanır. `/public-on` ve `/public-extend` Perm.OWNER_TOTP — owner + TOTP
doğrulaması gerektirir. `/public-off` ise Perm.OWNER_CONFIRM
(PUBGATE-CONFIRM-1): yalnızca evet/hayır onayı ister — kill-switch, TOTP
brute-force kilidine takılmadan acil durumda her zaman çalışabilmeli
(2026-07-13 olayı). WhatsApp/Telegram fark etmeksizin registry üzerinden
çalışır.

Gate değişiminde aktif tüm `/remote/ws` bağlantıları anında kesilir
(`runtime_state.pop_active_remote_sockets()`) ve owner'a durum bildirimi
gönderilir. Kapı durumu `settings_repo` (user_settings) içinde owner_id
altında `public_gate_open` anahtarıyla kalıcı tutulur — yalnızca denetim
amaçlıdır, restart sonrası GERİ YÜKLENMEZ (main.py lifespan her zaman
kapı kapalı başlatır).

REMOTE-CF-5: Pencere kapanmadan 5 dk önce owner'a uyarı gönderilir
(main.py `_public_gate_idle_loop`); `/public-extend` ile +60 dk uzatılabilir.
Uzatma sayacı sunucu tarafında (`runtime_state`) tutulur, maksimum
`PUBLIC_GATE_MAX_EXTENDS` (3) kez kullanılabilir — limit dolunca yeniden
`/public-on` gerekir. Uzatma yalnızca bu komut üzerinden (Telegram/WhatsApp
owner mesajı) yapılabilir; public arayüzde yalnızca nötr bir "yakında sona
erebilir" banner'ı gösterilir (`/remote/status` + `static/remote/index.html`)
— kanal veya komut adı asla sızdırılmaz.
"""
from __future__ import annotations

from .registry import registry
from ..permission import Perm


async def _disconnect_active_sockets() -> None:
    """Aktif tüm `/remote/ws` bağlantılarını anında kapatır (gate değişiminde)."""
    from ...guards.runtime_state import pop_active_remote_sockets

    for ws in pop_active_remote_sockets():
        try:
            await ws.close(code=1001)
        except Exception:
            pass


class PublicGateOnCommand:
    cmd_id      = "/public-on"
    perm        = Perm.OWNER_TOTP
    label       = "Public Erişimi Aç"
    description = "Public remote arayüzünü açar (60 dk activity-idle-timeout)."
    usage       = "/public-on"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...config import settings
        from ...guards.runtime_state import set_public_gate_open
        from ...i18n import t
        from ...store.repositories.settings_repo import user_setting_set

        set_public_gate_open(True)
        await user_setting_set(settings.owner_id, "public_gate_open", "1")
        await _disconnect_active_sockets()

        lang = session.get("lang", "tr")
        await get_messenger().send_text(sender, t("remote.gate_opened", lang))


class PublicGateOffCommand:
    cmd_id      = "/public-off"
    # PUBGATE-CONFIRM-1: kill-switch TOTP'suz — yalnızca evet/hayır onayı.
    # TOTP brute-force kilidi acil kapatmayı engellememeli (fail-safe yön).
    perm        = Perm.OWNER_CONFIRM
    label       = "Public Erişimi Kapat"
    description = "Public remote arayüzünü kapatır; aktif bağlantılar anında kesilir."
    usage       = "/public-off"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...config import settings
        from ...guards.runtime_state import set_public_gate_open
        from ...i18n import t
        from ...store.repositories.settings_repo import user_setting_set

        set_public_gate_open(False)
        await user_setting_set(settings.owner_id, "public_gate_open", "0")
        await _disconnect_active_sockets()

        lang = session.get("lang", "tr")
        await get_messenger().send_text(sender, t("remote.gate_closed", lang))


class PublicGateExtendCommand:
    cmd_id      = "/public-extend"
    perm        = Perm.OWNER_TOTP
    label       = "Public Erişimi Uzat"
    description = "Public remote oturumunu +60 dk uzatır (kill-switch penceresi kapanmadan önce, maks. 3 kez)."
    usage       = "/public-extend"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...guards.runtime_state import (
            PUBLIC_GATE_MAX_EXTENDS,
            extend_public_gate,
            get_public_gate_extend_count,
            is_public_gate_open,
        )
        from ...i18n import t

        lang = session.get("lang", "tr")
        messenger = get_messenger()

        if not is_public_gate_open():
            await messenger.send_text(sender, t("remote.gate_extend_not_open", lang))
            return

        if not extend_public_gate():
            await messenger.send_text(sender, t("remote.gate_extend_max_reached", lang))
            return

        remaining = PUBLIC_GATE_MAX_EXTENDS - get_public_gate_extend_count()
        await messenger.send_text(sender, t("remote.gate_extended", lang, remaining=remaining))


registry.register(PublicGateOnCommand())
registry.register(PublicGateOffCommand())
registry.register(PublicGateExtendCommand())
