"""EXEC-ITEM-DEPS-1 — madde satırındaki bağımlılık etiketi `[after:<ID>,<ID>]` (yalnız sözdizimi).

Etiket, model etiketiyle aynı yere yazılır — kimliğin (ve varsa model etiketinin) HEMEN ardına:

    - [ ] [A-002] [@opus/high] [after:A-001,B-003] **Başlık** — …
    - [ ] A-002 [after:A-001] …
    | A-002 | [after:A-001] Başlık | … |          (tablo: kimlik hücresinden sonraki hücrenin başı)

Bu modül yalnız etiketi bulur ve metinden ayıklar; bağımlılığın ne anlama geldiğine
`_dependencies.py` karar verir. Yakalama kasten gevşektir: `[after:a-1]` de yakalanır ama
kimlik geçersiz sayılır (`AfterTag.invalid`) — yazım hatası metinde sessiz kalıp maddeyi
bağımlılığı yokmuş gibi koşturmasın. Metnin ortasındaki `[after:…]` etiket değildir: başka bir
maddeyi anlatan açıklama yanlışlıkla bağımlılık üretmesin. BACKLOG satırı hiç değiştirilmez.

`_formats.py` bu modülü kullanır; kimlik düzenli ifadesi bu yüzden burada yerel tutulur.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ._model_tag import _TAG_BODY_RE, _id_pattern

_AFTER_RE = re.compile(r"\[after:(?P<ids>[^\]]*)\]", re.IGNORECASE)
_VALID_ID_RE = re.compile(r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+")
_SEPARATOR_RE = re.compile(r"[,\s]+")


@dataclass(frozen=True)
class AfterTag:
    """Ayrıştırılmış etiket: geçerli kimlikler + biçimi tutmayan ham parçalar."""

    ids: tuple[str, ...] = ()
    invalid: tuple[str, ...] = ()


def _valid_id(token: str) -> bool:
    return bool(_VALID_ID_RE.fullmatch(token)) and any(c.isdigit() for c in token)


def _parse(body: str) -> AfterTag:
    tokens = [t for t in _SEPARATOR_RE.split(body.strip()) if t]
    unique = list(dict.fromkeys(tokens))
    return AfterTag(
        ids=tuple(t for t in unique if _valid_id(t)),
        invalid=tuple(t for t in unique if not _valid_id(t)),
    )


def _drop(text: str, start: int, end: int) -> str:
    tail = text[end:]
    if tail.startswith((" ", "\t")):
        tail = tail[1:]
    return text[:start] + tail


def split_after_tag(text: str, item_id: str) -> tuple[str, AfterTag | None]:
    """Metinden kimliğin (ve varsa model etiketinin) ardındaki etiketi ayıkla.

    Model etiketinin önünde ya da arkasında olabilir; birden çok etiket birleştirilir. Etiket
    yoksa metin olduğu gibi döner. Kimliğin ilk geçtiği yere bakılır (madde satırında kimlik
    her zaman ilk geçerli kimliktir).
    """
    head = _id_pattern(item_id).search(text)
    if head is None:
        return text, None
    pos = head.end()
    merged: AfterTag | None = None
    while True:
        model = _TAG_BODY_RE.match(text, pos)
        if model is not None:
            pos = model.end()
            while text[pos:pos + 1] in (" ", "\t") and pos < len(text):
                pos += 1
            continue
        match = _AFTER_RE.match(text, pos)
        if match is None:
            return text, merged
        tag = _parse(match.group("ids"))
        merged = AfterTag(
            ids=tuple(dict.fromkeys([*(merged.ids if merged else ()), *tag.ids])),
            invalid=tuple(dict.fromkeys([*(merged.invalid if merged else ()), *tag.invalid])),
        )
        text = _drop(text, match.start(), match.end())
