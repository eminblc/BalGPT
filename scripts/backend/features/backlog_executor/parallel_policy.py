"""Backlog executor paralel sayısı politikası (EXEC-PARALLEL-CAP-1, EXEC-PARALLEL-HW-1).

Tasarım notu: sınır donanımdan hesaplanır, RAM değişince kendini uyarlar.
Önceki karar (2026-10-08) sabitti: en çok 6, 4'ün üstü onay, önerilen 3 — o günkü
sunucu 15 GB RAM / 16 iş parçacığıydı. Bugün aynı değerler bu kuralın 15 GB / 16
iş parçacığındaki sonucudur; RAM artınca ya da düşünce kod değişmeden sınır da değişir.

Gerekçe (değişmedi): her worktree slotu kendi ajanını, kendi `pnpm install`'ını, kendi
DB kopyasını ve doğrulama adımlarını taşır. Test işçileri slot sayısına göre küçülür
(proje tarafındaki test-işçisi kuralı) ama tip denetimi gibi ağır adımlar küçülmez —
çok slotta aynı anda gelirlerse bellek dolar.

Kural (saf, `ParallelLimits.from_resources`):

    ram_slots     = floor((RAM − RAM_RESERVE_GB) / RAM_PER_SLOT_GB)
    cpu_slots     = iş parçacığı // THREADS_PER_SLOT
    max           = clamp(min(ram_slots, cpu_slots), 1, HARD_CAP)
    confirm_above = round(max · 2/3)      (bunun ÜSTÜ onay ister)
    recommended   = max // 2              (menüde ★)

- RAM_PER_SLOT_GB = 1,5 — slot başına ortalama; tip denetimi 2–3 GB tepe yapar ama
  bütün slotlarda aynı anda gelmez.
- RAM_RESERVE_GB = 6 — sistem + aynı makinedeki canlı yığın (API, Postgres, Redis,
  nesne deposu, gözlem araçları; ileride arama/kalite tarayıcısı).
- THREADS_PER_SLOT = 2 — slot başına ajan + test/derleme işçileri.
- HARD_CAP = 10 — WhatsApp liste mesajı en çok 10 satır taşır (menü seçici tek
  liste); ayrıca tek koşuda birleştirme kuyruğu bundan büyük paralelde darboğazdır.

Örnek: 15 GB / 16 → 6 / 4 / 3 (2026-10-08 değerleri); 38,5 GB / 16 → 8 / 5 / 4
(burada sınırı çekirdek koyar).

Elle sabitleme `.env`'de: `BACKLOG_PARALLEL_MAX`, `BACKLOG_PARALLEL_CONFIRM_ABOVE`,
`BACKLOG_PARALLEL_RECOMMENDED` (0/tanımsız = donanım hesabı). Yalnız MAX verilirse
onay eşiği ve öneri aynı oranlarla ondan türer.

Tek kaynak: menü (seçenek listesi + onay), rcc `backlog_run` aracı (üst sınır + onay
bayrağı), iç uç ve runner (güvenlik tavanı) `current_limits()`'ten okur. Donanım ve
`.env` okuma `_parallel_limits_source.py` adaptöründedir; bu modül saf hesaptır ve
etkin sınırı ilk erişimde bir kez yükleyip saklar.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

#: Slot başına ortalama bellek bütçesi (GB).
RAM_PER_SLOT_GB: float = 1.5
#: Sistem + canlı yığın payı (GB) — slotlara dağıtılmaz.
RAM_RESERVE_GB: float = 6.0
#: Slot başına iş parçacığı.
THREADS_PER_SLOT: int = 2
#: Mutlak üst sınır (WhatsApp liste mesajı ≤ 10 satır).
HARD_CAP: int = 10

#: Kaynak okunamazsa kullanılan güvenli varsayılan (2026-10-08 sunucusu).
FALLBACK_RAM_GB: float = 15.0
FALLBACK_CPU_THREADS: int = 16


def _bounded(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


@dataclass(frozen=True)
class ParallelLimits:
    """Seçilebilir paralel sınırları + hangi kaynaktan hesaplandıkları."""

    max: int
    confirm_above: int
    recommended: int
    ram_gb: float = FALLBACK_RAM_GB
    cpu_threads: int = FALLBACK_CPU_THREADS
    overridden: bool = False

    # ── Kurucular ──────────────────────────────────────────────────
    @classmethod
    def build(
        cls,
        max: int,  # noqa: A002 — alan adı
        confirm_above: int,
        recommended: int,
        **basis,
    ) -> "ParallelLimits":
        """Tutarlı sınır üçlüsü: 1 ≤ recommended ≤ confirm_above ≤ max ≤ HARD_CAP."""
        top = _bounded(max, 1, HARD_CAP)
        confirm = _bounded(confirm_above, 1, top)
        rec = _bounded(recommended, 1, confirm)
        return cls(top, confirm, rec, **basis)

    @classmethod
    def from_max(cls, max: int, **basis) -> "ParallelLimits":  # noqa: A002
        """Üst sınırdan onay eşiği (≈ ⅔) ve öneri (½) türetir."""
        top = _bounded(max, 1, HARD_CAP)
        return cls.build(top, round(top * 2 / 3), top // 2, **basis)

    @classmethod
    def from_resources(cls, total_ram_gb: float, cpu_threads: int) -> "ParallelLimits":
        """Donanımdan sınır — modül docstring'indeki kural."""
        ram_slots = math.floor((float(total_ram_gb) - RAM_RESERVE_GB) / RAM_PER_SLOT_GB)
        cpu_slots = int(cpu_threads) // THREADS_PER_SLOT
        return cls.from_max(
            min(ram_slots, cpu_slots),
            ram_gb=float(total_ram_gb),
            cpu_threads=int(cpu_threads),
        )

    def with_overrides(
        self,
        *,
        max: int = 0,  # noqa: A002
        confirm_above: int = 0,
        recommended: int = 0,
    ) -> "ParallelLimits":
        """Elle sabitleme (0 = dokunma). Yalnız `max` verilirse diğerleri ondan türer."""
        if max <= 0 and confirm_above <= 0 and recommended <= 0:
            return self
        basis = {"ram_gb": self.ram_gb, "cpu_threads": self.cpu_threads}
        base = ParallelLimits.from_max(max, **basis) if max > 0 else self
        return ParallelLimits.build(
            base.max,
            confirm_above if confirm_above > 0 else base.confirm_above,
            recommended if recommended > 0 else base.recommended,
            overridden=True,
            **basis,
        )

    # ── Sorgular ───────────────────────────────────────────────────
    @property
    def options(self) -> tuple[int, ...]:
        """Menüde sunulan paralel seçenekleri: 1..max."""
        return tuple(range(1, self.max + 1))

    def clamp(self, n: int) -> int:
        """`n`'i [1, max] aralığına çeker."""
        return _bounded(n, 1, self.max)

    def needs_confirm(self, n: int) -> bool:
        """`n` onay gerektiren yüksek paralel mi?"""
        return int(n) > self.confirm_above

    def describe(self) -> str:
        kind = "elle" if self.overridden else "donanım"
        return (
            f"max={self.max} confirm_above={self.confirm_above} recommended={self.recommended} "
            f"({kind}; RAM {self.ram_gb:.1f} GB, {self.cpu_threads} iş parçacığı)"
        )


# ── Etkin sınır (ilk erişimde bir kez yüklenir) ────────────────────
_active: ParallelLimits | None = None


def current_limits() -> ParallelLimits:
    """Bu süreçte geçerli sınırlar. Testler `_active`'i monkeypatch'leyebilir."""
    global _active
    if _active is None:
        from ._parallel_limits_source import load_parallel_limits

        _active = load_parallel_limits()
    return _active


def clamp_backlog_parallel(n: int) -> int:
    """`n`'i [1, etkin max] aralığına çeker."""
    return current_limits().clamp(n)


def needs_high_parallel_confirm(n: int) -> bool:
    """`n` onay gerektiren yüksek paralel mi?"""
    return current_limits().needs_confirm(n)


def validate_backlog_parallel(n: int) -> int:
    """İstek modelleri için (rcc aracı, iç uç): 1 ≤ n ≤ etkin max değilse ValueError.

    Pydantic `Field(le=…)` sınıf tanımında donar; doğrulayıcı her istekte etkin
    sınırı okur (test enjeksiyonu ve `.env` sabitlemesiyle tutarlı).
    """
    top = current_limits().max
    if not 1 <= int(n) <= top:
        raise ValueError(f"parallel 1–{top} aralığında olmalı (donanımdan hesaplanan üst sınır)")
    return int(n)


# Geriye uyum: eski sabit adları etkin sınırdan gelir (PEP 562; ilk erişimde yüklenir).
# Yeni kod `current_limits()` kullanır — test enjeksiyonu yalnız onu görür.
_LEGACY_NAMES = {
    "BACKLOG_MAX_PARALLEL": lambda lim: lim.max,
    "BACKLOG_CONFIRM_ABOVE": lambda lim: lim.confirm_above,
    "BACKLOG_RECOMMENDED_PARALLEL": lambda lim: lim.recommended,
    "BACKLOG_PARALLEL_OPTIONS": lambda lim: lim.options,
}


def __getattr__(name: str):
    getter = _LEGACY_NAMES.get(name)
    if getter is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getter(current_limits())
