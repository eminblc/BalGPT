"""EXEC-UNFINISHED-LEDGER-1 — bitmeyenler defterinin runner'a bağlantısı (BACKLOG okuma + dosya).

Karar saf politikada (`_unfinished.UnfinishedPolicy`); burada yalnız:
  * :class:`UnfinishedGate` — BACKLOG'daki açık maddeleri ve "birleşti mi?" sorusunu (`BacklogMergeState`)
    politikaya verir, defteri okur/yazar.
  * :class:`UnfinishedPreview` — başlatmadan önce "kim dışarıda, seçilecek madde kalıyor mu?" özeti;
    iç uç, runner ve executor skill'inin yoklaması aynı sonucu görür.
  * :func:`unfinished_retry_days` — `BACKLOG_UNFINISHED_RETRY_DAYS` ayarı (alan yoksa varsayılan).
"""
from __future__ import annotations

import logging
import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ._unfinished import (
    BlockedReport,
    Deferral,
    IncludeSpec,
    UnfinishedEntry,
    UnfinishedLedgerStore,
    UnfinishedPolicy,
)
from ._work_queue import BacklogMergeState
from .parser import BacklogParser

logger = logging.getLogger(__name__)

DEFAULT_RETRY_DAYS = 7


def unfinished_retry_days(settings: object) -> int:
    """`BACKLOG_UNFINISHED_RETRY_DAYS`; ayarı taşımayan nesne (test sahtesi, eski kurulum) → varsayılan."""
    raw = getattr(settings, "backlog_unfinished_retry_days", DEFAULT_RETRY_DAYS)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return DEFAULT_RETRY_DAYS
    return max(0, raw)


def ledger_path(progress_path: Path, project_id: str) -> Path:
    """Defter ilerleme dosyasının yanında durur (`data/backlog_unfinished_<proje>.json`)."""
    return progress_path.with_name(f"backlog_unfinished_{project_id}.json")


class UnfinishedGate:
    """Bir projenin defteri + BACKLOG'u: başlarken değerlendir, bitince işle."""

    def __init__(self, store: UnfinishedLedgerStore, policy: UnfinishedPolicy, backlog: Path) -> None:
        self._store = store
        self._policy = policy
        self._backlog = backlog

    def _open_texts(self) -> dict[str, str]:
        texts: dict[str, str] = {}
        for item in BacklogParser().get_pending_items(self._backlog, ""):
            texts.setdefault(item["item_id"], item["text"])
        return texts

    def evaluate(self, include: IncludeSpec, now: float | None = None) -> Deferral:
        entries = self._store.load()
        if not entries:
            return Deferral()
        return self._policy.evaluate(
            entries, self._open_texts(), BacklogMergeState(self._backlog).is_merged,
            time.time() if now is None else now, include,
        )

    def settle(
        self, blocked: Mapping[str, BlockedReport], chain_id: str, now: float | None = None,
    ) -> dict[str, UnfinishedEntry]:
        """Koşu sonu: kapananlar düşer, engelli dönüp açık kalanlar yazılır. Değişiklik yoksa dosyaya dokunulmaz."""
        entries = self._store.load()
        if not entries and not blocked:
            return {}
        updated = self._policy.settle(
            entries, blocked, self._open_texts(), BacklogMergeState(self._backlog).is_merged,
            time.time() if now is None else now, chain_id,
        )
        if updated != entries:
            self._store.save(updated)
        return updated


@dataclass(frozen=True)
class UnfinishedPreview:
    """Başlatma öncesi özet: dışarıda kalanlar (bu koşunun süzgecine girenler) + seçilecek maddeler."""

    deferral: Deferral = field(default_factory=Deferral)
    selectable_ids: tuple[str, ...] = ()

    @classmethod
    def build(cls, deferral: Deferral, candidate_ids: Collection[str], selectable_ids: Collection[str]) -> "UnfinishedPreview":
        """`candidate_ids`: dışlama olmadan seçilecek maddeler — süzgeç (prefix) dışındaki defter satırı sayılmaz."""
        relevant = {item_id: entry for item_id, entry in deferral.deferred.items() if item_id in candidate_ids}
        released = {item_id: why for item_id, why in deferral.released.items() if item_id in candidate_ids}
        return cls(Deferral(relevant, released), tuple(selectable_ids))

    @property
    def nothing_to_run(self) -> bool:
        """Açık madde var ama hepsi defterde: koşu başlamaz."""
        return bool(self.deferral.deferred) and not self.selectable_ids

    def to_payload(self) -> dict:
        return {
            "deferred_unfinished": self.deferral.to_list(),
            "released_unfinished": {item_id: why.value for item_id, why in self.deferral.released.items()},
            "selectable": len(self.selectable_ids),
        }


def blocked_reports(payload: object) -> dict[str, BlockedReport]:
    """Koşu sonucundaki `agent_blocked_items` alanı → rapor nesneleri."""
    if not isinstance(payload, Mapping):
        return {}
    return {str(item_id): BlockedReport.from_payload(data) for item_id, data in payload.items()}
