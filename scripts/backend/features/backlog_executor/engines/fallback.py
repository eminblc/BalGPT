"""EXEC-ENGINE-FALLBACK-001 — ana motor kotaya / kimlik hatasına takılınca yedek motora geçiş.

Proje ayarı `metadata.executor_engine.fallbackEngine` (varsayılan KAPALI) verilmişse
koşu, ana motordan gelen bir kota (limit_hit) ya da kimlik (401 / CLI OAuth bozuk)
hatasında durmak — ya da kotanın sıfırlanmasını beklemek — yerine:

  1. motoru BİR KEZ yedeğe çevirir (`EngineDispatcher.switch_to`); sonraki bütün
     maddeler (ve birleştirme ajanı) yedek motorla koşar,
  2. geçişi dinleyicilere bildirir (Telegram + ilerleme dosyasına motor adı),
  3. hatayı alan maddeyi yedek motorda BAŞTAN dener — worktree modunda yarım dal
     atılır ve madde taban daldan taze bir dalda başlar (`WorktreeRun._process_item`
     yeniden deneme kuralı; aynı worktree durumu devralınmaz). Madde sayacına yazılmaz.

Yedek motordan gelen hata ya da başka nedenler (ağ, süre aşımı, kurulu değil) bugünkü
kapıya (`FaultGate` / `NoFaultWait`) aynen gider — yedek kapalıyken davranış değişmez.

Decorator: `FaultGatePort`'u sarar; koşu gövdeleri (eski yol, worktree, birleştirme)
değişmeden aynı `should_retry` / `guard` yüzünü görür.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Awaitable, Callable

from .._failures import BridgeOutcome, FailureCause, FailureVerdict, RunAbort
from .._fault_wait import FaultGatePort
from .dispatcher import EngineDispatcher
from .selection import EngineSelection

logger = logging.getLogger(__name__)

#: Yedek motora geçiren nedenler. Diğerleri (ağ, süre, kurulu değil) yedekle düzelmez
#: ya da zaten beklenir — bugünkü kapıya gider.
FALLBACK_CAUSES: frozenset[FailureCause] = frozenset({FailureCause.QUOTA, FailureCause.AUTH})


@dataclass(frozen=True)
class EngineSwitch:
    """Bir motor geçişi — dinleyicilere iletilir."""

    from_engine: str
    to: EngineSelection
    cause: FailureCause
    subject: str   # geçişi tetikleyen madde / birleştirme kimliği


SwitchListener = Callable[[EngineSwitch], Awaitable[None]]


class FallbackGate:
    """`FaultGatePort` sarmalayıcısı: kota / kimlik hatasında yedek motora geç ve yeniden dene."""

    def __init__(
        self,
        *,
        inner: FaultGatePort,
        dispatcher: EngineDispatcher,
        fallback: EngineSelection,
        abort: RunAbort,
        listeners: tuple[SwitchListener, ...] = (),
    ) -> None:
        self._inner = inner
        self._dispatcher = dispatcher
        self._fallback = fallback
        self._abort = abort
        self._listeners = listeners
        self.switches: list[EngineSwitch] = []

    async def wait_until_open(self) -> None:
        await self._inner.wait_until_open()

    def _wants_fallback(self, verdict: FailureVerdict | None, subject: str) -> bool:
        return (
            verdict is not None
            and verdict.aborts_run
            and verdict.cause in FALLBACK_CAUSES
            and not self._abort.triggered
            # Hata yedek motordan geldiyse ikinci bir yedek yok — bugünkü kapı karar verir.
            and self._dispatcher.served_by(subject) != self._fallback.engine_id
        )

    async def should_retry(self, verdict: FailureVerdict | None, subject: str) -> bool:
        if not self._wants_fallback(verdict, subject):
            return await self._inner.should_retry(verdict, subject)
        assert verdict is not None
        if self._dispatcher.current.engine_id != self._fallback.engine_id:
            # Await yok: eşzamanlı işçilerden yalnız ilki geçişi yapar ve bildirir; ana
            # motordan hata alan diğerleri yalnız maddelerini yedekte yeniden dener.
            switch = EngineSwitch(
                from_engine=self._dispatcher.current.engine_id,
                to=self._fallback,
                cause=verdict.cause,
                subject=subject,
            )
            self._dispatcher.switch_to(self._fallback)
            self.switches.append(switch)
            logger.warning(
                "Backlog motor geçişi: %s → %s (%s, %s) — %s",
                switch.from_engine, self._fallback.label, verdict.cause.value, subject, verdict.reason,
            )
            await self._notify(switch)
        return True

    async def _notify(self, switch: EngineSwitch) -> None:
        for listener in self._listeners:
            try:
                await listener(switch)
            except Exception:  # noqa: BLE001 — bildirim geçişi bozmasın
                logger.exception("Backlog motor geçişi bildirimi başarısız")

    async def guard(
        self,
        subject: str,
        attempt: Callable[[], Awaitable[BridgeOutcome]],
        before_retry: Callable[[], Awaitable[None]] | None = None,
    ) -> BridgeOutcome:
        while True:
            outcome = await attempt()
            if outcome.ok or not await self.should_retry(outcome.verdict, subject):
                return outcome
            if before_retry is not None:
                await before_retry()
