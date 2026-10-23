"""EXEC-ENGINE-PLUGGABLE-001 — Claude dışı motorlara proje kurallarının ulaşması.

Claude Code proje kökündeki `CLAUDE.md`'yi kendiliğinden yükler; Codex / Gemini /
Cursor / Antigravity yüklemez (çoğu `AGENTS.md` okur, bazısı hiçbirini). İki parça:

  * `RulesPreamble` — Claude dışı motorun istemine, işe başlamadan önce proje
    kökündeki `AGENTS.md`'yi (yoksa `CLAUDE.md`'yi) okumasını ZORUNLU kılan ortak
    önsöz ekler.
  * `RulesFileAudit` — koşu başında projenin `AGENTS.md`'si eksik ya da
    `CLAUDE.md`'den çok kısaysa (kuralların bir kısmı motorlara hiç ulaşmaz)
    uyarı nedeni üretir; bildirimi çağıran yapar.
"""
from __future__ import annotations

from enum import Enum
from pathlib import Path

AGENTS_FILE = "AGENTS.md"
CLAUDE_FILE = "CLAUDE.md"


class RulesPreamble:
    """İstemin başına "önce kural dosyasını oku" önsözü."""

    def rules_file(self, project_path: str) -> Path | None:
        root = Path(project_path)
        for name in (AGENTS_FILE, CLAUDE_FILE):
            candidate = root / name
            if candidate.is_file():
                return candidate
        return None

    def apply(self, prompt: str, project_path: str) -> str:
        rules = self.rules_file(project_path)
        if rules is None:
            head = (
                f"Proje kökünde `{AGENTS_FILE}` ya da `{CLAUDE_FILE}` yok; aşağıdaki kurallara "
                f"ve projenin mevcut kod düzenine uy.\n"
            )
        else:
            head = (
                f"İŞE BAŞLAMADAN ÖNCE `{rules}` dosyasını baştan sona oku ve kurallarına eksiksiz uy "
                f"— bu motor proje kurallarını kendiliğinden yüklemez. Görevde \"CLAUDE.md kuralları\" "
                f"denen yer bu dosyadır; kurallardaki \"Claude\" / \"Claude Code\" atıfları senin için de "
                f"geçerlidir.\n"
            )
        return f"{head}\n{prompt}"


class RulesWarning(str, Enum):
    MISSING = "missing"   # CLAUDE.md var, AGENTS.md yok
    SHORT = "short"       # AGENTS.md, CLAUDE.md'nin yarısından kısa


class RulesFileAudit:
    """Projenin AGENTS.md'si Claude dışı motorlar için yeterli mi?"""

    #: AGENTS.md bu oranın altındaysa (CLAUDE.md boyutuna göre) "çok kısa" sayılır.
    SHORT_RATIO = 0.5

    def check(self, project_root: str | Path) -> RulesWarning | None:
        root = Path(project_root)
        claude = root / CLAUDE_FILE
        agents = root / AGENTS_FILE
        if not claude.is_file():
            return None   # karşılaştırılacak kural yok — önsöz zaten AGENTS.md'ye ya da hiçbirine bakar
        if not agents.is_file():
            return RulesWarning.MISSING
        if agents.stat().st_size < claude.stat().st_size * self.SHORT_RATIO:
            return RulesWarning.SHORT
        return None
