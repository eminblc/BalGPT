"""EXEC-AUTO-CONTINUE-1 — Zincir olaylarının kullanıcıya ve durum yüzeylerine taşınması.

`_auto_continue.ChainReporter` portunun uygulaması. İki iş yapar, ikisi de
best-effort'tur (hata zinciri bozmaz):

  * **İlerleme dosyası** — `backlog_progress_<proje>.json`'daki `chain` alanını
    günceller; `/backlog durum`, iç durum ucu ve rcc `backlog_status` oradan okur.
    Her koşu kendi ilerleme kaydını yazdığı için burada yalnız koşular ARASINDA
    (devam kararı / zincir bitişi) yazılır.
  * **Mesaj** — her otomatik devamın başında "otomatik devam n/tavan — N açık madde,
    aynı ayarlarla sürüyor", zincirin sonunda neden durduğu.

SRP: karar ve muhasebe `_auto_continue.py`'de; burada yalnız metin + gönderim.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from ._auto_continue import ChainStop, ChainSummary
from ._progress import ProgressStore

logger = logging.getLogger(__name__)

#: Bitiş mesajında adıyla listelenen kalan madde sayısı (fazlası "… +N").
LEFTOVER_LIST_LIMIT = 15

_STOP_KEYS: dict[ChainStop, str] = {
    ChainStop.NO_ITEMS:        "backlog.chain_stop_no_items",
    ChainStop.ONLY_UNFINISHED: "backlog.chain_stop_only_unfinished",
    ChainStop.NO_PROGRESS:     "backlog.chain_stop_no_progress",
    ChainStop.LIMIT:           "backlog.chain_stop_limit",
    ChainStop.CANCELLED:       "backlog.chain_stop_cancelled",
    ChainStop.FAULT:           "backlog.chain_stop_fault",
}


@dataclass(frozen=True)
class RunSettingsLabel:
    """Zincirin başlangıç ayarları — "aynı ayarlarla" satırında gösterilir."""

    parallel: int
    model: str = ""
    effort: str = ""      # etkin efor (düşünme kapalıysa boş)
    prefix: str = ""
    max_items: int = 0

    def render(self, translate: Callable[..., str], lang: str) -> str:
        everything = translate("backlog.prefix_all", lang)
        return translate(
            "backlog.chain_settings", lang,
            parallel=self.parallel,
            model=self.model or "—",
            effort=self.effort or "—",
            prefix=self.prefix or everything,
            max_items=self.max_items if self.max_items > 0 else everything,
        )


class ChainMessenger:
    """Zincir mesajlarını sahibine gönderir + ilerleme dosyasına zincir durumunu yazar."""

    def __init__(
        self,
        *,
        progress_path: Path,
        project_name: Callable[[], Awaitable[str]],
        label: RunSettingsLabel,
        lang: str = "tr",
    ) -> None:
        self._progress_path = progress_path
        self._project_name = project_name
        self._label = label
        self._lang = lang

    async def continuing(self, summary: ChainSummary) -> None:
        await self._write_progress(summary)
        await self._send(self.continue_text(summary, await self._project_name()))

    async def stopped(self, summary: ChainSummary) -> None:
        await self._write_progress(summary)
        if summary.worth_announcing:
            await self._send(self.stop_text(summary, await self._project_name()))

    # ── Metinler ─────────────────────────────────────────────────────────

    def continue_text(self, summary: ChainSummary, project: str) -> str:
        from ...i18n import t

        batch = ""
        if 0 < self._label.max_items < summary.open_items:
            batch = t("backlog.chain_batch", self._lang, n=self._label.max_items)
        return t(
            "backlog.chain_continue", self._lang,
            n=summary.continues, max=summary.max_continues, project=project,
            open=summary.open_items, batch=batch,
            settings=self._label.render(t, self._lang),
        )

    def stop_text(self, summary: ChainSummary, project: str) -> str:
        from ...i18n import t

        totals = summary.totals
        text = t(
            "backlog.chain_done", self._lang,
            project=project,
            runs=summary.runs, n=summary.continues, max=summary.max_continues,
            completed=totals.get("completed", 0), total=totals.get("total", 0),
            failed=totals.get("failed", 0),
            reason=self.stop_reason(summary),
        )
        return text + self.leftover_text(summary)

    def leftover_text(self, summary: ChainSummary) -> str:
        """EXEC-UNFINISHED-LEDGER-1: kalan maddeler kimlik + tek kelimelik nedenle (ilk 15, sonra "… +N")."""
        from ...i18n import t

        labels = summary.leftover_labels
        if not labels:
            return ""
        shown = ", ".join(f"{item_id} ({label})" for item_id, label in labels[:LEFTOVER_LIST_LIMIT])
        rest = len(labels) - LEFTOVER_LIST_LIMIT
        if rest > 0:
            shown += f" … +{rest}"
        return "\n" + t("backlog.chain_leftover_list", self._lang, n=len(labels), items=shown.replace("`", "'"))

    def stop_reason(self, summary: ChainSummary) -> str:
        from ...i18n import t

        if summary.stop is None:
            return ""
        return t(
            _STOP_KEYS[summary.stop], self._lang,
            n=summary.continues, max=summary.max_continues,
            open=summary.open_items, leftover=summary.leftover,
            detail=summary.detail.replace("`", "'") or "-",
        )

    # ── Yan etkiler (best-effort) ────────────────────────────────────────

    async def _write_progress(self, summary: ChainSummary) -> None:
        store = ProgressStore.reopen(self._progress_path)
        if store is None:
            logger.debug("ChainMessenger: ilerleme dosyası yok (%s) — zincir durumu yazılmadı", self._progress_path)
            return
        await store.update(chain=summary.to_dict())

    async def _send(self, text: str) -> None:
        try:
            from ...adapters.messenger import get_messenger
            from ...config import settings

            await get_messenger().send_text(settings.owner_id, text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ChainMessenger: zincir bildirimi gönderilemedi: %s", exc)
