"""/force-cancel komutu (Telegram `/force_cancel`) — backlog executor'ı zorla durdurur (EXEC-FORCE-CANCEL-1).

Normal durdurmadan farkı: süren maddeleri beklemez, Bridge'deki oturumlarını (alt süreçleriyle) öldürür.
İki onay ister; akış ve iş `features/menu_backlog_force_cancel.py` + `backlog_executor/_force_cancel.py`.
"""
from __future__ import annotations

from .registry import registry
from ..permission import Perm


class ForceCancelCommand:
    cmd_id      = "/force-cancel"
    perm        = Perm.OWNER
    label       = "Zorla durdur"
    description = "Backlog executor'ı zorla durdurur — süren maddeler kesilir (iki onaylı)"
    usage       = "/force-cancel [proje]"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...features.menu_backlog_force_cancel import start_force_cancel

        await start_force_cancel(sender, (arg or "").strip(), session)


registry.register(ForceCancelCommand())
