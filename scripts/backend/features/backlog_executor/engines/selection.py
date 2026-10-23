"""EXEC-ENGINE-PLUGGABLE-001 — koşunun motor seçimi (proje varsayılanı + koşu başına).

Öncelik: koşu parametresi (`/internal/backlog/execute` · `backlog_run` aracı · menü)
> projenin varsayılanı (`projects.metadata.executor_engine`) > `claude-code`.

Proje ayarı (hepsi isteğe bağlı):

    metadata.executor_engine = {
        "engine": "codex",              # projenin varsayılan motoru
        "model": "gpt-5-codex",         # o motor için varsayılan model (alias ya da kimlik)
        "fallbackEngine": "claude-code" # EXEC-ENGINE-FALLBACK-001 — yedek motor (yoksa KAPALI)
        "fallbackModel": "opus5"
    }

Model kuralı: koşuya model verildiyse o, seçilen motor için yorumlanır; verilmediyse
ve motor projenin varsayılanıysa projenin modeli; yoksa CLI'nin kendi varsayılanı.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from .catalog import DEFAULT_ENGINE_ID, EngineCatalog, EngineDescriptor

logger = logging.getLogger(__name__)

METADATA_KEY = "executor_engine"


@dataclass(frozen=True)
class EngineSelection:
    """Koşuda bir motorun çözülmüş kullanımı."""

    descriptor: EngineDescriptor
    model: str = ""      # CLI'ye giden model kimliği ("" = CLI varsayılanı)
    effort: str = ""     # iletilecek effort ("" = gönderilmez)
    thinking: bool = False

    @property
    def engine_id(self) -> str:
        return self.descriptor.engine_id

    @property
    def label(self) -> str:
        return f"{self.engine_id} · {self.model}" if self.model else self.engine_id


@dataclass(frozen=True)
class EnginePlan:
    """Koşunun motor planı: ana motor + (EXEC-ENGINE-FALLBACK-001) isteğe bağlı yedek motor."""

    primary: EngineSelection
    fallback: EngineSelection | None = None


@dataclass(frozen=True)
class ProjectEngineConfig:
    """`metadata.executor_engine` — bozuk ya da eksikse boş (varsayılan davranış)."""

    engine: str = ""
    model: str = ""
    fallback_engine: str = ""
    fallback_model: str = ""

    @classmethod
    def from_project(cls, project: dict | None) -> "ProjectEngineConfig":
        if not isinstance(project, dict):
            return cls()
        raw_meta = project.get("metadata")
        try:
            meta = json.loads(raw_meta) if isinstance(raw_meta, str) and raw_meta else (raw_meta or {})
        except (TypeError, ValueError):
            return cls()
        raw = meta.get(METADATA_KEY) if isinstance(meta, dict) else None
        if not isinstance(raw, dict):
            return cls()

        def text(key: str) -> str:
            value = raw.get(key)
            return value.strip() if isinstance(value, str) else ""

        return cls(
            engine=text("engine"),
            model=text("model"),
            fallback_engine=text("fallbackEngine"),
            fallback_model=text("fallbackModel"),
        )


class EngineSelectionResolver:
    """Koşu parametreleri + proje ayarı → `EngineSelection` (katalog üzerinden)."""

    def __init__(self, catalog: EngineCatalog) -> None:
        self._catalog = catalog

    def primary(
        self,
        config: ProjectEngineConfig,
        engine: str | None,
        model: str | None,
        effort: str | None,
        thinking: bool,
    ) -> EngineSelection:
        """Koşunun ana motoru. Bilinmeyen motor → `UnknownEngineError` (koşu başlamaz)."""
        engine_id = (engine or "").strip() or config.engine or DEFAULT_ENGINE_ID
        descriptor = self._catalog.require(engine_id)
        alias = model or (config.model if descriptor.engine_id == config.engine else "")
        return self._select(descriptor, alias, effort, thinking)

    def plan(
        self,
        config: ProjectEngineConfig,
        engine: str | None,
        model: str | None,
        effort: str | None,
        thinking: bool,
    ) -> EnginePlan:
        """Ana motor + yedek motor (EXEC-ENGINE-FALLBACK-001; proje ayarı yoksa KAPALI)."""
        primary = self.primary(config, engine, model, effort, thinking)
        return EnginePlan(primary, self.fallback(config, primary, effort, thinking))

    def fallback(
        self, config: ProjectEngineConfig, primary: EngineSelection, effort: str | None, thinking: bool,
    ) -> EngineSelection | None:
        """`fallbackEngine` — yoksa, bilinmiyorsa ya da ana motorla aynıysa None (yedek yok).

        Bozuk yedek ayarı koşuyu durdurmaz (yalnız uyarı): yedek bir güvenlik ağıdır,
        ana motorla çalışmanın ön koşulu değil. Effort, koşunun isteği yedek motor
        için yeniden yorumlanır; model `fallbackModel` (yoksa CLI'nin varsayılanı).
        """
        if not config.fallback_engine:
            return None
        descriptor = self._catalog.get(config.fallback_engine)
        if descriptor is None:
            logger.warning("executor_engine.fallbackEngine bilinmiyor, yedek kapalı: %s", config.fallback_engine)
            return None
        if descriptor.engine_id == primary.engine_id:
            logger.warning("executor_engine.fallbackEngine ana motorla aynı (%s), yedek kapalı", descriptor.engine_id)
            return None
        return self._select(descriptor, config.fallback_model, effort, thinking)

    def _select(
        self, descriptor: EngineDescriptor, alias: str | None, effort: str | None, thinking: bool,
    ) -> EngineSelection:
        return EngineSelection(
            descriptor=descriptor,
            model=descriptor.resolve_model(alias),
            effort=descriptor.effective_effort(effort, bool(thinking)),
            thinking=bool(thinking),
        )


def offered_engines(settings: object, catalog: EngineCatalog) -> tuple[EngineDescriptor, ...]:
    """Menüde sunulan motorlar (`BACKLOG_ENGINES`, virgüllü). Varsayılan yalnız claude-code.

    Bilinmeyen kimlik yok sayılır (uyarıyla); ayar okunamazsa yalnız varsayılan motor —
    menü bu durumda bugünkü gibi doğrudan Claude model listesini gösterir.
    """
    raw = getattr(settings, "backlog_engines", "")
    if not isinstance(raw, str) or not raw.strip():
        return (catalog.require(DEFAULT_ENGINE_ID),)
    offered: list[EngineDescriptor] = []
    for part in raw.split(","):
        descriptor = catalog.get(part)
        if descriptor is None:
            if part.strip():
                logger.warning("BACKLOG_ENGINES: bilinmeyen motor yok sayıldı: %s", part.strip())
            continue
        if descriptor not in offered:
            offered.append(descriptor)
    return tuple(offered) or (catalog.require(DEFAULT_ENGINE_ID),)
