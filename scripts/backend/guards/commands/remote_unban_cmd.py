"""/remote-unban [ban_key] — remote web login ban listesini yönetir (REMOTE-CF-6).

Argümansız çağrılırsa şu an banlı olan tüm `ip:hesap` (veya rate-limit için
yalnızca `ip`) kayıtlarını listeler (kalıcı banlar dahil). `ban_key` verilirse
o kaydı temizler (`remote_ban_reset` — mevcut fonksiyon, REMOTE-CF-3'ten beri
var). Kalıcı banlar (REMOTE-CF-6: art arda 2. açık "Hayır" cevabı) yalnızca
bu komutla açılabilir.

Yetki: OWNER_TOTP — matematik challenge + owner TOTP gerektirir (diğer
yıkıcı/güvenlik-kritik komutlarla aynı seviye).
"""
import logging
import time

from .registry import registry
from ..permission import Perm

logger = logging.getLogger(__name__)


class RemoteUnbanCommand:
    cmd_id      = "/remote-unban"
    perm        = Perm.OWNER_TOTP
    label       = "Remote Ban Kaldır"
    description = "Remote web login ban listesini gösterir veya bir ban_key'i temizler."
    usage       = "/remote-unban [ban_key]"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...store import sqlite_store as db
        from ...adapters.messenger import get_messenger
        from ...i18n import t

        lang = session.get("lang", "tr")
        ban_key = arg.strip()

        if not ban_key:
            active = await db.remote_ban_list_active()
            if not active:
                await get_messenger().send_text(sender, t("remote_unban.no_bans", lang))
                return
            now = time.time()
            lines = [t("remote_unban.list_header", lang)]
            for row in active:
                if row["permanent"]:
                    lines.append(t("remote_unban.list_item_permanent", lang, ban_key=row["ban_key"]))
                else:
                    remaining_min = max(1, int((row["banned_until"] - now) // 60))
                    lines.append(t("remote_unban.list_item", lang, ban_key=row["ban_key"], remaining_min=remaining_min))
            lines.append(t("remote_unban.list_footer", lang))
            await get_messenger().send_text(sender, "\n".join(lines))
            return

        current_count, current_until = await db.remote_ban_get(ban_key)
        if current_until <= time.time() and current_count == 0:
            await get_messenger().send_text(sender, t("remote_unban.not_found", lang, ban_key=ban_key))
            return

        await db.remote_ban_reset(ban_key)
        logger.warning("remote_unban_cmd: ban kaldırıldı — ban_key=%s sender=%s", ban_key, sender)
        await get_messenger().send_text(sender, t("remote_unban.ok", lang, ban_key=ban_key))


registry.register(RemoteUnbanCommand())
