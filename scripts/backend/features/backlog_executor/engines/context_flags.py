"""EXEC-MINIMAL-CONTEXT-1 — executor oturumlarının CLI bağlam bayrakları (Bridge `/query` gövdesi).

Madde ve birleştirme oturumları her turda aynı sabit bağlamı yeniden okur; skill listesi ve
claude.ai MCP bağlayıcıları (Docs / Drive) executor'ın kullanmadığı ama her çağrıda ödediği
eklerdir. `minimal` açıkken Bridge CLI'ye skill/MCP/Workflow'u kapatan bayrakları ekler
(`claude-code-bridge/_cli_args.js` `MINIMAL_CONTEXT_ARGS`; sonda sonuçları orada). Agent aracı
açık kalır.

Kaynak sırası: genel ayar (`BACKLOG_MINIMAL_CONTEXT`, varsayılan açık) < proje
`metadata.executor_context.minimal` (proje kapatabilir / açabilir). Koşu sonu not analizi oturumu
bu politikayı KULLANMAZ: `executor-notes` skill'ine dayanır (`_notes_analysis.py`), skill listesi
gerekir — onun dispatcher'ı `ContextFlagsPolicy.disabled()` ile kurulur.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

METADATA_KEY = "executor_context"


@dataclass(frozen=True)
class ContextFlags:
    """Tek bir oturumun bayrakları."""

    minimal: bool = False

    def body(self) -> dict:
        """Bridge `/query` gövdesine eklenecek alanlar (kapalı bayrak hiç gönderilmez)."""
        return {"minimal_context": True} if self.minimal else {}

    def label(self) -> str:
        """Ölçüm kaydı için kısa etiket (`task_token_usage.context_flags`); hepsi kapalıysa ""."""
        return ",".join(name for name, on in (("minimal", self.minimal),) if on)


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
        return cls(minimal=minimal)

    def flags_for(self, project_path: str) -> ContextFlags:
        return ContextFlags(minimal=self.minimal)
