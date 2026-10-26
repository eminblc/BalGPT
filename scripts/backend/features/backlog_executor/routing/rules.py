"""EXEC-ITEM-MODEL-1 — etiketsiz maddeler için model kural tablosu (veri odaklı, OCP).

Her kural bir satırdır: `{"name": …, "when": {<eşleştirici>: <değer>}, "tier": "light"|"heavy"}`
ya da katman yerine açık hedef: `{"model": "opus", "effort": "max"}`. Kurallar sırayla
denenir, ilk eşleşen kazanır. Yeni kural = yeni satır; yeni eşleştirme türü = yeni
`Matcher` sınıfı + `MATCHERS` kaydı.

Eşleştiriciler:
  * `id_prefix`  — kimliğin ilk segmenti listedekilerden biri (`STRUCT-…`, `TEST-…`),
  * `text_any`   — madde metni düzenli ifadelerden en az birine uyar (büyük/küçük harf duyarsız),
  * `text_all`   — madde metni düzenli ifadelerin hepsine uyar.

Proje geçersiz kılması: proje kökünde isteğe bağlı `.backlog-model-rules.json`:

    {"mode": "extend", "rules": [ {"name": "db", "when": {"text_any": ["\\\\bprisma\\\\b"]}, "tier": "heavy"} ]}

`mode: "extend"` (varsayılan) proje kurallarını varsayılanların ÖNÜNE koyar; `"replace"`
yalnız proje kurallarını kullanır (boş liste → kural yok). Dosya bozuksa uyarı + varsayılan
tablo; bozuk satır (bilinmeyen eşleştirici, geçersiz düzenli ifade, hedefsiz) atlanır.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from .._formats import BacklogItem

logger = logging.getLogger(__name__)

#: Proje kökündeki isteğe bağlı kural dosyası.
PROJECT_RULES_FILE = ".backlog-model-rules.json"

# "hem API hem mobil" işaretleri — ikisi birden geçen madde iki katmana dokunur.
_API_SIGNAL = r"\bapi\b|\bbackend\b|\bendpoint\w*|\bu[çc]\s?noktas\w*|\bcontroller\w*|apps/api\b"
_MOBILE_SIGNAL = r"\bmobil\w*|\bmobile\b|\bios\b|\bandroid\b|\breact[ -]native\b|apps/mobile\b"

#: Varsayılan genel tablo — proje adı içermez. Ağır kurallar önce: hem mekanik önekli hem
#: göç içeren bir madde ağır katmanla koşar (yanlış yönde hata ucuz kalır).
DEFAULT_RULE_ROWS: tuple[dict, ...] = (
    {"name": "stitch-design", "when": {"text_any": [r"\bstitch\b"]}, "tier": "heavy"},
    {
        "name": "schema-migration",
        "when": {"text_any": [r"\bmigration\w*", r"\bmigrate\b", r"\bgö[çc]\w*", r"\bschema\b", r"\bşema\w*"]},
        "tier": "heavy",
    },
    {"name": "api-and-mobile", "when": {"text_all": [_API_SIGNAL, _MOBILE_SIGNAL]}, "tier": "heavy"},
    {
        "name": "acceptance-line",
        "when": {"text_any": [r"\*\*[^*\n]*\bkabul[üu]?\s*:\s*\*\*", r"\bacceptance\b"]},
        "tier": "heavy",
    },
    {
        "name": "mechanical-prefix",
        "when": {"id_prefix": [
            "STRUCT", "TEST", "ARCH", "LINT", "DOC", "DOCS", "CHORE", "REFACTOR", "I18N", "TS",
        ]},
        "tier": "light",
    },
)


class Matcher(Protocol):
    def matches(self, item: BacklogItem) -> bool: ...


@dataclass(frozen=True)
class IdPrefixMatcher:
    prefixes: frozenset[str]

    @classmethod
    def build(cls, value: object) -> "IdPrefixMatcher":
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise ValueError("id_prefix bir metin listesi olmalı")
        return cls(frozenset(v.strip().upper() for v in value))

    def matches(self, item: BacklogItem) -> bool:
        return item["item_id"].split("-")[0] in self.prefixes


@dataclass(frozen=True)
class TextMatcher:
    patterns: tuple[re.Pattern[str], ...]
    require_all: bool

    @classmethod
    def builder(cls, require_all: bool) -> Callable[[object], "TextMatcher"]:
        def build(value: object) -> "TextMatcher":
            if not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value):
                raise ValueError("text_any / text_all boş olmayan bir metin listesi olmalı")
            return cls(tuple(re.compile(v, re.IGNORECASE) for v in value), require_all)
        return build

    def matches(self, item: BacklogItem) -> bool:
        hits = (bool(p.search(item["text"])) for p in self.patterns)
        return all(hits) if self.require_all else any(hits)


#: Eşleştirici türleri (OCP): ad → kurucu. Kurucu bozuk değerde ValueError / re.error fırlatır.
MATCHERS: dict[str, Callable[[object], Matcher]] = {
    "id_prefix": IdPrefixMatcher.build,
    "text_any": TextMatcher.builder(require_all=False),
    "text_all": TextMatcher.builder(require_all=True),
}


@dataclass(frozen=True)
class RuleTarget:
    """Kuralın hedefi: katman adı ya da açık model/effort (en az biri dolu)."""

    tier: str = ""
    model: str = ""
    effort: str = ""


@dataclass(frozen=True)
class ModelRule:
    name: str
    matchers: tuple[Matcher, ...]
    target: RuleTarget

    def matches(self, item: BacklogItem) -> bool:
        return all(m.matches(item) for m in self.matchers)


def build_rule(row: object, index: int) -> ModelRule:
    """Tek satırı kurala çevir; bozuksa ValueError."""
    if not isinstance(row, dict):
        raise ValueError("kural bir nesne olmalı")
    when = row.get("when")
    if not isinstance(when, dict) or not when:
        raise ValueError("'when' boş olmayan bir nesne olmalı")
    matchers: list[Matcher] = []
    for kind, value in when.items():
        build = MATCHERS.get(kind)
        if build is None:
            raise ValueError(f"bilinmeyen eşleştirici: {kind!r} (geçerli: {', '.join(MATCHERS)})")
        try:
            matchers.append(build(value))
        except re.error as exc:
            raise ValueError(f"geçersiz düzenli ifade: {exc}") from exc

    def text(key: str) -> str:
        value = row.get(key)
        return value.strip() if isinstance(value, str) else ""

    target = RuleTarget(tier=text("tier"), model=text("model"), effort=text("effort"))
    if not (target.tier or target.model or target.effort):
        raise ValueError("kuralın hedefi yok ('tier' ya da 'model'/'effort')")
    return ModelRule(text("name") or f"rule-{index + 1}", tuple(matchers), target)


def build_rules(rows: list | tuple, source: str) -> list[ModelRule]:
    """Satırları kurala çevir; bozuk satır uyarıyla atlanır."""
    rules: list[ModelRule] = []
    for index, row in enumerate(rows):
        try:
            rules.append(build_rule(row, index))
        except ValueError as exc:
            logger.warning("Backlog model kuralı atlandı (%s, satır %d): %s", source, index + 1, exc)
    return rules


class ModelRuleTable:
    """Sıralı kural listesi — ilk eşleşen kazanır."""

    def __init__(self, rules: list[ModelRule]) -> None:
        self._rules = tuple(rules)

    @property
    def rules(self) -> tuple[ModelRule, ...]:
        return self._rules

    def match(self, item: BacklogItem) -> ModelRule | None:
        return next((rule for rule in self._rules if rule.matches(item)), None)

    @classmethod
    def default(cls) -> "ModelRuleTable":
        return cls(build_rules(DEFAULT_RULE_ROWS, "varsayılan"))

    @classmethod
    def for_project(cls, project_root: str | Path) -> "ModelRuleTable":
        """Varsayılan tablo + (varsa) projenin `.backlog-model-rules.json` geçersiz kılması."""
        path = Path(project_root) / PROJECT_RULES_FILE
        if not path.is_file():
            return cls.default()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("rules", []), list):
                raise ValueError("beklenen biçim: {\"mode\": …, \"rules\": [ … ]}")
            mode = data.get("mode", "extend")
            if mode not in ("extend", "replace"):
                raise ValueError(f"mode 'extend' ya da 'replace' olmalı: {mode!r}")
        except (OSError, ValueError) as exc:
            logger.warning("%s okunamadı, varsayılan model kuralları kullanılıyor: %s", path, exc)
            return cls.default()
        project_rules = build_rules(data.get("rules", []), str(path))
        if mode == "replace":
            return cls(project_rules)
        return cls(project_rules + list(cls.default().rules))
