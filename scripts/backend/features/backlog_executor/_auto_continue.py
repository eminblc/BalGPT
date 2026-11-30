"""EXEC-AUTO-CONTINUE-1 — Koşu bitince açık madde kaldıysa aynı ayarlarla yeni koşu.

Tasarım notu: "Bazı maddeler yeni madde oluşturabiliyor. Koşunun sonunda
aktifte madde varsa devam edip bir koşu daha başlatsın, ilk başlangıç ayarlarıyla."

Sözlük:
  * **Zincir** — elle başlatılan ilk koşu + onu izleyen otomatik devamlar. Zincirin
    bütün koşuları aynı proje kilidi altında, aynı başlangıç ayarlarıyla (paralel,
    model/efor/düşünme, prefix, adet sınırı, dosya) arka arkaya yürür.
  * **Otomatik devam** — executor'ın kendiliğinden başlattığı koşu. Kaç kez
    yapılacağı koşu BAŞLATILIRKEN seçilir (sihirbazda sorulur: Hayır · 1 · 2 · 3;
    rcc aracı / iç uç / doğrudan çağrıda `auto_continue` parametresi) ve koşunun
    başlangıç ayarlarının parçasıdır: zincir boyunca tek sayaç yürür, yeniden
    sorulmaz. Parametre verilmezse `BACKLOG_AUTO_CONTINUE_MAX` (varsayılan 3)
    kullanılır; aynı ayar seçilebilecek üst tavandır. 3 → ilk koşudan sonra en çok
    3 otomatik devam, yani zincirde toplam en çok 4 koşu. 0 → otomatik devam yok.
  * **Bitmeyen madde** — zincirin bir koşusunda AJAN VERİLİP koşu sonunda hâlâ açık
    kalan madde (başarısız oldu, `STATUS: blocked` döndü …). Zincirin sonraki
    koşularına verilmez ve tek başına devam sebebi sayılmaz: bir madde bir zincirde
    en çok bir kez denenir. Deneme sayacı (3 vuruşta `[!]` kilidi) değişmedi — madde
    kullanıcının başlattığı sonraki koşuda yine denenir.

EXEC-ITEM-DEPS-1 (bağımlılıklar, `_dependencies.py`):
  * Ajan başlatılmadan bekletilen / engellenen madde "bitmeyen" SAYILMAZ, sonraki otomatik
    devamda seçilebilir; ama bir sonraki koşuda da ajan alamayacaksa (`stuck`: bağımlılığı zincirde
    bitmedi, seçilmiyor, döngü) devam sebebi de değildir.
  * Ajanın `STATUS: blocked` döndürdüğü, bağımlılığı beyanlı madde: bağımlılığı BU ZİNCİRDE dağıtılıp
    birleştiyse bitmeyenlerden çıkar ve bir kez daha seçilir (`ChainLedger.release_blocked`). Bağımlılık
    zincirden önce birleşmişse engelin nedeni o değildir; yeniden seçilmez. Sonsuz döngü olmaz:
    madde başına bir kez + `max_auto_continues` + ilerleme kontrolü.

EXEC-UNFINISHED-LEDGER-1 (zincirler arası defter, `_unfinished.py`):
  * Önceki zincirlerde ajanın `STATUS: blocked` döndürdüğü, satırı değişmemiş maddeler zincire
    **taşınan** (`carried`) olarak verilir: ilk turdan itibaren dışlanır, bitmeyenler gibi tek başına devam
    sebebi değildir; beyanlı öncülü bu zincirde birleşirse bir kez serbest kalır (aynı kural).
  * Zincir sonunda kalan her madde kimliği + tek kelimelik nedenle (`engelli`, `öncül`, `başarısız`,
    `bitmedi`) özetlenir (`ChainSummary.leftover_labels`).

Zincir şu durumlarda durur (:class:`ChainStop`): açık madde kalmadı · yalnız bitmeyen
maddeler kaldı · son koşuda hiçbir madde tamamlanmadı · otomatik devam tavanı ·
kullanıcı iptal etti · koşu arızayla bitti (altyapı hatası / koşu başlatılamadı).

SRP/DIP: bu modülde I/O yoktur. Karar :class:`AutoContinuePolicy`'de (saf), zincirin
muhasebesi :class:`ChainLedger`'da, döngü :class:`AutoContinueChain`'dedir; koşu
yürütme, kuyruk okuma, iptal bayrağı ve bildirim çağrılabilir/port olarak dışarıdan
verilir (runner bağlar). Seçim 0 iken zincir tek bir koşuyu `STANDALONE_ROUND` ile
çalıştırır ve geride hiçbir iz bırakmaz — davranış özellikten öncekiyle aynıdır.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Protocol

logger = logging.getLogger(__name__)

#: Tasarım notu: "maksimum 3 kere". Ayar da parametre de bunu aşamaz; menü
#: seçenekleri, istek şemaları (rcc aracı, iç uç) ve runner bu sabiti okur.
BACKLOG_AUTO_CONTINUE_LIMIT = 3

#: Koşunun zincire bıraktığı rapor — sonuç sözlüğünde bu anahtarla taşınır,
#: zincir okuyup siler (çağırana dönen sonuçta bulunmaz).
ROUND_REPORT_KEY = "round_report"

_COUNT_KEYS: tuple[str, ...] = ("total", "completed", "failed", "skipped")

#: EXEC-UNFINISHED-LEDGER-1: koşunun sonuca yazdığı "engelli dönen maddeler" alanı (zincir biriktirir).
BLOCKED_ITEMS_KEY = "agent_blocked_items"

LABEL_BLOCKED = "engelli"
LABEL_WAITING = "öncül"
LABEL_FAILED = "başarısız"
LABEL_UNFINISHED = "bitmedi"


@dataclass(frozen=True)
class CarriedItem:
    """EXEC-UNFINISHED-LEDGER-1: önceki zincirde bitmeyip bu zincire dışlanmış olarak taşınan madde."""

    label: str = LABEL_BLOCKED
    waiting_on: tuple[str, ...] = ()


def auto_continue_cap(settings: object) -> int:
    """`BACKLOG_AUTO_CONTINUE_MAX`: sorudaki varsayılan + parametresiz çağrının değeri + tavan.

    [0, BACKLOG_AUTO_CONTINUE_LIMIT] aralığına çekilir. Varsayılan tek yerde
    (`config.py`, 3) durur; alanı taşımayan ya da sayı vermeyen bir ayar nesnesi
    (eski kurulum, test sahtesi) → 0, yani özellikten önceki davranış.
    """
    raw = getattr(settings, "backlog_auto_continue_max", 0)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0
    return max(0, min(BACKLOG_AUTO_CONTINUE_LIMIT, raw))


def normalize_auto_continue(value: object) -> int | None:
    """İstenen otomatik devam sayısını sayıya çevir; None → "varsayılanı kullan".

    Boole da kabul edilir (JSON'da `true`/`false` yazmak doğal): `false` → 0,
    `true` → None (varsayılan). Sayı dışı değer → None.
    """
    if value is None or value is True:
        return None
    if value is False:
        return 0
    return value if isinstance(value, int) else None


def auto_continue_options(settings: object) -> tuple[int, ...]:
    """Sihirbazda sunulan seçenekler: 0 (Hayır) … tavan. Tavan 0 → boş (soru sorulmaz)."""
    cap = auto_continue_cap(settings)
    return tuple(range(cap + 1)) if cap > 0 else ()


class ChainStop(str, Enum):
    """Zincirin durma nedeni."""

    NO_ITEMS = "no_items"                # açık madde kalmadı
    ONLY_UNFINISHED = "only_unfinished"  # yalnız zincirde denenip bitmeyenler kaldı
    NO_PROGRESS = "no_progress"          # son koşuda hiçbir madde tamamlanmadı
    LIMIT = "limit"                      # otomatik devam tavanına gelindi
    CANCELLED = "cancelled"              # kullanıcı iptal etti
    FAULT = "fault"                      # altyapı hatası / koşu başlatılamadı


@dataclass(frozen=True)
class AutoContinueConfig:
    """Bir zincirin otomatik devam ayarı: en çok kaç otomatik devam (0 = yok)."""

    max_continues: int = 0

    @property
    def active(self) -> bool:
        return self.max_continues > 0

    @classmethod
    def resolve(
        cls, settings: object, *, requested: object = None, dry_run: bool = False,
    ) -> "AutoContinueConfig":
        """Koşunun otomatik devam sayısı: istenen değer, yoksa ayardaki varsayılan.

        `requested` başlatma anındaki seçimdir (sihirbaz cevabı / `auto_continue`
        parametresi); ayardaki tavanı aşarsa tavana çekilir.

        Kuru çalışma zincirlenmez: maddeleri iş yapmadan `[x]` işaretler; adet
        sınırıyla başlatılmış bir deneme bütün backlog'u işaretleyip bitirirdi.
        """
        cap = auto_continue_cap(settings)
        wanted = normalize_auto_continue(requested)
        count = cap if wanted is None else max(0, wanted)
        if count > cap:
            logger.warning(
                "Backlog otomatik devam: istenen %d tavanı (BACKLOG_AUTO_CONTINUE_MAX=%d) "
                "aşıyor — %d kullanılacak", count, cap, cap,
            )
            count = cap
        return cls(max_continues=0 if dry_run else count)


@dataclass(frozen=True)
class RoundOutcome:
    """Biten koşunun karar için gereken özeti."""

    completed: int = 0
    cancelled: bool = False
    fault: str = ""   # boş değil → koşu arızayla bitti (gerekçe)


@dataclass(frozen=True)
class ChainDecision:
    """Politikanın kararı: `stop` None ise zincir sürer."""

    stop: ChainStop | None = None
    open_items: int = 0   # zincirde henüz denenmemiş açık madde
    leftover: int = 0     # zincirde denenip bitmeyen, hâlâ açık madde
    detail: str = ""
    leftover_ids: tuple[str, ...] = ()                   # kalanlar, kuyruk sırasıyla
    leftover_labels: tuple[tuple[str, str], ...] = ()    # (kimlik, tek kelimelik neden)

    @property
    def proceed(self) -> bool:
        return self.stop is None


class AutoContinuePolicy:
    """Koşu bitti — bir otomatik devam daha başlasın mı? (saf, I/O yok)"""

    def __init__(self, max_continues: int) -> None:
        self._max_continues = max(0, int(max_continues))

    @property
    def max_continues(self) -> int:
        return self._max_continues

    def decide(
        self,
        outcome: RoundOutcome,
        *,
        pending: Sequence[str],
        unfinished: Collection[str],
        continues_done: int,
        stuck: Collection[str] = (),
    ) -> ChainDecision:
        """Karar ver.

        Args:
            outcome:        Biten koşunun özeti.
            pending:        Koşu sonrası executor'ın seçim kuralının verdiği açık
                            madde ID'leri (adet sınırı uygulanmadan).
            unfinished:     Zincir boyunca denenip bitmeyen madde ID'leri (önceki zincirlerden
                            taşınanlar dahil — EXEC-UNFINISHED-LEDGER-1).
            continues_done: Zincirde şimdiye dek yapılan otomatik devam sayısı.
            stuck:          EXEC-ITEM-DEPS-1 — sıradaki koşuda ajan alamayacak maddeler:
                            bitmeyenler gibi tek başına devam sebebi değildir.

        Sıra bilinçlidir: iptal ve arıza her şeyin önündedir; "madde kalmadı"
        "ilerleme yok"tan, o da tavandan önce sorulur (kullanıcıya en doğru neden).
        """
        open_ids = {item_id for item_id in pending if item_id not in unfinished and item_id not in stuck}
        leftover = tuple(dict.fromkeys(item_id for item_id in pending if item_id in unfinished or item_id in stuck))

        def verdict(stop: ChainStop | None, detail: str = "") -> ChainDecision:
            return ChainDecision(stop, len(open_ids), len(leftover), detail, leftover)

        if outcome.cancelled:
            return verdict(ChainStop.CANCELLED)
        if outcome.fault:
            return verdict(ChainStop.FAULT, outcome.fault)
        if not open_ids:
            return verdict(ChainStop.ONLY_UNFINISHED if leftover else ChainStop.NO_ITEMS)
        if outcome.completed <= 0:
            return verdict(ChainStop.NO_PROGRESS)
        if continues_done >= self._max_continues:
            return verdict(ChainStop.LIMIT)
        return verdict(None)


@dataclass(frozen=True)
class ChainSummary:
    """Zincirin bir andaki durumu — bildirim, ilerleme dosyası ve sonuç bunu taşır."""

    chain_id: str
    runs: int                      # başlatılan koşu sayısı (1 = yalnız elle başlatılan)
    max_continues: int
    totals: Mapping[str, int]      # BİTEN koşuların toplamı
    stop: ChainStop | None = None  # None → zincir sürüyor
    detail: str = ""
    open_items: int = 0
    leftover: int = 0
    leftover_labels: tuple[tuple[str, str], ...] = ()   # (kimlik, neden) — bitiş mesajında listelenir

    @property
    def continues(self) -> int:
        """Yapılan otomatik devam sayısı."""
        return max(0, self.runs - 1)

    @property
    def worth_announcing(self) -> bool:
        """Zincir bitişi ayrı bir mesaja değer mi?

        Tek koşuluk zincirde koşunun kendi kapanış bildirimi yeterlidir; tek istisna,
        açık madde dururken ilerleme olmadığı için devam edilmemesidir.
        """
        if self.stop is None:
            return False
        return self.continues > 0 or (self.stop is ChainStop.NO_PROGRESS and self.open_items > 0)

    def to_dict(self) -> dict:
        return {
            "id":                 self.chain_id,
            "run":                self.runs,
            "auto_continues":     self.continues,
            "max_auto_continues": self.max_continues,
            "status":             "running" if self.stop is None else "stopped",
            "stop":               self.stop.value if self.stop is not None else None,
            "detail":             self.detail,
            "open_items":         self.open_items,
            "leftover_items":     self.leftover,
            "leftover":           [{"item_id": item_id, "reason": label} for item_id, label in self.leftover_labels],
            "totals":             dict(self.totals),
        }


@dataclass(frozen=True)
class ChainRound:
    """Tek koşunun zincir bağlamı — runner'ın koşu gövdesine verilir.

    `tracked=False` (:data:`STANDALONE_ROUND`) boş nesnedir: hiçbir maddeyi dışlamaz,
    kayda/ilerleme dosyasına/sonuca hiçbir şey eklemez. Runner bu yüzden "zincir var
    mı?" diye dallanmaz.
    """

    chain_id: str = ""
    run_no: int = 1                          # zincirdeki sıra (1 = elle başlatılan)
    max_continues: int = 0
    exclude: frozenset[str] = frozenset()    # bu zincirde denenip bitmeyenler
    totals: Mapping[str, int] = field(default_factory=dict)
    tracked: bool = False

    def metadata(self) -> dict:
        """`agent_runs.metadata`'ya eklenecek alanlar."""
        if not self.tracked:
            return {}
        return {"chain_id": self.chain_id, "chain_run": self.run_no}

    def progress_fields(self) -> dict:
        """İlerleme dosyasının başlangıç alanlarına eklenecek zincir bilgisi."""
        if not self.tracked:
            return {}
        summary = ChainSummary(self.chain_id, self.run_no, self.max_continues, self.totals)
        return {"chain": summary.to_dict()}

    def stamp(
        self,
        result: dict,
        item_ids: Sequence[str],
        fault: str = "",
        agent_blocked: Mapping[str, Sequence[str]] | None = None,
        failed: Sequence[str] = (),
    ) -> None:
        """Koşu raporunu sonuca iliştir: ajan verilen maddeler + (varsa) arıza gerekçesi.

        `agent_blocked`: `STATUS: blocked` dönen, bağımlılığı beyanlı maddeler → bağımlılıkları.
        `failed`: başarısız biten maddeler (kalanlar listesindeki neden için).
        """
        if not self.tracked:
            return
        report: dict = {"item_ids": list(item_ids), "fault": fault}
        if agent_blocked:
            report["agent_blocked"] = {item: list(deps) for item, deps in agent_blocked.items()}
        if failed:
            report["failed"] = list(failed)
        result[ROUND_REPORT_KEY] = report


#: Zincir dışı tek koşu (otomatik devam seçilmedi / kuru çalışma).
STANDALONE_ROUND = ChainRound()


class ChainLedger:
    """Zincirin muhasebesi: koşu sayısı, toplamlar, bitmeyen ve önceki zincirden taşınan maddeler."""

    def __init__(self, max_continues: int, carried: Mapping[str, CarriedItem] | None = None) -> None:
        self.chain_id = uuid.uuid4().hex[:8]
        self._max_continues = max_continues
        self._runs = 0
        self._totals: dict[str, int] = dict.fromkeys(_COUNT_KEYS, 0)
        self._unfinished: set[str] = set()
        self._carried: dict[str, CarriedItem] = dict(carried or {})
        self._dispatched: tuple[str, ...] = ()
        self._dispatched_ever: set[str] = set()
        self._blocked_on: dict[str, tuple[str, ...]] = {
            item_id: item.waiting_on for item_id, item in self._carried.items() if item.waiting_on
        }
        self._released: set[str] = set()
        self._blocked_items: dict[str, object] = {}
        self._failed: set[str] = set()
        self._unmerged: list[str] = []
        self._worktree = False
        self._last: dict = {}

    @property
    def continues(self) -> int:
        return max(0, self._runs - 1)

    @property
    def unfinished(self) -> frozenset[str]:
        """Bu zincirde ajan verilmeyecek maddeler: zincirde bitmeyenler + önceki zincirden taşınanlar."""
        return frozenset(self._unfinished | set(self._carried))

    def leftover_labels(self, item_ids: Sequence[str], stuck: Collection[str] = ()) -> tuple[tuple[str, str], ...]:
        """Kalan maddelerin tek kelimelik nedeni (bitiş mesajı)."""
        return tuple((item_id, self._label(item_id, stuck)) for item_id in item_ids)

    def _label(self, item_id: str, stuck: Collection[str]) -> str:
        if item_id in stuck:
            return LABEL_WAITING
        if item_id in self._blocked_items:
            return LABEL_WAITING if item_id in self._blocked_on else LABEL_BLOCKED
        if item_id in self._failed:
            return LABEL_FAILED
        if item_id in self._carried:
            return self._carried[item_id].label
        return LABEL_UNFINISHED

    def next_round(self) -> ChainRound:
        """Sıradaki koşunun bağlamı (koşu sayacını ilerletir)."""
        self._runs += 1
        return ChainRound(
            chain_id=self.chain_id,
            run_no=self._runs,
            max_continues=self._max_continues,
            exclude=self.unfinished,
            totals=dict(self._totals),
            tracked=True,
        )

    def record(self, result: Mapping) -> str:
        """Biten koşunun sonucunu işle; koşunun arıza gerekçesini döndür (yoksa "")."""
        data = dict(result)
        report = data.pop(ROUND_REPORT_KEY, None) or {}
        for key in _COUNT_KEYS:
            self._totals[key] += int(data.get(key) or 0)
        for branch in data.get("unmerged_branches") or []:
            if branch not in self._unmerged:
                self._unmerged.append(branch)
        self._worktree = self._worktree or bool(data.get("worktree_mode"))
        self._dispatched = tuple(report.get("item_ids") or ())
        self._dispatched_ever.update(self._dispatched)
        self._blocked_on.update({
            item: tuple(deps) for item, deps in (report.get("agent_blocked") or {}).items()
            if item not in self._released
        })
        self._blocked_items.update(data.get(BLOCKED_ITEMS_KEY) or {})
        self._failed.update(report.get("failed") or ())
        self._last = data
        return str(report.get("fault") or "")

    def settle(self, pending: Sequence[str]) -> None:
        """Son koşuda dağıtılıp hâlâ açık olan maddeleri bitmeyenlere ekle."""
        still_open = set(pending)
        self._unfinished.update(item_id for item_id in self._dispatched if item_id in still_open)
        self._dispatched = ()

    def blocked_dependencies(self) -> set[str]:
        """Serbest bırakma kararı için durumu sorulacak kimlikler (`release_blocked`)."""
        return {dep for deps in self._blocked_on.values() for dep in deps}

    def release_blocked(self, merged: Collection[str]) -> list[str]:
        """EXEC-ITEM-DEPS-1: bağımlılığı bu zincirde birleşen engelli maddeyi yeniden seçilebilir yap.

        Bir madde bir zincirde en çok bir kez serbest kalır. Bağımlılıkların tamamı birleşmiş VE en
        az biri bu zincirde dağıtılmış olmalı; zincirden önce birleşmiş bağımlılık engeli açıklamaz.
        """
        released: list[str] = []
        for item_id, deps in list(self._blocked_on.items()):
            if not all(dep in merged for dep in deps):
                continue
            del self._blocked_on[item_id]
            held = item_id in self._unfinished or item_id in self._carried
            if any(dep in self._dispatched_ever for dep in deps) and held:
                self._unfinished.discard(item_id)
                self._carried.pop(item_id, None)
                self._released.add(item_id)
                released.append(item_id)
        return released

    def summary(self, decision: ChainDecision) -> ChainSummary:
        return ChainSummary(
            chain_id=self.chain_id,
            runs=self._runs,
            max_continues=self._max_continues,
            totals=dict(self._totals),
            stop=decision.stop,
            detail=decision.detail,
            open_items=decision.open_items,
            leftover=decision.leftover,
            leftover_labels=decision.leftover_labels,
        )

    def result(self, summary: ChainSummary) -> dict:
        """Zincirin birleşik sonucu: sayaçlar toplam, kimlikler son koşudan, engelliler bütün koşulardan."""
        merged = dict(self._last)
        merged.update(self._totals)
        merged.pop(BLOCKED_ITEMS_KEY, None)
        if self._blocked_items:
            merged[BLOCKED_ITEMS_KEY] = dict(self._blocked_items)
        if self._worktree:
            merged["worktree_mode"] = True
            merged["unmerged_branches"] = list(self._unmerged)
        merged["chain"] = summary.to_dict()
        return merged


class ChainReporter(Protocol):
    """Zincir olaylarını kullanıcıya / durum yüzeylerine taşıyan port."""

    async def continuing(self, summary: ChainSummary) -> None:
        """Yeni bir otomatik devam başlamak üzere."""

    async def stopped(self, summary: ChainSummary) -> None:
        """Zincir bitti (`summary.stop` nedeni taşır)."""


class ChainDependencyPort(Protocol):
    """EXEC-ITEM-DEPS-1: zincirin bağımlılık soruları (`_dependency_run.ChainDependencyProbe`)."""

    async def merged(self, item_ids: Collection[str]) -> Collection[str]:
        """Verilen kimliklerden taban dala birleşmiş olanlar."""

    async def stuck(self, exclude: frozenset[str]) -> Collection[str]:
        """`exclude` dışlanırsa sıradaki koşuda ajan alamayacak maddeler."""


class _NoDependencies:
    """Bağımlılık portu verilmedi: hiçbir madde serbest kalmaz, hiçbiri takılı sayılmaz."""

    async def merged(self, item_ids: Collection[str]) -> Collection[str]:
        return ()

    async def stuck(self, exclude: frozenset[str]) -> Collection[str]:
        return ()


class AutoContinueChain:
    """Koşuları politika "dur" diyene kadar aynı ayarlarla arka arkaya yürütür."""

    def __init__(
        self,
        *,
        config: AutoContinueConfig,
        run_round: Callable[[ChainRound], Awaitable[dict]],
        open_item_ids: Callable[[], Awaitable[list[str]]],
        cancel_requested: Callable[[], bool],
        reporter: ChainReporter,
        dependencies: ChainDependencyPort | None = None,
        carried: Mapping[str, CarriedItem] | None = None,
    ) -> None:
        self._dependencies = dependencies or _NoDependencies()
        self._carried = dict(carried or {})
        self._config = config
        self._policy = AutoContinuePolicy(config.max_continues)
        self._run_round = run_round
        self._open_item_ids = open_item_ids
        self._cancel_requested = cancel_requested
        self._reporter = reporter

    async def run(self) -> dict:
        """Zinciri yürüt; birleşik sonucu döndür.

        İlk koşunun istisnası çağırana aynen çıkar (özellikten önceki davranış); yalnız
        zincir damgası önce `FAULT` + istisna metniyle kapatılır (EXEC-CHAIN-FIRST-ROUND-FAULT-1).
        Sonraki koşuların istisnası zinciri `FAULT` ile durdurur; önceki koşuların
        sonucu kaybolmasın diye yutulur (loglanır, bitiş bildirimi nedeni taşır).
        """
        if not self._config.active:
            # EXEC-UNFINISHED-LEDGER-1: zincirsiz koşu da önceki zincirlerde bitmeyenleri seçmez.
            if self._carried:
                return await self._run_round(ChainRound(exclude=frozenset(self._carried)))
            return await self._run_round(STANDALONE_ROUND)

        ledger = ChainLedger(self._policy.max_continues, self._carried)
        decision = ChainDecision()
        while True:
            chain_round = ledger.next_round()
            if chain_round.run_no > 1:
                await self._report(self._reporter.continuing, ledger.summary(decision))
            try:
                result = await self._run_round(chain_round)
            except Exception as exc:  # noqa: BLE001
                decision = ChainDecision(
                    ChainStop.FAULT, decision.open_items, decision.leftover,
                    f"{type(exc).__name__}: {exc}",
                )
                if chain_round.run_no == 1:
                    # İlerleme dosyasındaki `chain` damgası "running" kalıp projeyi meşgul
                    # göstermesin; istisna yine de çağırana aynen çıkar.
                    await self._report(self._reporter.stopped, ledger.summary(decision))
                    raise
                logger.exception("Backlog zinciri %s: %d. koşu başlatılamadı", ledger.chain_id, chain_round.run_no)
                break
            decision = await self._after_round(ledger, result)
            if not decision.proceed:
                break

        summary = ledger.summary(decision)
        logger.info(
            "Backlog zinciri %s bitti: neden=%s koşu=%d otomatik_devam=%d/%d açık=%d bitmeyen=%d",
            ledger.chain_id, decision.stop.value if decision.stop else "-", summary.runs,
            summary.continues, summary.max_continues, summary.open_items, summary.leftover,
        )
        await self._report(self._reporter.stopped, summary)
        return ledger.result(summary)

    async def _after_round(self, ledger: ChainLedger, result: Mapping) -> ChainDecision:
        """Biten koşuyu deftere işle, kuyruğu yeniden oku, politikaya sor."""
        fault = ledger.record(result)
        try:
            pending = await self._open_item_ids()
        except Exception as exc:  # noqa: BLE001 — kuyruk okunamadı: sonucu koru, zinciri kes
            logger.exception("Backlog zinciri %s: koşu sonrası kuyruk okunamadı", ledger.chain_id)
            return ChainDecision(ChainStop.FAULT, detail=f"kuyruk okunamadı: {exc}")
        ledger.settle(pending)
        stuck = await self._dependency_view(ledger)
        outcome = RoundOutcome(
            completed=int(result.get("completed") or 0),
            cancelled=bool(self._cancel_requested()),
            fault=fault,
        )
        decision = self._policy.decide(
            outcome, pending=pending, unfinished=ledger.unfinished, continues_done=ledger.continues,
            stuck=stuck,
        )
        return replace(decision, leftover_labels=ledger.leftover_labels(decision.leftover_ids, stuck))

    async def _dependency_view(self, ledger: ChainLedger) -> Collection[str]:
        """Engeli kalkan maddeleri serbest bırak; sıradaki koşuda ajan alamayacakları döndür.

        Best-effort: soru yanıtlanamazsa bağımlılıksız davranışa düşülür, zincir kesilmez.
        """
        try:
            asked = ledger.blocked_dependencies()
            if asked:
                released = ledger.release_blocked(await self._dependencies.merged(asked))
                if released:
                    logger.info("Backlog zinciri %s: bağımlılığı birleşti, yeniden seçilecek: %s",
                                ledger.chain_id, ", ".join(released))
            return await self._dependencies.stuck(ledger.unfinished)
        except Exception:  # noqa: BLE001
            logger.exception("Backlog zinciri %s: bağımlılık durumu okunamadı", ledger.chain_id)
            return ()

    @staticmethod
    async def _report(notify: Callable[[ChainSummary], Awaitable[None]], summary: ChainSummary) -> None:
        """Bildirim best-effort: raporlama hatası zinciri bozmaz."""
        try:
            await notify(summary)
        except Exception:  # noqa: BLE001
            logger.exception("Backlog zinciri %s: bildirim başarısız", summary.chain_id)
