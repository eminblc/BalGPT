"""EXEC-ENGINE-PLUGGABLE-001 — kodlama motoru kataloğu (kayıt tablosu, OCP).

Executor'ın bir maddeyi hangi kodlama CLI'siyle (Claude Code, Codex, Gemini, Cursor
Agent, Antigravity, yerel) uygulayacağı bir `EngineDescriptor` ile tarif edilir:
kimlik, taşıma yolu (Bridge `/query` mi `/engine/query` mi), menüde gösterilen model
listesi, effort seviyeleri, CLAUDE.md'yi kendiliğinden okuyup okumadığı, deneysel mi.

Yeni motor = `builtin.py`'de yeni tanım + kayıt satırı (+ Bridge'de `engines/` altında
argv/çıktı sınıfı). Seçim `if/else` zinciriyle değil bu kayıttan yapılır.

SRP: yalnız tanım + kayıt. Seçim kuralları `selection.py`, çağrı `transport.py`,
yönlendirme `dispatcher.py`'de.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from .._fault_probe import UpstreamEndpoint
from .probe_targets import ProbeTarget

#: Varsayılan motor — bugünkü davranış (Bridge `/query` → Claude Code CLI).
DEFAULT_ENGINE_ID = "claude-code"

# Bridge tarafındaki `CliEngine.safeModel` ile aynı kural: argv'ye tek eleman,
# `-` ile başlayamaz; `[]=,` cursor-agent parametreli modeli, `:/` ollama adları için.
_SAFE_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-.:/\[\]=,]{0,95}")


#: EXEC-ITEM-MODEL-1: effort seviyelerinin ağırlık sırası (düşükten yükseğe). Madde
#: sıralaması ve yükseltme bu sırayı kullanır; motorun kabul ettiği alt küme `effort_levels`.
EFFORT_ORDER: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class ModelTier:
    """EXEC-ITEM-MODEL-1: madde başı seçimde bir katman — sürüm değil AİLE + effort.

    Katmanlar motor tanımında hafiften ağıra sıralıdır (`EngineDescriptor.tiers`);
    kural tablosu katmanı adıyla anar, başarısız maddenin yükseltmesi bir sonraki
    katmana geçer. Ailenin hangi sürüme gideceği motorun aile eşlemesindedir.
    """

    name: str
    family: str
    effort: str


def effort_rank(effort: str | None) -> int:
    """`EFFORT_ORDER` içindeki sıra (+1); bilinmeyen / boş → 0."""
    try:
        return EFFORT_ORDER.index((effort or "").strip().lower()) + 1
    except ValueError:
        return 0


@dataclass(frozen=True)
class EngineModel:
    """Menüde gösterilen bir model: buton kimliği (alias), CLI'ye giden kimlik, başlık."""

    alias: str
    model_id: str
    label: str


@dataclass(frozen=True)
class EngineDescriptor:
    """Bir kodlama motorunun executor'a görünen yüzü."""

    engine_id: str
    label: str
    #: `transport.py`'deki taşıma kaydının anahtarı.
    transport: str
    models: tuple[EngineModel, ...] = ()
    #: CLI'ye iletilebilen effort seviyeleri; boş → effort hiç gönderilmez.
    effort_levels: frozenset[str] = field(default_factory=frozenset)
    #: Proje kökündeki CLAUDE.md'yi kendiliğinden yükler mi? Hayırsa istemin başına
    #: kural önsözü eklenir (AGENTS.md, yoksa CLAUDE.md) — `rules.py`.
    reads_claude_md: bool = False
    #: Ölçülmemiş / iskelet motor (yerel motorlar). Menüde işaretlenir.
    experimental: bool = False
    #: EXEC-ENGINE-PROBE-1: bağlantı beklemesinin yokladığı dış uç (`probe_targets.py`).
    #: `None` → yalnız Bridge yoklanır (hedefi bilinmeyen motor yanlış ucu yoklamasın).
    probe_target: ProbeTarget | None = None
    #: EXEC-ITEM-MODEL-1: madde başı seçimin katmanları (hafiften ağıra). Boş → bu motorda
    #: kural tablosu ve yükseltme uygulanmaz (madde etiketi yine çalışır).
    tiers: tuple[ModelTier, ...] = ()
    #: EXEC-ENGINE-CODEX-1: madde etiketindeki aile adı (`opus`, `sonnet`) → bu motorun model
    #: takma adı. Claude dışı motorun `[@opus/high]` etiketini tanıması için; boş → aile adı
    #: tanınmaz (etiket uyarıyla koşunun modeline düşer — bugünkü davranış).
    family_models: tuple[tuple[str, str], ...] = ()
    #: Aile (etiketsizse boş), effort ve madde başlığı → model kimliği ve effort.
    #: None, çözülen seçimin korunacağını belirtir. Sabit kimlikler bu yola girmez.
    worker_target: Callable[[str, str, str], tuple[str, str] | None] | None = None

    @property
    def supports_effort(self) -> bool:
        return bool(self.effort_levels)

    def family_aliases(self) -> dict[str, str]:
        """EXEC-ITEM-MODEL-1: aile → güncel sürüm takma adı. Ailesiz motor → boş."""
        return dict(self.family_models)

    def known_model_aliases(self) -> frozenset[str]:
        """EXEC-ITEM-MODEL-1: madde etiketinde sabit sürüm olarak kabul edilen takma adlar."""
        return frozenset(model.alias for model in self.models)

    def known_model_ids(self) -> frozenset[str]:
        """Etikette / zorlamada takma ad yerine yazılabilen tam CLI model kimlikleri."""
        return frozenset(model.model_id for model in self.models)

    def family_of(self, alias: str | None) -> str:
        """Takma adın ailesi (motor aile tanımıyorsa "")."""
        return ""

    def tier(self, name: str) -> ModelTier | None:
        return next((tier for tier in self.tiers if tier.name == name), None)

    def tier_of_family(self, family: str) -> ModelTier | None:
        return next((tier for tier in self.tiers if tier.family == family), None) if family else None

    def next_tier(self, tier: ModelTier) -> ModelTier | None:
        """Katman sırasında bir sonraki (daha ağır) katman; en ağırsa None."""
        index = self.tiers.index(tier) if tier in self.tiers else -1
        return self.tiers[index + 1] if 0 <= index < len(self.tiers) - 1 else None

    def probe_endpoint(self, settings: object) -> UpstreamEndpoint | None:
        """Bağlantı beklemesinde yoklanacak uç; motor hedef bildirmiyorsa `None`."""
        return self.probe_target.endpoint(settings) if self.probe_target is not None else None

    def resolve_model(self, alias: str | None) -> str:
        """Alias → CLI model kimliği; listede yoksa güvenli biçimdeyse aynen, değilse "" (CLI varsayılanı)."""
        value = (alias or "").strip()
        if not value:
            return ""
        for model in self.models:
            if value.lower() == model.alias:
                return model.model_id
        return value if _SAFE_MODEL_RE.fullmatch(value) else ""

    def effective_effort(self, effort: str | None, thinking: bool) -> str:
        """İletilecek effort: düşünme açık VE motor bu seviyeyi tanıyorsa; değilse "".

        Düşünme kapalıyken effort gönderilmemesi Claude Code yolunun bugünkü kuralıdır
        (VS Code UX'i); diğer motorlarda da aynı anahtar kullanılır — menü Claude dışı
        motorda effort seçilince düşünmeyi kendiliğinden açar.
        """
        return effort if thinking and effort in self.effort_levels else ""


@dataclass(frozen=True)
class ClaudeCodeDescriptor(EngineDescriptor):
    """Claude Code: model alias'ları canlı katalogdan çözülür (`llm_factory.resolve_model_alias`)."""

    def resolve_model(self, alias: str | None) -> str:
        from ....adapters.llm.llm_factory import resolve_model_alias

        return resolve_model_alias(alias)

    def family_aliases(self) -> dict[str, str]:
        from ....adapters.llm.model_catalog import FAMILY_CURRENT_ALIASES

        return dict(FAMILY_CURRENT_ALIASES)

    def known_model_aliases(self) -> frozenset[str]:
        from ....adapters.llm.model_catalog import get_model_catalog

        return frozenset(get_model_catalog().list_all_aliases_sync())

    def known_model_ids(self) -> frozenset[str]:
        from ....adapters.llm.model_catalog import get_model_catalog

        return frozenset(get_model_catalog().list_all_aliases_sync().values())

    def family_of(self, alias: str | None) -> str:
        from ....adapters.llm.model_catalog import family_of_alias

        return family_of_alias(alias)


class UnknownEngineError(ValueError):
    """Katalogda olmayan motor istendi (koşu başlamaz, madde sayacına yazılmaz)."""


class EngineCatalog:
    """Motor tanımlarının kaydı — kimlikten tanıma."""

    def __init__(self) -> None:
        self._items: dict[str, EngineDescriptor] = {}

    def register(self, descriptor: EngineDescriptor) -> None:
        if descriptor.engine_id in self._items:
            raise ValueError(f"motor zaten kayıtlı: {descriptor.engine_id}")
        self._items[descriptor.engine_id] = descriptor

    def get(self, engine_id: str | None) -> EngineDescriptor | None:
        return self._items.get((engine_id or "").strip().lower())

    def require(self, engine_id: str | None) -> EngineDescriptor:
        descriptor = self.get(engine_id)
        if descriptor is None:
            raise UnknownEngineError(
                f"Bilinmeyen kodlama motoru: {engine_id!r} (geçerli: {', '.join(self.ids())})",
            )
        return descriptor

    def ids(self) -> tuple[str, ...]:
        return tuple(self._items)

    def descriptors(self) -> tuple[EngineDescriptor, ...]:
        return tuple(self._items.values())
