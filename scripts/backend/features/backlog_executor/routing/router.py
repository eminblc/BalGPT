"""EXEC-ITEM-MODEL-1 — madde başı model / effort seçimi.

Öncelik (alan başına — model ve effort ayrı ayrı çözülür):

    koşunun zorlaması (`force_model` / `force_effort`)
      > madde etiketi (`[@opus/high]`)
        > kural tablosu (`rules.py`, proje geçersiz kılmasıyla)
          > koşunun modeli / effort'u (bugünkü run parametresi)

Geçersiz bir kaynak (tanınmayan etiket, motorun bilmediği kural hedefi) uyarı loglar ve
bir sonraki kaynağa düşer; madde hiçbir zaman atlanmaz.

Başarısızlıkta yükseltme: madde satırında deneme sayacı varsa (` (1/3 başarısız)` — önceki
deneme başarısız oldu) ve seçilen model bir sonraki katmanı olan bir katmanın ailesindense
(hafif = sonnet), seçim bir sonraki katmana (ağır = opus) çıkar. Zorlama yükseltilmez.
Seçim aynı madde için belirlenimci olduğundan (aynı etiket/kural) sayaç > 0 "önceki deneme
de bu katmandaydı" demektir.

Thinking / effort iletimi: Bridge'e effort yalnız `thinking` açıkken gider (motor kuralı,
`EngineDescriptor.effective_effort`). Effort madde başı seçildiyse (zorlama / etiket / kural /
yükseltme) o maddenin çağrısında thinking AÇILIR — aksi halde koşu thinking'siz başlatılınca
seçilen effort sessizce düşerdi. Effort koşudan geliyorsa koşunun thinking'i aynen kalır.

Seçimin sonucu `ItemRoute.selection`'dır (motor + CLI model kimliği + effort + thinking);
dispatcher maddenin çağrısında onu kullanır (`EngineDispatcher.assign`).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .._formats import BacklogItem, retry_count
from ..engines.catalog import EngineDescriptor, ModelTier, effort_rank
from ..engines.selection import EngineSelection
from .rules import ModelRule, ModelRuleTable
from .vocabulary import ModelVocabulary, ResolvedModel

logger = logging.getLogger(__name__)

SOURCE_FORCE = "force"
SOURCE_TAG = "tag"
SOURCE_RULE = "rule"
SOURCE_PROFILE = "profile"
SOURCE_RUN = "run"
SOURCE_ESCALATION = "escalation"


class InvalidForceModelError(ValueError):
    """Koşunun `force_model`'i motorda çözülemiyor (koşu başlamaz)."""


@dataclass(frozen=True)
class RunModelRequest:
    """Koşunun model / effort parametreleri (+ EXEC-ITEM-MODEL-1 zorlaması)."""

    model: str = ""
    effort: str = ""
    thinking: bool = False
    force_model: str = ""
    force_effort: str = ""


@dataclass(frozen=True)
class ItemRoute:
    """Bir maddenin çözülmüş seçimi."""

    item_id: str
    selection: EngineSelection
    #: Çözülen takma ad (ör. "opus55"); model koşudan geliyorsa koşunun model parametresi.
    model: str
    model_source: str
    effort: str
    effort_source: str
    #: Etiketin / kuralın istediği ad (ör. "opus" → model "opus55"); yoksa "".
    requested_model: str = ""
    tier: str = ""
    rule: str = ""
    escalated_from: str = ""
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def engine_id(self) -> str:
        return self.selection.engine_id

    @property
    def weight(self) -> tuple[int, int]:
        """Sıralama ağırlığı: (katman sırası, effort sırası) — büyük olan önce başlar."""
        descriptor = self.selection.descriptor
        tier = descriptor.tier_of_family(descriptor.family_of(self.model))
        tier_rank = descriptor.tiers.index(tier) + 1 if tier is not None else 0
        return tier_rank, effort_rank(self.effort)

    def to_progress(self) -> dict:
        record = {
            "model": self.model,
            "model_id": self.selection.model,
            "model_source": self.model_source,
            "effort": self.selection.effort,
            "effort_source": self.effort_source,
        }
        if self.requested_model and self.requested_model != self.model:
            record["model_requested"] = self.requested_model
        if self.rule:
            record["rule"] = self.rule
        if self.escalated_from:
            record["escalated_from"] = self.escalated_from
        if self.warnings:
            record["warnings"] = list(self.warnings)
        return record

    def describe(self) -> str:
        parts = [f"model={self.model or '-'}({self.model_source})"]
        if self.requested_model and self.requested_model != self.model:
            parts[0] += f" ← {self.requested_model}"
        parts.append(f"model_id={self.selection.model or '-'}")
        parts.append(f"effort={self.selection.effort or '-'}({self.effort_source})")
        if self.rule:
            parts.append(f"kural={self.rule}")
        if self.escalated_from:
            parts.append(f"yükseltildi←{self.escalated_from}")
        return " ".join(parts)


@dataclass(frozen=True)
class _Pick:
    source: str
    resolved: ResolvedModel | None = None
    effort: str = ""
    rule: str = ""


class ItemModelRouter:
    """Koşunun ana motoru + kural tablosu + koşu isteği → madde başına `ItemRoute`."""

    def __init__(self, base: EngineSelection, rules: ModelRuleTable, request: RunModelRequest) -> None:
        self._base = base
        self._descriptor: EngineDescriptor = base.descriptor
        self._vocab = ModelVocabulary(base.descriptor)
        self._rules = rules
        self._request = request
        self._force_model = self._resolve_force_model(request.force_model)
        self._force_effort = self._resolve_force_effort(request.force_effort)
        self._cache: dict[str, ItemRoute] = {}

    # ── Koşu düzeyi doğrulama ─────────────────────────────────────────

    def _resolve_force_model(self, value: str) -> ResolvedModel | None:
        if not value:
            return None
        resolved = self._vocab.resolve(value)
        if resolved is None:
            raise InvalidForceModelError(
                f"force_model {value!r} {self._descriptor.engine_id} motorunda tanınmıyor",
            )
        if resolved.warning:
            logger.warning("Backlog force_model: %s", resolved.warning)
        return resolved

    def _resolve_force_effort(self, value: str) -> str:
        if not value:
            return ""
        effort = self._vocab.effort(value)
        if effort is None:
            raise InvalidForceModelError(
                f"force_effort {value!r} {self._descriptor.engine_id} motorunda geçerli değil",
            )
        return effort

    # ── Madde ─────────────────────────────────────────────────────────

    def route(self, item: BacklogItem) -> ItemRoute:
        cached = self._cache.get(item["item_id"])
        if cached is None:
            cached = self._cache[item["item_id"]] = self._route(item)
        return cached

    def weight(self, item: BacklogItem) -> tuple[int, int]:
        return self.route(item).weight

    def _route(self, item: BacklogItem) -> ItemRoute:
        warnings: list[str] = []
        rule = self._rules.match(item)
        tag_model, tag_effort = self._tag(item, warnings)
        rule_model, rule_effort = self._rule_target(rule, warnings)

        model_pick = self._first_model((
            _Pick(SOURCE_FORCE, self._force_model) if self._force_model else None,
            _Pick(SOURCE_TAG, tag_model) if tag_model else None,
            _Pick(SOURCE_RULE, rule_model, rule=rule.name) if rule_model and rule else None,
        ))
        effort_pick = self._first_effort((
            _Pick(SOURCE_FORCE, effort=self._force_effort) if self._force_effort else None,
            _Pick(SOURCE_TAG, effort=tag_effort) if tag_effort else None,
            _Pick(SOURCE_RULE, effort=rule_effort, rule=rule.name) if rule_effort and rule else None,
        ))
        model_alias = model_pick.resolved.alias if model_pick.resolved else self._request.model
        effort = effort_pick.effort if effort_pick.source != SOURCE_RUN else self._request.effort
        model_source, effort_source = model_pick.source, effort_pick.source

        worker = self._worker_target(item, model_pick, effort_pick)
        if worker is not None:
            model_alias, worker_effort = worker
            if model_source == SOURCE_RUN:
                model_source = SOURCE_PROFILE
            if effort_source != SOURCE_FORCE:
                if effort_source == SOURCE_RUN or effort != worker_effort:
                    effort_source = SOURCE_PROFILE
                effort = worker_effort

        escalated_from = ""
        escalation = self._escalation(item, model_alias, model_source)
        if escalation is not None:
            escalated_from = model_alias or "-"
            model_alias = self._vocab.family_alias(escalation.family)
            model_source = SOURCE_ESCALATION
            # Karşılaştırma iletilecek effort'la: koşunun effort'u thinking kapalıyken gitmez.
            sent = effort if effort_source != SOURCE_RUN else self._base.effort
            if effort_rank(escalation.effort) > effort_rank(sent):
                effort, effort_source = escalation.effort, SOURCE_ESCALATION

        selection = self._selection(model_alias, model_source, effort, effort_source)
        requested = model_pick.resolved.requested if model_pick.resolved else ""
        rule_name = rule.name if rule and SOURCE_RULE in (model_pick.source, effort_pick.source) else ""
        return ItemRoute(
            item_id=item["item_id"],
            selection=selection,
            model=model_alias or "",
            model_source=model_source,
            effort=effort or "",
            effort_source=effort_source,
            requested_model=requested,
            rule=rule_name,
            escalated_from=escalated_from,
            warnings=tuple(warnings),
        )

    def _worker_target(
        self, item: BacklogItem, model: _Pick, effort: _Pick,
    ) -> tuple[str, str] | None:
        target = self._descriptor.worker_target
        if target is None or (model.resolved and not model.resolved.family):
            return None  # Sabit CLI modeli, aile karşılığıyla değiştirilmez.
        family = model.resolved.family if model.resolved else ""
        # Kimlik, tablo sütunları ve uzun kabul açıklamaları sınıflandırmaya karışmasın.
        _, found, remainder = item["text"].partition(item["item_id"])
        title = (remainder if found else item["text"]).lstrip("] |").partition("|")[0].partition(" — ")[0]
        # Aile zorlandıysa yalnız aile/efor eşlemesi uygulanır.
        return target(family, effort.effort, "" if model.source == SOURCE_FORCE else title)

    def _tag(self, item: BacklogItem, warnings: list[str]) -> tuple[ResolvedModel | None, str]:
        raw_model = item.get("model_tag")
        if raw_model is None:
            return None, ""
        raw_effort = item.get("effort_tag") or ""
        resolved = self._vocab.resolve(raw_model) if raw_model else None
        if raw_model and resolved is None:
            warnings.append(f"etiket modeli tanınmıyor: {raw_model!r} — sonraki kaynağa düşüldü")
        elif resolved is not None and resolved.warning:
            warnings.append(resolved.warning)
        effort = self._vocab.effort(raw_effort) if raw_effort else None
        if raw_effort and effort is None:
            warnings.append(f"etiket effort'u geçersiz: {raw_effort!r} — sonraki kaynağa düşüldü")
        return resolved, effort or ""

    def _rule_target(self, rule: ModelRule | None, warnings: list[str]) -> tuple[ResolvedModel | None, str]:
        if rule is None:
            return None, ""
        target = rule.target
        model_name, effort_name = target.model, target.effort
        if target.tier:
            tier = self._descriptor.tier(target.tier)
            if tier is None:
                # Katmansız motorda (Claude dışı) kural tablosu sessizce uygulanmaz.
                if self._descriptor.tiers:
                    warnings.append(f"kural {rule.name}: {target.tier!r} katmanı tanımlı değil")
                return None, ""
            model_name = model_name or tier.family
            effort_name = effort_name or tier.effort
        resolved = self._vocab.resolve(model_name) if model_name else None
        if model_name and resolved is None:
            warnings.append(f"kural {rule.name}: model {model_name!r} bu motorda tanınmıyor")
        effort = self._vocab.effort(effort_name) if effort_name else None
        return resolved, effort or ""

    @staticmethod
    def _first_model(picks: tuple[_Pick | None, ...]) -> _Pick:
        return next((p for p in picks if p is not None and p.resolved is not None), _Pick(SOURCE_RUN))

    @staticmethod
    def _first_effort(picks: tuple[_Pick | None, ...]) -> _Pick:
        return next((p for p in picks if p is not None and p.effort), _Pick(SOURCE_RUN))

    def _escalation(self, item: BacklogItem, model_alias: str, source: str) -> ModelTier | None:
        if source == SOURCE_FORCE or retry_count(item["text"]) <= 0:
            return None
        tier = self._descriptor.tier_of_family(self._descriptor.family_of(model_alias))
        nxt = self._descriptor.next_tier(tier) if tier is not None else None
        return nxt if nxt is not None and self._vocab.family_alias(nxt.family) else None

    def _selection(self, model_alias: str, model_source: str, effort: str, effort_source: str) -> EngineSelection:
        descriptor = self._descriptor
        model_id = descriptor.resolve_model(model_alias) if model_source != SOURCE_RUN else self._base.model
        if effort_source == SOURCE_RUN:
            return EngineSelection(descriptor, model_id, self._base.effort, self._base.thinking)
        # Madde başı effort seçildi → thinking açılır, effort gerçekten iletilir.
        return EngineSelection(descriptor, model_id, descriptor.effective_effort(effort, True), True)
