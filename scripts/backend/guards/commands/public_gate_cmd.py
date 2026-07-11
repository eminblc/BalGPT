"""/public-on ve /public-off komutları — public remote erişim kill-switch (REMOTE-CF-4).

Varsayılan kapalı: `/remote/*` yalnızca kapı `/public-on` ile açık olduğu
sürece erişilebilir (bkz. `routers/_public_gate_guard.py`). `/public-off`
veya 60 dk activity-idle-timeout (main.py lifespan döngüsü) ile tekrar
kapanır. Her iki komut da Perm.OWNER_TOTP — owner + TOTP doğrulaması
gerektirir; WhatsApp/Telegram fark etmeksizin registry üzerinden çalışır.

Gate değişiminde aktif tüm `/remote/ws` bağlantıları anında kesilir
(`runtime_state.pop_active_remote_sockets()`) ve owner'a durum bildirimi
gönderilir. Kapı durumu `settings_repo` (user_settings) içinde owner_id
altında `public_gate_open` anahtarıyla kalıcı tutulur — yalnızca denetim
amaçlıdır, restart sonrası GERİ YÜKLENMEZ (main.py lifespan her zaman
kapı kapalı başlatır).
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
    perm        = Perm.OWNER_TOTP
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


registry.register(PublicGateOnCommand())
registry.register(PublicGateOffCommand())
