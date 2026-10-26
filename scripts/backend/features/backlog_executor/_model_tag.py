"""EXEC-ITEM-MODEL-1 — madde satırındaki model etiketi `[@<model>/<effort>]` (yalnız sözdizimi).

Etiket, madde kimliğinin HEMEN ardından yazılır:

    - [ ] [ITEM-001] [@opus/high] **Başlık** — …
    - [ ] ITEM-001 [@sonnet55/medium] …
    | ITEM-001 | [@opus/max] Başlık | … |          (tablo: kimlik hücresinden sonraki hücrenin başı)

Effort isteğe bağlıdır (`[@opus]`). Bu modül yalnız etiketi bulur ve metinden ayıklar;
etiketin geçerli olup olmadığına (bilinen model / effort mu) motor kataloğu karar verir
(`routing/vocabulary.py`). Yakalama kasten gevşektir (`[@Opus/High]` de yakalanır) ki
hatalı yazım sessizce metinde kalmasın, doğrulamada uyarı versin.

Kimlik düzenli ifadesi değişmez: etiket küçük harfli olduğundan `_ITEM_ID_RE` onu kimlik
sanmaz; BACKLOG satırı da hiç değiştirilmez (yalnız ayrıştırılan maddenin metni temizlenir).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Kimlik → (isteğe bağlı `]`) → (tabloda isteğe bağlı `|`) → etiket.
_TAG_BODY_RE = re.compile(r"\[@(?P<model>[^\]\s/]*)(?:/(?P<effort>[^\]\s]*))?\]")


@dataclass(frozen=True)
class ModelTag:
    """Ayrıştırılmış ham etiket (doğrulanmamış)."""

    model: str
    effort: str
    raw: str


def _id_pattern(item_id: str) -> re.Pattern[str]:
    return re.compile(
        r"(?<![A-Z0-9\-])" + re.escape(item_id) + r"(?![A-Z0-9\-])\]?(?:\s*\|)?[ \t]*"
    )


def split_model_tag(text: str, item_id: str) -> tuple[str, ModelTag | None]:
    """Metinden kimliğin ardındaki etiketi ayıkla → (temiz metin, etiket | None).

    Etiket yoksa metin olduğu gibi döner. Kimliğin ilk geçtiği yere bakılır (madde
    satırında kimlik her zaman ilk geçerli kimliktir).
    """
    head = _id_pattern(item_id).search(text)
    if head is None:
        return text, None
    match = _TAG_BODY_RE.match(text, head.end())
    if match is None:
        return text, None
    tag = ModelTag(
        model=match.group("model") or "",
        effort=match.group("effort") or "",
        raw=match.group(0),
    )
    tail = text[match.end():]
    if tail.startswith((" ", "\t")):
        tail = tail[1:]
    return text[: match.start()] + tail, tag
