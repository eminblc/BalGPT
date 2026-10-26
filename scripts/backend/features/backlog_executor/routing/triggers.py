"""EXEC-ITEM-MODEL-1 — madde metninde ön koşul / tetikleyici izi (ucuz ön süzgeç).

Madde seçilmeden önce metinde açık bir tetikleyici kalıbı (`**Tetikleyici:**`, "bekliyor",
"blocked by", "waiting for") aranır. Eşleşme maddeyi ATLATMAZ — kalıp yanlış pozitif
verebilir ("kullanıcı onayı bekliyor" bir durum açıklaması olabilir) ve iş kaçırmak, bir
ajan çağrısını boşa harcamaktan pahalıdır. Bunun yerine:

  * uyarı loglanır ve ilerleme dosyasına (`trigger_hints`) yazılır,
  * maddenin istemine "önce koşulu doğrula; sağlanmıyorsa `STATUS: blocked — <neden>`"
    satırı eklenir — karar, koşulu gerçekten görebilen ajanındır; "engelli" sonucu
    başarısızlık sayılmaz (`_blocked.py`).
"""
from __future__ import annotations

import re

_TRIGGER_RE = re.compile(
    r"\*\*\s*(?:Tetikleyici|Trigger)\s*:?\s*\*\*\s*:?"
    r"|\b(?:Tetikleyici|Trigger)\s*:"
    r"|\bbekliyor\b"
    r"|\bblocked by\b"
    r"|\bwaiting (?:for|on)\b",
    re.IGNORECASE,
)


def trigger_hint(text: str) -> str:
    """Metindeki ilk tetikleyici kalıbı (yoksa "")."""
    match = _TRIGGER_RE.search(text or "")
    return match.group(0).strip() if match else ""
