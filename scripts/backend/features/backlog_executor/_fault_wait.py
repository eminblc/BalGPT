"""EXEC-NET-RESILIENCE-1 — Kısa bağlantı kopmasında koşu iptal olmaz, bekler.

Olay (2026-10-13 gecesi): sunucunun interneti ~5 dk koptu; o an çalışan üç madde
aynı saniyede Bridge'den HTTP 500 aldı, ilk altyapı hatası koşuyu iptal etti
(AUDIT-004) ve gecenin geri kalanı boşa gitti (33 madde denenmedi, birleştirme
ajanı çalışamadı).

Yeni davranış: Bridge çağrısı GEÇİCİ bir altyapı hatasıyla dönünce
(`FailureVerdict.transient` — ayırt edilemeyen 5xx, Bridge'e ulaşılamama, Bridge
doygun) koşu **bekleme durumuna** geçer:

  * yeni madde dağıtılmaz (`FaultGate.wait_until_open`); o an sorunsuz çalışan
    maddeler dokunulmadan sürer;
  * hatayı alan madde deneme sayacına yazılmaz, bağlantı dönünce yeniden denenir
    (`FaultGate.should_retry` → True). Worktree modunda yarım dal atılır ve madde
    taban daldan baştan başlar — yarım dalın üstüne ikinci ajan salınmaz;
  * bağlantı yoklanır (`ConnectivityProbe` portu): önce hemen, sonra ~30 sn'den
    başlayıp artan aralıklarla. Yoklama geçince koşu sürer.

Sınırlar (sonsuz döngü olmasın — karar :class:`FaultWaitPolicy`'de, saf):

  * toplam bekleme bütçesi `BACKLOG_FAULT_WAIT_SECONDS` (varsayılan 900 = 15 dk;
    0 = bekleme yok, özellikten önceki davranış);
  * koşu başına en çok 5 bekleme (ilk yoklaması geçen, hiç beklenmeyen hata sayılmaz);
  * aynı madde bağlantı döndükten sonra art arda 2 kez daha altyapı hatası alırsa
    iptal — sorun bağlantı değildir;
  * beklenmeyen nedenler (kimlik, kota, süre aşımı, sınıflandırılmamış) → hemen
    iptal; kullanıcının iptali bekleme sırasında da hemen işler.

Sınır aşılırsa koşu eskisi gibi altyapı hatasıyla iptal edilir; gerekçe neden
beklenmediğini de taşır.

SRP/DIP: bu modülde I/O yoktur. Yoklama, saat/uyku, iptal bayrağı ve bildirim
dışarıdan verilir (runner bağlar, testte sahtesi kullanılır).
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Protocol

from ._failures import BridgeOutcome, FailureCause, FailureVerdict, RunAbort
from ._quota_wait import QuotaWaitConfig, QuotaWaitPolicy

logger = logging.getLogger(__name__)

#: Bekleme sırasında iptal/abort bayrağına bakma aralığı (sn) — "iptal hemen işlesin".
_POLL_SECONDS = 1.0


@dataclass(frozen=True)
class FaultWaitConfig:
    """Bekleme sınırları. Yalnız bütçe ayardan gelir; diğerleri sabittir."""

    budget_seconds: float = 0.0        # 0 → bekleme yok (özellikten önceki davranış)
    max_waits: int = 5                 # koşu başına en çok bekleme
    max_repeat_faults: int = 2         # aynı maddenin ilk hatadan SONRA alabileceği hata
    probe_interval: float = 30.0       # ilk başarısız yoklamadan sonraki bekleme (sn)
    probe_backoff: float = 1.5         # her başarısız yoklamada aralık çarpanı
    probe_interval_max: float = 60.0   # aralık tavanı (sn)

    @property
    def enabled(self) -> bool:
        return self.budget_seconds > 0

    @classmethod
    def from_settings(cls, settings: object) -> "FaultWaitConfig":
        """`BACKLOG_FAULT_WAIT_SECONDS`'i oku.

        Varsayılan tek yerde (`config.py`, 900) durur; alanı taşımayan ya da sayı
        vermeyen bir ayar nesnesi (eski kurulum, test sahtesi) → 0, yani eski davranış.
        """
        raw = getattr(settings, "backlog_fault_wait_seconds", 0)
        valid = isinstance(raw, int) and not isinstance(raw, bool) and raw > 0
        return cls(budget_seconds=float(raw) if valid else 0.0)


class FaultAction(str, Enum):
    WAIT = "wait"
    ABORT = "abort"


@dataclass(frozen=True)
class FaultDecision:
    """Politikanın kararı. `reason` boşsa iptal gerekçesine ek yapılmaz (eski metin)."""

    action: FaultAction
    reason: str = ""

    @property
    def wait(self) -> bool:
        return self.action is FaultAction.WAIT


class FaultWaitPolicy:
    """Altyapı hatasında beklensin mi, iptal mi? (saf, I/O yok)"""

    def __init__(self, config: FaultWaitConfig) -> None:
        self._config = config

    @property
    def config(self) -> FaultWaitConfig:
        return self._config

    def on_fault(
        self,
        verdict: FailureVerdict,
        *,
        waits_done: int,
        waited_seconds: float,
        item_faults: int,
        waiting: bool = False,
    ) -> FaultDecision:
        """Karar ver.

        Args:
            verdict:        Bridge çağrısının sınıflandırılmış hatası.
            waits_done:     Koşuda şimdiye dek gerçekten beklenen bekleme sayısı
                            (ilk yoklaması geçen, yani hiç beklenmeyen hata sayılmaz).
            waited_seconds: Koşuda şimdiye dek beklenen toplam süre.
            item_faults:    Bu maddenin (bu hata dahil) aldığı altyapı hatası sayısı.
            waiting:        Koşu zaten bekliyor mu? (Hata o beklemeye katılır;
                            bekleme sayısı ve bütçe yeniden sorulmaz.)
        """
        cfg = self._config
        if not cfg.enabled or not verdict.transient:
            return FaultDecision(FaultAction.ABORT)
        if item_faults >= 1 + cfg.max_repeat_faults:
            return FaultDecision(
                FaultAction.ABORT,
                f"bağlantı döndükten sonra aynı madde art arda {cfg.max_repeat_faults} kez daha "
                f"altyapı hatası aldı — sorun bağlantı değil",
            )
        if waiting:
            return FaultDecision(FaultAction.WAIT)
        if waits_done >= cfg.max_waits:
            return FaultDecision(
                FaultAction.ABORT, f"koşuda {cfg.max_waits} kez beklendi, yine altyapı hatası",
            )
        if waited_seconds >= cfg.budget_seconds:
            return FaultDecision(
                FaultAction.ABORT, f"bekleme bütçesi ({format_minutes(cfg.budget_seconds)}) doldu",
            )
        return FaultDecision(FaultAction.WAIT)

    def next_delay(self, failed_probes: int, waited_seconds: float) -> float | None:
        """Sıradaki yoklamadan önce beklenecek süre; bütçe dolduysa None.

        Args:
            failed_probes: Bu beklemede art arda başarısız olan yoklama sayısı (≥ 1).
        """
        cfg = self._config
        remaining = cfg.budget_seconds - waited_seconds
        if remaining <= 0:
            return None
        delay = cfg.probe_interval * (cfg.probe_backoff ** max(0, failed_probes - 1))
        return min(delay, cfg.probe_interval_max, remaining)


def format_minutes(seconds: float) -> str:
    """Süreyi "15 dk" / "45 sn" biçiminde yaz (gerekçe ve mesajlar için)."""
    if seconds >= 60:
        return f"{int(round(seconds / 60))} dk"
    return f"{int(round(seconds))} sn"


# ── Portlar ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    detail: str = ""


class ConnectivityProbe(Protocol):
    """Bağlantı yoklaması portu (adaptör: `_fault_probe.py`; testte sahtesi)."""

    async def check(self) -> ProbeResult:
        """Bridge'e ve dış dünyaya ulaşılabiliyor mu?"""


@dataclass(frozen=True)
class WaitClock:
    """Zaman + uyku — enjekte edilebilir (testler gerçek beklemesin)."""

    now: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    #: EXEC-LIMIT-DETECT-002: duvar saati (aware) — kota sıfırlanma anı buna göre hesaplanır.
    wall: Callable[[], datetime] = lambda: datetime.now().astimezone()


@dataclass(frozen=True)
class FaultWaitStatus:
    """Bekleme durumunun bir andaki özeti — bildirim ve ilerleme dosyası bunu taşır."""

    waiting: bool
    reason: str = ""                 # beklemeyi başlatan hata ("Bridge HTTP 500")
    waits: int = 0                   # koşudaki bekleme sayısı (bu dahil)
    waited_seconds: float = 0.0      # koşuda toplam beklenen süre
    episode_seconds: float = 0.0     # bu beklemenin süresi
    budget_seconds: float = 0.0
    subjects: tuple[str, ...] = ()   # yeniden denenmeyi bekleyen maddeler
    outcome: str = ""                # "" (sürüyor) | resumed | gave_up | cancelled | aborted
    detail: str = ""                 # son yoklamanın ayrıntısı
    kind: str = "connection"         # EXEC-LIMIT-DETECT-002: connection | quota
    resume_at: str = ""              # kota beklemesinde sürme anı ("16.10 03:02"); okunamadıysa boş

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.budget_seconds - self.waited_seconds)

    def to_dict(self) -> dict:
        extra = {"kind": self.kind, "resume_at": self.resume_at} if self.kind != "connection" else {}
        return extra | {
            "waiting":        self.waiting,
            "reason":         self.reason,
            "waits":          self.waits,
            "waited_seconds": int(round(self.waited_seconds)),
            "budget_seconds": int(round(self.budget_seconds)),
            "items":          list(self.subjects),
            "outcome":        self.outcome,
            "detail":         self.detail,
        }


class FaultWaitReporter(Protocol):
    """Bekleme olaylarını kullanıcıya / durum yüzeylerine taşıyan port."""

    async def waiting(self, status: FaultWaitStatus) -> None:
        """Bağlantı koptu, koşu beklemeye girdi (bekleme başına bir kez)."""

    async def still_waiting(self, status: FaultWaitStatus) -> None:
        """Yoklama yine düştü — yalnız durum kaydı tazelenir."""

    async def finished(self, status: FaultWaitStatus) -> None:
        """Bekleme bitti: `status.outcome` resumed / gave_up / cancelled / aborted."""


class FaultGatePort(Protocol):
    """Koşu gövdelerinin (eski yol, worktree, birleştirme) gördüğü kapı."""

    async def wait_until_open(self) -> None:
        """Koşu bekliyorsa bekleme bitene dek dur (yeni madde dağıtılmaz)."""

    async def should_retry(self, verdict: FailureVerdict | None, subject: str) -> bool:
        """Hata beklenebilir mi? Evetse bağlantı dönene dek bekler ve True döner."""

    async def guard(
        self,
        subject: str,
        attempt: Callable[[], Awaitable[BridgeOutcome]],
        before_retry: Callable[[], Awaitable[None]] | None = None,
    ) -> BridgeOutcome:
        """`attempt`'i çalıştır; beklenebilir hatada bekle ve yeniden dene."""


class NoFaultWait:
    """Bekleme kapalı (`BACKLOG_FAULT_WAIT_SECONDS=0`): kapı hep açık, yeniden deneme yok.

    Boş nesne — koşu gövdeleri "bekleme açık mı?" diye dallanmaz; davranış
    özellikten öncekiyle aynıdır.
    """

    async def wait_until_open(self) -> None:
        return None

    async def should_retry(self, verdict: FailureVerdict | None, subject: str) -> bool:
        return False

    async def guard(
        self,
        subject: str,
        attempt: Callable[[], Awaitable[BridgeOutcome]],
        before_retry: Callable[[], Awaitable[None]] | None = None,
    ) -> BridgeOutcome:
        return await attempt()


NO_FAULT_WAIT = NoFaultWait()


@dataclass
class _Episode:
    """Tek bir bekleme: katılanlar `done`'ı bekler, sonucu `resumed`'dan okur."""

    done: asyncio.Event = field(default_factory=asyncio.Event)
    resumed: bool = False


class FaultGate:
    """Koşunun bekleme kapısı: hatayı alan işçiler burada toplanır, biri yoklar.

    Eşzamanlılık: aynı anda hata alan işçilerden ilki beklemeyi yürütür (yoklama
    döngüsü onun coroutine'inde koşar), diğerleri aynı beklemeye katılır. Tek
    olay döngüsünde çalışır; alanlar `await` olmadan güncellendiği için ek kilit
    gerekmez.
    """

    def __init__(
        self,
        *,
        policy: FaultWaitPolicy,
        probe: ConnectivityProbe,
        abort: RunAbort,
        cancel_requested: Callable[[], bool],
        reporter: FaultWaitReporter,
        clock: WaitClock | None = None,
        quota_policy: QuotaWaitPolicy | None = None,
    ) -> None:
        self._policy = policy
        self._quota = quota_policy or QuotaWaitPolicy(QuotaWaitConfig())
        self._quota_waited = 0.0
        self._quota_waits = 0
        self._probe = probe
        self._abort = abort
        self._cancel_requested = cancel_requested
        self._reporter = reporter
        self._clock = clock or WaitClock()
        self._episode: _Episode | None = None
        self._waits = 0
        self._waited = 0.0
        self._faults: dict[str, int] = {}
        self._subjects: list[str] = []

    # ── Koşu gövdelerinin kullandığı yüz ─────────────────────────────────

    async def wait_until_open(self) -> None:
        while (episode := self._episode) is not None:
            await episode.done.wait()

    async def should_retry(self, verdict: FailureVerdict | None, subject: str) -> bool:
        if verdict is None or not verdict.aborts_run or self._abort.triggered:
            return False
        if verdict.cause is FailureCause.QUOTA and self._quota.config.enabled:
            return await self._retry_after_quota(verdict, subject)
        self._faults[subject] = self._faults.get(subject, 0) + 1
        episode = self._episode
        decision = self._policy.on_fault(
            verdict,
            waits_done=self._waits,
            waited_seconds=self._waited,
            item_faults=self._faults[subject],
            waiting=episode is not None,
        )
        if not decision.wait:
            if decision.reason:
                # Gerekçe neden beklenmediğini de taşısın; sonraki trigger'lar yok sayılır.
                self._abort.trigger(f"{verdict.reason} — {decision.reason}")
            return False
        if subject not in self._subjects:
            self._subjects.append(subject)
        if episode is None:
            episode = self._episode = _Episode()
            await self._run_episode(episode, verdict)
        else:
            await episode.done.wait()
        return episode.resumed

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

    # ── Kota beklemesi (EXEC-LIMIT-DETECT-002) ───────────────────────────

    async def _retry_after_quota(self, verdict: FailureVerdict, subject: str) -> bool:
        """Kota doldu: sıfırlanma anına kadar bekle, sonra maddeyi yeniden dene.

        Madde sayacına yazılmaz (kota maddenin suçu değil, art arda kota da beklenir).
        Aynı anda kotaya takılan işçiler aynı beklemeye katılır; bekleme sürerken yeni
        madde dağıtılmaz (`wait_until_open`).
        """
        if subject not in self._subjects:
            self._subjects.append(subject)
        episode = self._episode
        if episode is not None:
            await episode.done.wait()
            return episode.resumed
        plan = self._quota.plan(verdict.detail, self._clock.wall(), self._quota_waited)
        if not plan.wait:
            self._subjects = []
            self._abort.trigger(f"{verdict.reason} — {plan.reason}" if plan.reason else verdict.reason)
            return False
        episode = self._episode = _Episode()
        await self._run_quota_episode(episode, verdict, plan.seconds, plan.reset_at)
        return episode.resumed

    async def _run_quota_episode(
        self, episode: _Episode, verdict: FailureVerdict, seconds: float, reset_at: datetime | None,
    ) -> None:
        resume_at = f"{reset_at:%d.%m %H:%M}" if reset_at else ""
        started = self._quota_waited
        self._quota_waits += 1
        outcome = "resumed"
        status = self._quota_status(True, verdict, started, resume_at, seconds)
        logger.warning(
            "Backlog kota beklemesi başladı: %s — sürme %s (%.0f sn); bekleyen: %s",
            verdict.reason, resume_at or "okunamadı", seconds, ", ".join(self._subjects),
        )
        try:
            await self._report(self._reporter.waiting, status)
            remaining = seconds
            while remaining > 0:
                if self._interrupted():
                    outcome = "aborted" if self._abort.triggered else "cancelled"
                    break
                step = min(_POLL_SECONDS, remaining)
                before = self._clock.now()
                await self._clock.sleep(step)
                elapsed = max(step, self._clock.now() - before)
                self._quota_waited += elapsed
                remaining -= elapsed
        finally:
            episode.resumed = outcome == "resumed"
            if not episode.resumed:
                self._abort.trigger(
                    "kullanıcı iptal etti (kota beklenirken)" if outcome == "cancelled" else verdict.reason,
                )
            status = self._quota_status(False, verdict, started, resume_at, seconds, outcome)
            logger.warning(
                "Backlog kota beklemesi bitti: sonuç=%s süre=%.0f sn madde=%d",
                outcome, status.episode_seconds, len(self._subjects),
            )
            self._subjects = []
            self._episode = None
            try:
                await self._report(self._reporter.finished, status)
            finally:
                episode.done.set()

    def _quota_status(
        self, waiting: bool, verdict: FailureVerdict, started: float, resume_at: str,
        planned: float, outcome: str = "",
    ) -> FaultWaitStatus:
        return FaultWaitStatus(
            waiting=waiting,
            reason=verdict.reason,
            waits=self._quota_waits,
            waited_seconds=self._quota_waited,
            episode_seconds=self._quota_waited - started,
            budget_seconds=started + planned,
            subjects=tuple(self._subjects),
            outcome=outcome,
            kind="quota",
            resume_at=resume_at,
        )

    # ── Bekleme ──────────────────────────────────────────────────────────

    async def _run_episode(self, episode: _Episode, verdict: FailureVerdict) -> None:
        """Yokla → geçmediyse bekle → yeniden yokla; geçince / sınırda / iptalde bitir.

        İlk yoklama geçerse beklenmez ve bu, bekleme sayısına yazılmaz: bağlantı
        döndükten SONRA düşen gecikmiş hatalar (kopma sırasında yerel iş yapan
        maddeler) koşunun bekleme hakkını tüketmesin. O yol maddenin kendi tekrar
        tavanıyla sınırlıdır.
        """
        started = self._waited
        announced = False
        outcome, detail = "gave_up", ""
        try:
            failed = 0
            while True:
                if self._interrupted():
                    outcome = "aborted" if self._abort.triggered else "cancelled"
                    break
                result = await self._check()
                detail = result.detail
                if result.ok:
                    outcome = "resumed"
                    break
                failed += 1
                delay = self._policy.next_delay(failed, self._waited)
                if delay is None:
                    break
                status = self._status(True, verdict, started, detail)
                if announced:
                    await self._report(self._reporter.still_waiting, status)
                else:
                    announced = True
                    self._waits += 1
                    status = self._status(True, verdict, started, detail)
                    logger.warning(
                        "Backlog bağlantı beklemesi başladı (%d. bekleme): %s — %s; bekleyen: %s",
                        self._waits, verdict.reason, detail, ", ".join(self._subjects),
                    )
                    await self._report(self._reporter.waiting, status)
                await self._sleep(delay)
        finally:
            episode.resumed = outcome == "resumed"
            if not episode.resumed:
                self._abort.trigger(self._give_up_reason(outcome, verdict, detail))
            status = self._status(False, verdict, started, detail, outcome)
            logger.warning(
                "Backlog bağlantı beklemesi bitti: sonuç=%s süre=%.0f sn toplam=%.0f sn madde=%d",
                outcome, status.episode_seconds, self._waited, len(self._subjects),
            )
            self._subjects = []
            self._episode = None
            try:
                if announced:
                    await self._report(self._reporter.finished, status)
            finally:
                episode.done.set()

    def _interrupted(self) -> bool:
        """Kullanıcı iptal etti ya da başka bir madde koşuyu kesin olarak iptal etti."""
        return self._abort.triggered or bool(self._cancel_requested())

    def _give_up_reason(self, outcome: str, verdict: FailureVerdict, detail: str) -> str:
        if outcome == "cancelled":
            return "kullanıcı iptal etti (bağlantı beklenirken)"
        budget = format_minutes(self._policy.config.budget_seconds)
        suffix = f" ({detail})" if detail else ""
        return f"{verdict.reason} — bağlantı {budget} içinde dönmedi{suffix}"

    async def _check(self) -> ProbeResult:
        try:
            return await self._probe.check()
        except Exception as exc:  # noqa: BLE001 — yoklama hatası "bağlantı yok" sayılır
            logger.warning("Backlog bağlantı yoklaması hata verdi: %s", exc)
            return ProbeResult(False, f"yoklama hatası: {type(exc).__name__}")

    async def _sleep(self, delay: float) -> None:
        """`delay` kadar bekle; iptal/abort bayrağına kısa aralıklarla bak."""
        remaining = delay
        while remaining > 0 and not self._interrupted():
            step = min(_POLL_SECONDS, remaining)
            before = self._clock.now()
            await self._clock.sleep(step)
            elapsed = max(step, self._clock.now() - before)
            self._waited += elapsed
            remaining -= elapsed

    def _status(
        self, waiting: bool, verdict: FailureVerdict, started: float, detail: str, outcome: str = "",
    ) -> FaultWaitStatus:
        return FaultWaitStatus(
            waiting=waiting,
            reason=verdict.reason,
            waits=self._waits,
            waited_seconds=self._waited,
            episode_seconds=self._waited - started,
            budget_seconds=self._policy.config.budget_seconds,
            subjects=tuple(self._subjects),
            outcome=outcome,
            detail=detail,
        )

    @staticmethod
    async def _report(notify: Callable[[FaultWaitStatus], Awaitable[None]], status: FaultWaitStatus) -> None:
        """Bildirim best-effort: raporlama hatası beklemeyi bozmaz."""
        try:
            await notify(status)
        except Exception:  # noqa: BLE001
            logger.exception("Backlog bağlantı beklemesi: bildirim başarısız")
