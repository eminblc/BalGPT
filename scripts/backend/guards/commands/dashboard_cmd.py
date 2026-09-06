"""/dashboard komutu — tüm aktif işleri kalan süreleriyle tek ekranda gösterir.

Üç katman (SRP):
  • `_dashboard_data.py`     — veri toplama (HTTP/DB/runtime_state), I/O burada
  • `_dashboard_sections.py` — bölüm renderer'ları (saf metin), `SECTIONS` sırası
  • bu dosya                 — orkestrasyon: topla → çiz → butonlarla gönder

Gösterilen kaynaklar: aktif proje · scanner (chunk/batch ilerleme + ETA) ·
backlog executor (proje bazlı ilerleme + ETA + şu an işlenen item'lar + kuyruk)
· aktif agent run'lar · zamanlanmış job'lar (bir sonraki çalışmaya kalan süre)
· kapılar (public / remote-cc / git — otomatik kapanışa kalan süre).

Boşta olan her kaynak için son sonuç tek satırda özetlenir (son scan, son
backlog run'ı). DASH-2 (2026-09-06): CONC-PROJ-1 sonrası backlog bölümü
endpoint'in yeni `{"active": [...], "last": ...}` şeklini okumadığı için
her zaman "boşta" görünüyordu — bu sürümde düzeltildi.
"""
from __future__ import annotations

import logging

from ._dashboard_data import DashboardData, DashboardDataCollector
from ._dashboard_sections import SECTIONS, DashboardSection
from ._fmt import fmt_clock, truncate
from .registry import registry
from ..permission import Perm

log = logging.getLogger(__name__)

# WhatsApp interactive buton başlığı en fazla 20 karakter kabul eder.
_MAX_BUTTON_TITLE = 20


class DashboardCommand:
    """Tüm aktif işleri tek mesajda gösterir; hızlı eylem butonları ekler."""

    cmd_id      = "/dashboard"
    perm        = Perm.OWNER
    button_id   = "cmd_dashboard"
    label       = "Dashboard"
    description = (
        "Scanner, backlog executor, agent, scheduler ve kapı durumlarını "
        "kalan süreleriyle tek ekranda gösterir."
    )
    usage       = "/dashboard"

    def __init__(
        self,
        collector: DashboardDataCollector | None = None,
        sections: tuple[DashboardSection, ...] | None = None,
    ) -> None:
        # DIP: toplayıcı ve bölümler enjekte edilebilir (testler sahte veri verir).
        self._collector = collector or DashboardDataCollector()
        self._sections = sections or SECTIONS

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger

        lang = session.get("lang", "tr")
        data = await self._collector.collect()
        text = self.render(data, lang)
        buttons = self.buttons(data, lang)
        await get_messenger().send_buttons(sender, text, buttons)

    # ── Saf yardımcılar (testlenebilir) ──────────────────────────────

    def render(self, data: DashboardData, lang: str) -> str:
        from ...i18n import t

        blocks: list[str] = [t("dashboard.header", lang, clock=fmt_clock(data.now))]
        for section in self._sections:
            try:
                block = section.render(data, lang)
            except Exception as exc:  # noqa: BLE001 — tek bölüm hatası dashboard'ı düşürmesin
                log.warning("dashboard: %s çizilemedi — %s", type(section).__name__, exc)
                block = t("dashboard.section_error", lang, section=type(section).__name__)
            if block:
                blocks.append(block)
        blocks.append(t("dashboard.footer", lang))
        return "\n\n".join(blocks)

    @staticmethod
    def buttons(data: DashboardData, lang: str) -> list[dict]:
        """En fazla 3 buton (WhatsApp limiti): Yenile · Durdur/Geçmiş · Agent'lar."""
        from ...i18n import t

        buttons = [{"id": "cmd_dashboard", "title": t("dashboard.btn_refresh", lang)}]
        if data.backlog_active:
            pid = data.backlog_active[0].get("project_id") or ""
            buttons.append({
                "id":    f"backlog_cancel_{pid}",
                "title": truncate(t("dashboard.btn_stop", lang, project=pid), _MAX_BUTTON_TITLE),
            })
        else:
            buttons.append({"id": "cmd_backlog_history", "title": t("dashboard.btn_history", lang)})
        buttons.append({"id": "cmd_agents", "title": t("dashboard.btn_agents", lang)})
        return buttons


registry.register(DashboardCommand())
