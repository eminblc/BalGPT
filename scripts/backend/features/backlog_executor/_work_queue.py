"""EXEC-WT-1 — Worktree modunun paylaşılan iş kuyruğu + sıralı madde (⛔) kuralı.

Slotlar tek bir kuyruktan madde çeker (yük dengelenir). Kurallar (owner,
2026-09-28 — "hiçbir madde iki kez koşmaz"):

  * Kuyruk koşu başında BİR kez, ayrıştırılmış bekleyen maddelerden kurulur;
    aynı ID iki satırda geçiyorsa yalnız ilki alınır (uyarı loglanır).
  * `claim()` atomiktir (kuyruk kilidi altında pop); bir madde bir kez
    alındıktan sonra bir daha hiçbir slota verilmez.
  * EXEC-QUEUE-READY-SCAN-1 (2026-10-27): slot iş isterken kuyruğu BAŞTAN SONA tarar ve
    öncülü hazır olan İLK maddeyi alır; hazır olmayan madde yerinde kalır, kuyruğun başını
    tıkamaz (eski kural — "ikinci kez öne gelen hazır olmayan madde başa geri konup
    beklenir" — arkadaki hazır maddeleri de bekletiyordu: 2026-10-27 koşusunda 8 slotun 6'sı
    boşken öncülü bitmiş 4 madde dağıtılmadı). Kuyruk sırası korunur (öncüller önde).
  * Hazır madde yoksa ve koşan madde varsa slot bekler; bir madde bittiğinde (dalı
    birleştikten sonra — `finished()`) bekleyenler uyanır ve kuyruğu yeniden tarar: öncülü
    birleşen bağımlı iş aynı anda başlar.
  * Hazır madde yoksa ve HİÇBİR madde koşmuyorsa kalan maddeler bu koşuda atlanır
    (`skipped`, BACKLOG'a hiç dokunulmaz → deneme sayacına yazılmaz).
  * EXEC-MERGE-WORKER-1: dalı birleştirme çalışanını bekleyen madde "koşuyor" sayılır — `finished()`
    ancak karar verilince çağrılır, sahiplenilen dallar `hold()` ile aynı sayaca girer. İşçi, bağımlı
    madde birleşmeyi bekliyorken çıkmaz; karar gelince uyanıp o maddeyi aynı geçişte alır.

EXEC-ITEM-DEPS-1 (2026-11-04) — beyanlı bağımlılıklar `_dependencies.py`'de çözülür; bu kuyruk onu
`QueuePolicy` olarak enjekte alır:

  * Engelli madde (`block_reason` dolu) kuyruktan ajan başlatılmadan düşer, `on_blocked` kaydeder;
    bu madde `skipped`'a girmez.
  * Beklemek zorunda kalmış madde, bağımlılığı birleşince sırada ÖNE alınır (`had_to_wait`).

Bağımlılığın hazır olup olmadığı ANA BACKLOG dosyasından okunur (`BacklogMergeState`): `[x]` →
birleşti; `[ ]` / `[~]` / `[!]` / "⏸ birleştirme bekliyor" → birleşmedi; dosyada hiç yoksa
(arşivlenmiş/silinmiş) birleşmiş sayılır.
"""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Protocol

from ._dependencies import order_by_predecessors, required_predecessors  # noqa: F401 — geriye dönük dışa vurum
from ._formats import (
    BacklogItem,
    _COMPLETED_HEADING_RE,
    _TABLE_ROW_RE,
    _find_id,
    has_merge_marker,
)

logger = logging.getLogger(__name__)


class BacklogMergeState:
    """Kimlik taban dala birleşmiş mi? ANA BACKLOG'dan okunur; dosya değişmedikçe yeniden okunmaz.

    Worktree modunda `[x]` ancak birleştirmeden sonra yazılır, seri yolda madde zaten ana
    checkout'ta commit'lenir — yani `[x]` "kod taban dalda" demektir. Tablo formatında tamamlanan
    satır silinir; yine de `✅`/`Tamamlan…` bölümündeki satır bitmiş sayılır.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._stamp: tuple[int, int, int] | None = None
        self._merged: dict[str, bool] | None = None

    def is_merged(self, item_id: str) -> bool:
        states = self._states()
        return False if states is None else states.get(item_id, True)

    def _states(self) -> dict[str, bool] | None:
        try:
            stat = self._path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
            if stamp != self._stamp or self._merged is None:
                self._merged = self._parse(self._path.read_text(encoding="utf-8").splitlines())
                self._stamp = stamp
        except OSError:
            return None
        return self._merged

    @staticmethod
    def _parse(lines: list[str]) -> dict[str, bool]:
        states: dict[str, bool] = {}
        in_completed = False
        for line in lines:
            if line.startswith("## "):
                in_completed = bool(_COMPLETED_HEADING_RE.match(line))
            elif line.startswith("- ["):
                item_id = _find_id(line)
                if item_id:
                    states.setdefault(item_id, line.startswith("- [x]") and not has_merge_marker(line))
            else:
                table = _TABLE_ROW_RE.match(line)
                if table:
                    states.setdefault(table.group(2), in_completed and not table.group(1))
        return states


def dedupe_items(items: list[BacklogItem]) -> list[BacklogItem]:
    """Aynı item_id'nin yalnız ilk geçtiği satırı tut (uyarıyla)."""
    seen: set[str] = set()
    unique: list[BacklogItem] = []
    for item in items:
        if item["item_id"] in seen:
            logger.warning(
                "Backlog executor: %s BACKLOG'da birden çok kez geçiyor (satır %d) — "
                "yalnız ilk satır işlenecek",
                item["item_id"], item["line_no"] + 1,
            )
            continue
        seen.add(item["item_id"])
        unique.append(item)
    return unique


@dataclass
class ClaimResult:
    """`claim()` sonucu: dağıtılacak madde (yoksa None) + bu çağrıda atlananlar."""

    item: BacklogItem | None
    skipped: list[BacklogItem] = field(default_factory=list)


class QueuePolicy(Protocol):
    """EXEC-ITEM-DEPS-1: kuyruğun bağımlılık kararları için bağlandığı port (`DependencyRun`)."""

    def block_reason(self, item: BacklogItem) -> str:
        """Madde bu koşuda çalışamayacaksa neden; yoksa "". """

    def had_to_wait(self, item: BacklogItem) -> bool:
        """Madde bağımlılığını beklemek zorunda kaldı mı (hazır olunca öne alınır)."""

    def on_blocked(self, item: BacklogItem, reason: str) -> Awaitable[None]:
        """Madde ajan başlatılmadan engellendi; kaydet."""


class WorkQueue:
    """Slotların paylaştığı tek kuyruk — madde başına en çok bir dağıtım."""

    def __init__(
        self,
        items: list[BacklogItem],
        is_ready: Callable[[BacklogItem], bool],
        policy: QueuePolicy | None = None,
    ) -> None:
        self._pending: deque[BacklogItem] = deque(dedupe_items(items))
        self._is_ready = is_ready
        self._policy = policy
        self._claimed: set[str] = set()
        self._waiting_logged: set[str] = set()
        self._in_flight = 0
        self._cond = asyncio.Condition()

    @property
    def claimed(self) -> frozenset[str]:
        return frozenset(self._claimed)

    @property
    def pending_ids(self) -> list[str]:
        return [item["item_id"] for item in self._pending]

    def _ready(self, item: BacklogItem) -> bool:
        try:
            return bool(self._is_ready(item))
        except Exception as exc:  # noqa: BLE001
            logger.warning("WorkQueue: %s hazırlık kontrolü başarısız — %s", item["item_id"], exc)
            return False

    def _released_first(self, item: BacklogItem) -> bool:
        if item["item_id"] in self._waiting_logged:
            return True
        return self._policy is not None and self._policy.had_to_wait(item)

    def _take_first_ready(self) -> BacklogItem | None:
        """Kuyruktaki hazır İLK maddeyi çıkarıp döndürür; sıra korunur.

        Bağımlılığını bekleyip serbest kalan madde önce gelir (EXEC-ITEM-DEPS-1); bekleyen
        madde başa geçmez, yalnız hazırsa alınır — arkadaki hazır maddeleri bekletmez.
        """
        for released_only in (True, False):
            for index, item in enumerate(self._pending):
                if item["item_id"] in self._claimed:
                    continue
                if released_only and not self._released_first(item):
                    continue
                if self._ready(item):
                    del self._pending[index]
                    return item
                if item["item_id"] not in self._waiting_logged:
                    self._waiting_logged.add(item["item_id"])
                    logger.info("WorkQueue: %s öncülü bitmedi — öncülü birleşince alınacak", item["item_id"])
        return None

    async def _drop_blocked(self) -> None:
        """EXEC-ITEM-DEPS-1: çalışamayacak maddeler ajan başlatılmadan kuyruktan düşer."""
        if self._policy is None:
            return
        keep: deque[BacklogItem] = deque()
        dropped: list[tuple[BacklogItem, str]] = []
        for item in self._pending:
            reason = self._policy.block_reason(item)
            if reason:
                dropped.append((item, reason))
            else:
                keep.append(item)
        self._pending = keep
        for item, reason in dropped:
            self._claimed.add(item["item_id"])
            try:
                await self._policy.on_blocked(item, reason)
            except Exception:  # noqa: BLE001 — kayıt hatası kuyruğu durdurmasın
                logger.exception("WorkQueue: %s engelli kaydı yazılamadı", item["item_id"])

    def _drop_claimed(self) -> None:
        """Savunma: kuyrukta zaten dağıtılmış kimlik kalmışsa temizle."""
        self._pending = deque(i for i in self._pending if i["item_id"] not in self._claimed)

    async def claim(self, stop: Callable[[], bool] = lambda: False) -> ClaimResult:
        """Öncülü hazır sıradaki maddeyi atomik olarak al.

        Kilit (koşul değişkeni) altında tara → hazır olanı çıkar → sahiplen tek adımdır;
        iki slot aynı maddeyi asla alamaz. Hazır madde yoksa ve bir madde koşuyorsa
        biri bitene kadar beklenir ve kuyruk yeniden taranır; hiçbir şey koşmuyorsa
        kalan maddeler bu koşuda atlanır. Engelli maddeler taramadan önce düşer (hiçbiri `skipped`
        değildir; `QueuePolicy.on_blocked` kaydeder).

        Args:
            stop: True dönerse (iptal / koşu iptali) yeni madde verilmez.
        """
        async with self._cond:
            skipped: list[BacklogItem] = []
            while not stop():
                self._drop_claimed()
                await self._drop_blocked()
                if not self._pending:
                    break
                item = self._take_first_ready()
                if item is not None:
                    self._claimed.add(item["item_id"])
                    self._in_flight += 1
                    return ClaimResult(item, skipped)
                if self._in_flight > 0:
                    await self._cond.wait()
                    continue
                while self._pending:
                    left = self._pending.popleft()
                    self._claimed.add(left["item_id"])   # bir daha dağıtılmaz
                    skipped.append(left)
                    logger.info("WorkQueue: %s öncülü bu koşuda bitmedi — atlandı", left["item_id"])
            return ClaimResult(None, skipped)

    def hold(self) -> None:
        """Kuyruk dışından süren bir iş (sahiplenilen dal) var: `finished()` gelene dek slotlar bekler."""
        self._in_flight += 1

    async def finished(self, item_id: str) -> None:
        """Dağıtılan madde bitti — bekleyen slotları uyandır."""
        async with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            self._cond.notify_all()
