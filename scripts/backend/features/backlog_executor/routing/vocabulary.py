"""EXEC-ITEM-MODEL-1 — madde başı model / effort isteğinin motor kataloğuna göre doğrulanması.

Geçerli takma adların ve effort'ların TEK kaynağı motor tanımıdır (`engines/catalog.py`):

  * aile adı (`opus`, `sonnet`, …) → ailenin güncel sürümü (`EngineDescriptor.family_aliases()`;
    Claude Code'da `model_catalog.FAMILY_CURRENT_ALIASES`) — önerilen yazım,
  * bilinen sabit sürüm (`opus55`) → kendisi (bilinçli sabitleme),
  * katalogdaki tam model kimliği (`claude-sonnet-4-6`) → kendisi — Telegram sihirbazının
    "hepsini zorla" seçimi, aile adıyla aynı yazılan eski takma adları (`sonnet` = Sonnet 4.6)
    yanlış aileye kaymasın diye kimliği gönderir,
  * biçimi geçerli ama katalogda olmayan sabit sürüm (`opus56`) → uyarı + aynı ailenin
    güncel sürümü (madde atlanmaz),
  * başka her şey (büyük harf, bilinmeyen ad) → geçersiz: uyarı, çağıran bir sonraki
    kaynağa (kural / koşu) düşer.

Saf modül — I/O yok.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..engines.catalog import EngineDescriptor

_MODEL_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._\-]{0,63}")
_PINNED_RE = re.compile(r"^([a-z]+)\d+$")


@dataclass(frozen=True)
class ResolvedModel:
    """Doğrulanmış model isteği: istenen ad, çözülen takma ad, aile, (varsa) uyarı."""

    requested: str
    alias: str
    family: str
    warning: str = ""


class ModelVocabulary:
    """Bir motorun madde etiketinde kabul ettiği model ve effort sözlüğü."""

    def __init__(self, descriptor: EngineDescriptor) -> None:
        self._descriptor = descriptor
        self._families = descriptor.family_aliases()
        self._known = descriptor.known_model_aliases()
        self._known_ids = descriptor.known_model_ids()

    @property
    def descriptor(self) -> EngineDescriptor:
        return self._descriptor

    def family_alias(self, family: str) -> str:
        """Ailenin güncel sürüm takma adı ("" → motor bu aileyi tanımıyor)."""
        return self._families.get(family, "")

    def resolve(self, requested: str | None) -> ResolvedModel | None:
        """Model isteğini çöz; geçersizse None (çağıran uyarır ve sonraki kaynağa düşer)."""
        value = (requested or "").strip()
        if not value or not _MODEL_TOKEN_RE.fullmatch(value):
            return None
        if value in self._families:
            return ResolvedModel(value, self._families[value], value)
        if value in self._known or value in self._known_ids:
            return ResolvedModel(value, value, self._descriptor.family_of(value))
        pinned = _PINNED_RE.match(value)
        if pinned and pinned.group(1) in self._families:
            family = pinned.group(1)
            current = self._families[family]
            return ResolvedModel(
                value, current, family,
                warning=f"{value} katalogda yok — {family} ailesinin güncel sürümü {current} kullanılıyor",
            )
        return None

    def effort(self, requested: str | None) -> str | None:
        """Effort isteği motorun kabul ettiği bir seviyeyse kendisi, değilse None."""
        value = (requested or "").strip()
        return value if value and value in self._descriptor.effort_levels else None


def normalize_force_model(value: str | None) -> str | None:
    """Uç doğrulayıcıları için `force_model`: boş → None, biçimi bozuk → ValueError, aksi küçük harf.

    Motorda tanınıp tanınmadığı koşu başında denetlenir (`ItemModelRouter`); burada yalnız biçim.
    """
    if value is None or not str(value).strip():
        return None
    model = str(value).strip().lower()
    if not _MODEL_TOKEN_RE.fullmatch(model):
        raise ValueError(f"Geçersiz force_model: {value!r} (ör. 'opus', 'sonnet', 'opus55')")
    return model
