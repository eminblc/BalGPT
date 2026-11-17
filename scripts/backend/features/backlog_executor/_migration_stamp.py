"""EXEC-MIGRATION-TIMESTAMP-UNIQUE-001 — paralel dallar aynı göç damgasını seçmesin.

Sorun: zaman damgalı göç dizini (Prisma `prisma/migrations/<YYYYMMDDHHMMSS>_<ad>/`) olan projede
paralel iki madde ajanı aynı "yuvarlak" damgayı (`…300000`) seçti; çakışma ancak dallar taban
dala birleştikten sonra hedef projenin damga tekilliği testinde görüldü.

Çözüm (madde istemi): göç dizini olan projede ajana maddeye özgü damga verilir —
  * son 4 hane madde kimliğinin karmasından türetilir (aynı tabandan kesilen paralel dallar farklı
    damga alır; kimlik aynı kaldıkça damga da aynı kalır),
  * ilk 10 hane mevcut en yeni damganın ilk 10 hanesinden (ya da bugünün `YYYYMMDD00`'ından) büyüktür
    (göç sırası korunur),
  * önerilen damga hiçbir göç dizininde yoktur (varsa ilk 10 hane bir artırılır).

SRP: dizin bulma (`MigrationDirLocator`), damga hesabı (`MigrationStampPlanner`) ve istem metni
(`MigrationStampRule`) ayrı sınıflardır; runner yalnız `render`ı çağırır. Göç dizini olmayan
projede kural boş döner — istem değişmez.
"""
from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)

STAMP_DIGITS = 14
SUFFIX_DIGITS = 4
_PREFIX_DIGITS = STAMP_DIGITS - SUFFIX_DIGITS
_STAMP_RE = re.compile(rf"^(\d{{{STAMP_DIGITS}}})_")
# Proje kökünden göreli aranan göç dizini kalıpları (yeni ORM = yeni kalıp).
DEFAULT_MIGRATION_PATTERNS: tuple[str, ...] = (
    "prisma/migrations",
    "*/prisma/migrations",
    "*/*/prisma/migrations",
)
# Bağımlılık / araç dizinlerindeki göçler projenin değildir.
_IGNORED_PARTS = frozenset({"node_modules", ".git", ".executor", "dist", "build"})


def item_stamp_suffix(item_id: str) -> str:
    """Madde kimliğinden deterministik 4 haneli damga soneki."""
    digest = hashlib.sha256(item_id.encode("utf-8")).hexdigest()
    return f"{int(digest[:8], 16) % 10 ** SUFFIX_DIGITS:0{SUFFIX_DIGITS}d}"


class MigrationDirLocator:
    """Proje ağacında zaman damgalı göç dizinlerini bulur (bağımlılık dizinleri hariç)."""

    def __init__(self, patterns: tuple[str, ...] = DEFAULT_MIGRATION_PATTERNS) -> None:
        self._patterns = patterns

    def locate(self, root: Path) -> tuple[Path, ...]:
        if not root.is_dir():
            return ()
        found: set[Path] = set()
        for pattern in self._patterns:
            for candidate in root.glob(pattern):
                rel = candidate.relative_to(root)
                if candidate.is_dir() and not _IGNORED_PARTS.intersection(rel.parts):
                    found.add(candidate)
        return tuple(sorted(found))


@dataclass(frozen=True)
class MigrationStampPlan:
    directories: tuple[str, ...]   # proje kökünden göreli
    latest: str | None
    suffix: str
    suggested: str


class MigrationStampPlanner:
    """Maddeye özgü, mevcutlardan büyük ve kullanılmamış göç damgası hesaplar."""

    def __init__(self, locator: MigrationDirLocator, today: Callable[[], date] = date.today) -> None:
        self._locator = locator
        self._today = today

    def plan(self, root: Path, item_id: str) -> MigrationStampPlan | None:
        directories = self._locator.locate(root)
        if not directories:
            return None
        existing = self._existing_stamps(directories)
        latest = max(existing) if existing else None
        suffix = item_stamp_suffix(item_id)
        prefix = int(self._today().strftime("%Y%m%d") + "00")
        if latest is not None:
            prefix = max(prefix, int(latest[:_PREFIX_DIGITS]) + 1)
        while f"{prefix}{suffix}" in existing:
            prefix += 1
        return MigrationStampPlan(
            directories=tuple(str(d.relative_to(root)) for d in directories),
            latest=latest,
            suffix=suffix,
            suggested=f"{prefix}{suffix}",
        )

    @staticmethod
    def _existing_stamps(directories: tuple[Path, ...]) -> set[str]:
        stamps: set[str] = set()
        for directory in directories:
            try:
                names = [entry.name for entry in directory.iterdir()]
            except OSError as exc:
                logger.warning("EXEC-MIGRATION-STAMP: göç dizini okunamadı (%s): %s", directory, exc)
                continue
            stamps.update(match.group(1) for name in names if (match := _STAMP_RE.match(name)))
        return stamps


class MigrationStampRule:
    """Madde istemine eklenen göç damgası kuralı (göç dizini yoksa boş)."""

    def __init__(self, planner: MigrationStampPlanner) -> None:
        self._planner = planner

    def render(self, root: Path, item_id: str) -> str:
        try:
            plan = self._planner.plan(root, item_id)
        except OSError as exc:   # kural istemi düşürmesin
            logger.warning("EXEC-MIGRATION-STAMP: damga hesaplanamadı (%s): %s", root, exc)
            return ""
        if plan is None:
            return ""
        dirs = ", ".join(f"`{d}`" for d in plan.directories)
        latest = f"en yeni mevcut damga `{plan.latest}`" if plan.latest else "henüz göç yok"
        return (
            f"- Göç damgası: projede zaman damgalı göç dizini var ({dirs}; {latest}). Bu madde yeni göç "
            f"açarsa damgası `{plan.suggested}` olsun; birden çok göç gerekirse ilk {_PREFIX_DIGITS} haneyi "
            f"birer artır, son {SUFFIX_DIGITS} hane (`{plan.suffix}`) sabit kalır. Son {SUFFIX_DIGITS} hane madde "
            f"kimliğinden türetildi: paralel dallardaki maddeler aynı damgayı seçmesin diye. Göç aracı "
            f"(`prisma migrate dev` …) kendi damgasını verirse dizini bu damgayla yeniden adlandır; "
            f"\"yuvarlak\" damga (`…000000`, `…300000`) seçme. Commit'ten önce damganın göç dizinlerinin "
            f"hiçbirinde başka bir göçte bulunmadığını ve en yeni mevcut damgadan büyük olduğunu doğrula.\n"
        )


def default_migration_stamp_rule() -> MigrationStampRule:
    return MigrationStampRule(MigrationStampPlanner(MigrationDirLocator()))
