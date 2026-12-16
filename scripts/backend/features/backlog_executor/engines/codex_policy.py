"""Pure Codex worker policy used by the backlog executor."""
from __future__ import annotations

import re
import unicodedata


def classify_task(text: str) -> str:
    """Classify a short task title, never a full prompt with unrelated instructions."""
    title = "".join(c for c in unicodedata.normalize("NFKD", text.lower().replace("ı", "i"))
                    if not unicodedata.combining(c))
    if re.search(r"\b(?:imla|yazim hatasi|cevir|metni|etiketi|kelimesi|sozcugu|cumlesi)\w*", title):
        title = re.sub(r'“[^”]*”|"[^"]*"|‘[^’]*’|`[^`]*`', " ", title)
    title = re.sub(r"[^a-z0-9]+", " ", title).strip()
    # Financial actions take precedence over screen words. A title may be only
    # about copying an approved card, reading a screenshot or correcting text.
    sensitive = re.search(r"\b(?:yetki|izin siniri|guvenlik|odeme|iade|komisyon|para transfer|"
                          r"tahsilat|havale|kredi kart|refund|payment|payout|chargeback|"
                          r"money transfer|authorization|authentication|permission|security)\w*", title)
    operation = re.search(r"\b(?:api\b|endpoint|yetkilendirme|denetim|kontrol|guard|hesapla|dogrula|"
                          r"baslat|islemi|kural|webhook|sunucu|entegrasyon|tutar|akisi|mutabakat|"
                          r"authorize|calculate|process|validate)\w*", title)
    presentation = re.search(r"\b(?:imla|yazim hatasi|typo|etiketi|metni|cevirisi|basligi|"
                             r"ekran goruntu|gorselde|screenshot|kartini|onayli kare)\w*", title)
    if sensitive and (operation or not presentation):
        return "kritik"
    if re.search(r"\b(?:kisisel veri|imha|silme|migration|sema\b|semayi|semasi|veritabani goc|"
                 r"kripto|dagitik|mimari|yeni modul|kimlik dogrulama|sifre|sunucu|git gecmis|"
                 r"veri kaybi|schema|data loss)\w*", title):
        return "kritik"
    if re.search(r"\bapi\b", title) and re.search(r"\b(?:mobil|istemci|client)\w*", title):
        return "kritik"
    if "stitch" in title and not re.search(r"\b(?:onayli|port|approved)\w*", title):
        return "kritik"
    visual = re.search(r"\b(?:gorsel|ekran goruntu|ekran resmi|ekrani|ekranlar|resim|"
                       r"resmi (?=incele|yorumla|oku|karsilastir)|fotograf|screenshot|image)\w*", title)
    inspect = re.search(r"\b(?:incele|yorumla|oku|anla|karsilastir|cikar|analiz|tespit|betimle|"
                        r"inspect|compare|read|describe|extract|review)\w*", title)
    coding = re.search(r"\b(?:kodla|kodu|kodunu|uygula|port|gelistir|ekle|yaz\b|yazdir|olustur|duzelt|"
                       r"degistir|tasarla|yap|test|bilesen|implement|code|fix|build|create|add)\w*", title)
    return "gorsel" if visual and inspect and not coding else "standart"


def resolve_worker(family: str, effort: str, profile: str, policy: dict) -> tuple[str, str]:
    """Return the requested model ID and effort, without guessing account access."""
    models = policy["aile_modeli"]
    if profile == "kritik" and family != "fable":
        family = "opus"
    minimum = policy["asgari_effort"].get(family)
    model = models[family]
    if family == "sonnet":
        if profile == "gorsel":
            model, minimum = policy["gorsel_modeli"], "high"
        elif effort in policy["mekanik_effortlar"]:
            model = models["haiku"]
    levels = ("low", "medium", "high", "xhigh", "max")
    if minimum and levels.index(effort) < levels.index(minimum):
        effort = minimum
    return model, effort
