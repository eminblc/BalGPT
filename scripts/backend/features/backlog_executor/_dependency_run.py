"""EXEC-ITEM-DEPS-1 — saf bağımlılık çözücüsünü bir koşunun yan etkilerine bağlar.

`_dependencies.DependencyResolver` karar verir; `DependencyRun` kararı uygular: kuyruğa politika
olarak takılır (`WorkQueue.QueuePolicy`), engelli maddeyi kaydeder (`_blocked`), `waiting_on` ve
özet alanlarını ilerleme dosyasına yazar. Seri ve worktree kipleri aynı sınıfı kullanır; seri kipin
işçi döngüsü de burada (`pump_items`), `runner.py` yalnız bağlar.

`ChainDependencyProbe` otomatik devam zincirinin bağımlılık sorularını yanıtlar
(`_auto_continue.ChainDependencyPort`).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from pathlib import Path

from ._blocked import BlockedItemRecorder
from ._dependencies import DependencyResolver
from ._formats import BacklogItem
from ._progress import ProgressStore
from ._work_queue import BacklogMergeState, WorkQueue

logger = logging.getLogger(__name__)

# Telegram mesajında dry-run sırası bu kadar kimlikle sınırlı (ilerleme dosyasında tamamı var).
_MAX_ORDER_IDS = 40


class DependencyRun:
    """Tek koşunun bağımlılık durumu: kim bekliyor, kim engellendi, kime ajan verildi."""

    def __init__(
        self,
        resolver: DependencyResolver,
        *,
        file_lock: asyncio.Lock,
        progress: ProgressStore,
        comments_path: Path | None,
        recorder: BlockedItemRecorder | None = None,
    ) -> None:
        self._resolver = resolver
        self._file_lock = file_lock
        self._progress = progress
        self._comments_path = comments_path
        self._recorder = recorder or BlockedItemRecorder()
        self._blocked: list[str] = []
        self._dispatched: set[str] = set()

    @classmethod
    def create(
        cls,
        items: Iterable[BacklogItem],
        *,
        backlog_path: Path,
        file_lock: asyncio.Lock,
        progress: ProgressStore,
        comments_path: Path | None,
        in_run: Iterable[str] = (),
        unmerged: Iterable[str] = (),
    ) -> DependencyRun:
        resolver = DependencyResolver(
            items, BacklogMergeState(backlog_path).is_merged, in_run=in_run, unmerged=unmerged,
        )
        return cls(resolver, file_lock=file_lock, progress=progress, comments_path=comments_path)

    # ── Koşu başı ───────────────────────────────────────────────────────

    async def open(self, items: list[BacklogItem]) -> list[BacklogItem]:
        """Şimdiden çalışamayacak maddeleri kaydet (döngü, seçilmemiş bağımlılık); kalanı döndür.

        Slot sayısı ve worktree kurulumu ajan alacak maddelere göre yapılsın diye dağıtımdan önce
        çağrılır. Bağımlılık yazmayan backlog'da hiçbir alan yazılmaz.
        """
        if not self._resolver.has_dependencies:
            return items
        await self._progress.update(dependency_plan={
            "order": [item["item_id"] for item in items],
            "dependencies": {
                item["item_id"]: list(self._resolver.dependencies_of(item["item_id"]))
                for item in items if self._resolver.dependencies_of(item["item_id"])
            },
        })
        runnable: list[BacklogItem] = []
        for item in items:
            reason = self.block_reason(item)
            if reason:
                await self.on_blocked(item, reason)
            else:
                runnable.append(item)
        await self.publish([item["item_id"] for item in runnable])
        return runnable

    def queue(self, items: list[BacklogItem]) -> WorkQueue:
        return WorkQueue(items, is_ready=self.is_ready, policy=self)

    # ── QueuePolicy + hazırlık ──────────────────────────────────────────

    def is_ready(self, item: BacklogItem) -> bool:
        return self._resolver.verdict(item["item_id"]).ready

    def block_reason(self, item: BacklogItem) -> str:
        return self._resolver.verdict(item["item_id"]).blocked

    def had_to_wait(self, item: BacklogItem) -> bool:
        return item["item_id"] in self._resolver.waited

    async def on_blocked(self, item: BacklogItem, reason: str) -> None:
        self._blocked.append(item["item_id"])
        await self._recorder.record_unstarted(
            item, reason, file_lock=self._file_lock, progress=self._progress,
            comments_path=self._comments_path,
        )

    # ── Koşu içi ────────────────────────────────────────────────────────

    def claimed(self, item_id: str) -> None:
        """Maddeye slot verildi: artık "denenmiş" sayılır (zincir bu listeyi okur)."""
        self._dispatched.add(item_id)

    async def finished(self, queue: WorkQueue, item_id: str, *, merged: bool) -> None:
        """Maddenin kaderi belli: birleşmediyse bağımlıları engellenir; bekleyen slotlar uyanır.

        EXEC-MERGE-WORKER-1: dalı birleştirme çalışanında olan madde için karar gelince çağrılır.
        """
        if not merged:
            self._resolver.mark_unmerged(item_id)
        await queue.finished(item_id)
        await self.publish(queue.pending_ids)

    async def publish(self, item_ids: Sequence[str]) -> None:
        """`waiting_on` + `dependency_waited` (yalnız bağımlılık varken yazılır)."""
        if not self._resolver.has_dependencies:
            return
        await self._progress.update(
            waiting_on=self._resolver.waiting_map(item_ids),
            dependency_waited=len(self._resolver.waited),
        )

    async def close(self) -> None:
        """Koşu kapanışı: bekleyen liste temizlenir."""
        await self.publish(())

    # ── Koşu sonu ───────────────────────────────────────────────────────

    @property
    def blocked_ids(self) -> tuple[str, ...]:
        return tuple(self._blocked)

    @property
    def waited_count(self) -> int:
        return len(self._resolver.waited)

    def dispatched_ids(self, items: Iterable[BacklogItem]) -> list[str]:
        """Ajan verilen maddeler — bekletilen / engellenen madde zincirde "denenmiş" sayılmaz."""
        return [item["item_id"] for item in items if item["item_id"] in self._dispatched]

    def agent_blocked(self) -> dict[str, list[str]]:
        """`STATUS: blocked` dönüp bağımlılığı beyanlı maddeler → bağımlılıkları."""
        own = set(self._blocked)
        result: dict[str, list[str]] = {}
        for entry in self._progress.snapshot().get("blocked_items") or []:
            item_id = entry.get("item")
            deps = self._resolver.dependencies_of(item_id)
            if item_id not in own and deps:
                result[item_id] = list(deps)
        return result

    def agent_blocked_reports(self) -> dict[str, dict]:
        """EXEC-UNFINISHED-LEDGER-1: ajanı `STATUS: blocked` dönen bütün maddeler → gerekçe + beyanlı bağımlılıklar.

        Ajan başlatılmadan engellenenler (bağımlılık birleşmedi, döngü …) dahil değildir: onlar denenmedi.
        """
        own = set(self._blocked)
        reports: dict[str, dict] = {}
        for entry in self._progress.snapshot().get("blocked_items") or []:
            item_id = entry.get("item")
            if item_id and item_id not in own:
                reports[item_id] = {
                    "reason": str(entry.get("reason") or ""),
                    "dependencies": list(self._resolver.dependencies_of(item_id)),
                }
        return reports

    def summary_lines(
        self, translate: Callable[..., str], lang: str, *, dry_run: bool = False,
    ) -> list[str]:
        """Kapanış bildirimi: "bağımlılık bekledi: N" satırı; kuru çalışmada ayrıca sıra."""
        lines: list[str] = []
        if self.waited_count or self._blocked:
            lines.append(translate(
                "backlog.dependency_summary", lang, waited=self.waited_count, blocked=len(self._blocked),
            ))
        order = (self._progress.snapshot().get("dependency_plan") or {}).get("order") or []
        if dry_run and order:
            shown = " → ".join(order[:_MAX_ORDER_IDS])
            if len(order) > _MAX_ORDER_IDS:
                shown += f" → … +{len(order) - _MAX_ORDER_IDS}"
            lines.append(translate("backlog.dependency_order", lang, order=shown))
        return lines


async def pump_items(
    deps: DependencyRun,
    items: list[BacklogItem],
    workers: int,
    execute: Callable[[BacklogItem], Awaitable[object]],
    stop: Callable[[], bool],
) -> dict[str, object]:
    """Seri yolun (worktree dışı) işçi döngüsü: aynı kuyruk, aynı çözücü; sonuç madde başına.

    `execute`'un sonucu `True` ise madde birleşmiş sayılır (seri yolda doğrudan ana checkout'a
    commit'lenir). İstisna sonuca yazılır, işçiyi öldürmez.
    """
    queue = deps.queue(items)
    results: dict[str, object] = {}

    async def worker() -> None:
        while True:
            claim = await queue.claim(stop=stop)
            if claim.item is None:
                return
            item_id = claim.item["item_id"]
            deps.claimed(item_id)
            outcome: object = None
            try:
                outcome = await execute(claim.item)
            except Exception as exc:  # noqa: BLE001 — çağıran başarısız sayar
                outcome = exc
            finally:
                results[item_id] = outcome
                await deps.finished(queue, item_id, merged=outcome is True)

    tasks = (worker() for _ in range(max(1, min(workers, len(items)))))
    for outcome in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(outcome, Exception):
            logger.error("Backlog seri yol: işçi beklenmedik biçimde sonlandı: %r", outcome)
    return results


class ChainDependencyProbe:
    """Zincirin sorduğu iki soru: bu kimlikler birleşti mi, sıradaki koşuda kim çalışamayacak?"""

    def __init__(
        self,
        locate_backlog: Callable[[], Awaitable[Path | None]],
        select: Callable[[Path, frozenset[str]], list[BacklogItem]],
    ) -> None:
        self._locate = locate_backlog
        self._select = select

    async def merged(self, item_ids: Collection[str]) -> set[str]:
        path = await self._locate()
        if path is None:
            return set()
        state = BacklogMergeState(path)
        return {item_id for item_id in item_ids if state.is_merged(item_id)}

    async def stuck(self, exclude: frozenset[str]) -> set[str]:
        """Bir sonraki koşuda ajan almadan engellenecek maddeler — tek başına devam sebebi değildir."""
        path = await self._locate()
        if path is None:
            return set()
        items = self._select(path, exclude)
        resolver = DependencyResolver(items, BacklogMergeState(path).is_merged, unmerged=exclude)
        return {item["item_id"] for item in items if resolver.verdict(item["item_id"]).blocked}
