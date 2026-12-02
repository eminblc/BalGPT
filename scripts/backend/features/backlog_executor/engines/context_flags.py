"""EXEC-MINIMAL-CONTEXT-1 — executor oturumlarının CLI bağlam bayrakları (Bridge `/query` gövdesi).

Madde ve birleştirme oturumları her turda aynı sabit bağlamı yeniden okur; skill listesi ve
claude.ai MCP bağlayıcıları (Docs / Drive) executor'ın kullanmadığı ama her çağrıda ödediği
eklerdir. `minimal` açıkken Bridge CLI'ye skill/MCP/Workflow'u kapatan bayrakları ekler
(`claude-code-bridge/_cli_args.js` `MINIMAL_CONTEXT_ARGS`; sonda sonuçları orada). Agent aracı
açık kalır.

EXEC-EXCLUDE-DYNAMIC-1: `exclude_dynamic` CLI'nin `--exclude-dynamic-system-prompt-sections`
bayrağıdır (sistem isteminin dizine özgü parçası ilk mesaja taşınır). Yuva bazlı açılır ki bir gece
A/B ölçülebilsin (`exec_token_night.py --arms` ile `{"slots": {"w1": "…"}}`); sonda kazancı küçük
bulduğu için varsayılan hiçbir yuvada açık değildir.

Kaynak sırası: genel ayar (`BACKLOG_MINIMAL_CONTEXT`, varsayılan açık; `BACKLOG_EXCLUDE_DYNAMIC_SLOTS`,
varsayılan boş) < proje `metadata.executor_context` (`minimal`, `exclude_dynamic_slots`). Koşu sonu not analizi oturumu
bu politikayı KULLANMAZ: `executor-notes` skill'ine dayanır (`_notes_analysis.py`), skill listesi
gerekir — onun dispatcher'ı `ContextFlagsPolicy.disabled()` ile kurulur.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import PurePath

logger = logging.getLogger(__name__)

METADATA_KEY = "executor_context"
# Worktree yuvasının dizin adı (`.exec-worktrees/<proje>/<run8>/w<k>`, `_worktrees.py`).
_SLOT_RE = re.compile(r"w\d+")


@dataclass(frozen=True)
class ContextFlags:
    """Tek bir oturumun bayrakları."""

    minimal: bool = False
    exclude_dynamic: bool = False

    def _named(self) -> tuple[tuple[str, str, bool], ...]:
        """(etiket, gövde alanı, açık mı) — yeni bayrak = yeni satır."""
        return (
            ("minimal", "minimal_context", self.minimal),
            ("exclude_dynamic", "exclude_dynamic", self.exclude_dynamic),
        )

    def body(self) -> dict:
        """Bridge `/query` gövdesine eklenecek alanlar (kapalı bayrak hiç gönderilmez)."""
        return {key: True for _, key, on in self._named() if on}

    def label(self) -> str:
        """Ölçüm kaydı için kısa etiket (`task_token_usage.context_flags`); hepsi kapalıysa ""."""
        return ",".join(name for name, _, on in self._named() if on)


def _project_context(project: dict | None) -> dict:
    if not isinstance(project, dict):
        return {}
    raw = project.get("metadata")
    try:
        meta = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
    except (TypeError, ValueError):
        return {}
    value = meta.get(METADATA_KEY) if isinstance(meta, dict) else None
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class ContextFlagsPolicy:
    """Koşunun bağlam politikası: oturumun yoluna göre bayrakları verir."""

    minimal: bool = False
    exclude_dynamic_slots: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def disabled(cls) -> "ContextFlagsPolicy":
        return cls()

    @classmethod
    def for_run(cls, settings: object, project: dict | None) -> "ContextFlagsPolicy":
        minimal = bool(getattr(settings, "backlog_minimal_context", True))
        override = _project_context(project).get("minimal")
        if isinstance(override, bool):
            minimal = override
        elif override is not None:
            logger.warning("metadata.%s.minimal bool değil, yok sayıldı: %r", METADATA_KEY, override)
        return cls(minimal=minimal, exclude_dynamic_slots=cls._slots(settings, project))

    @staticmethod
    def _slots(settings: object, project: dict | None) -> frozenset[str]:
        raw = _project_context(project).get("exclude_dynamic_slots")
        if raw is None:
            raw = str(getattr(settings, "backlog_exclude_dynamic_slots", "") or "").split(",")
        if not isinstance(raw, (list, tuple)):
            logger.warning("metadata.%s.exclude_dynamic_slots liste değil, yok sayıldı: %r", METADATA_KEY, raw)
            return frozenset()
        slots = {str(slot).strip().lower() for slot in raw if str(slot).strip()}
        bad = {slot for slot in slots if not _SLOT_RE.fullmatch(slot)}
        if bad:
            logger.warning("exclude_dynamic_slots tanınmayan yuva(lar) yok sayıldı: %s", sorted(bad))
        return frozenset(slots - bad)

    def flags_for(self, project_path: str) -> ContextFlags:
        slot = PurePath(project_path or "").name.lower()
        return ContextFlags(minimal=self.minimal, exclude_dynamic=slot in self.exclude_dynamic_slots)
