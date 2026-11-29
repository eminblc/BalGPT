"""EXEC-QUEUE-COMMIT-FAIL-1 — her birleştirmeden önce "ana klon temiz mi" denetimi.

git, index'i HEAD'den farklı bir depoda birleştirmeyi başlatmaz ("Your local changes … would be
overwritten by merge"); kirli dosyaya dokunan dal için de öyle. Eskiden bu "çakışma" sayılıyor, dal
birleştirme ajanına gidiyor, o da aynı nedenle düşünce madde `⚠️ birleştirilemedi` oluyordu — 2026-11-28
olayında bir kuyruk commit'inin reddi 12 dalı böyle düşürdü.

Kapı: index'te sahnelenmiş HERHANGİ bir yol ya da executor'ın defter dosyaları dışında commit'lenmemiş
izlenen bir değişiklik varsa birleştirme denenmez, koşu nedeniyle durdurulur (`RunAbort`) ve dal
"⏸ birleştirme bekliyor" kalır — çağıran `MergeStatus.DIRTY`'yi "birleştirilemedi" saymaz. Defter
dosyalarının (`[~]`/⏸ işaretleri) commit'lenmemiş olması normaldir: madde dalları onlara dokunmaz.
"""
from __future__ import annotations

import logging
from pathlib import Path

from ._failures import RunAbort
from ._git import GitClient
from ._queue import CheckoutCommitter

logger = logging.getLogger(__name__)

_LISTED_PATHS = 5


def _listing(paths: set[str]) -> str:
    shown = sorted(paths)[:_LISTED_PATHS]
    more = len(paths) - len(shown)
    return ", ".join(shown) + (f" (+{more})" if more > 0 else "")


class CleanCheckoutGate:
    """Ana klon birleştirmeye hazır değilse nedenini döndürür ve koşuyu durdurur."""

    def __init__(self, git: GitClient, root: Path, committer: CheckoutCommitter, abort: RunAbort) -> None:
        self._git = git
        self._root = root
        self._committer = committer
        self._abort = abort
        self._halted = ""

    @property
    def blocked(self) -> bool:
        """Bu koşuda ana klon yüzünden birleştirmeler durdu mu (koşu bu nedenle abort edildi)."""
        return bool(self._halted)

    def halt(self, reason: str) -> None:
        """Ana klon birleştirmeye uygun değil: koşuyu durdur; bundan sonra hiçbir dal birleştirilmez (⏸ kalır)."""
        self._halted = self._halted or reason
        self._abort.trigger(reason)

    async def blocking_reason(self) -> str:
        """Boş → temiz; dolu → birleştirme yapılmaz, koşu bu nedenle durur (durduysa hep dolu)."""
        if self._halted:
            return self._halted
        reason = await self._inspect()
        if reason:
            logger.error("CleanCheckoutGate: %s — birleştirme yapılmadı, koşu durduruluyor", reason)
            self.halt(f"{reason} — birleştirmeler durduruldu, dallar korunuyor")
        return self._halted

    async def _inspect(self) -> str:
        staged = await self._committer.staged_paths()
        dirty = await self._git.dirty_paths(self._root)
        if staged is None or dirty is None:
            return "ana klonun durumu okunamadı (git status/diff hatası)"
        if staged:
            return f"ana klonda sahnelenmiş değişiklik var: {_listing(staged)}"
        foreign = dirty - self._committer.own_paths()
        if foreign:
            return f"ana klonda commit'lenmemiş değişiklik var: {_listing(foreign)}"
        return ""
