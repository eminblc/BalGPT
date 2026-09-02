"""i18n — Türkçe / İngilizce lokalizasyon yardımcısı.

Kullanım:
    from backend.i18n import t

    msg = t("totp.invalid", lang, tries=2)
    # tr → "❌ Geçersiz TOTP kodu. (2 hak kaldı)"
    # en → "❌ Invalid TOTP code. (2 attempts left)"

Dil belirleme:
    lang = session.get("lang") or settings.default_language

Fallback zinciri:
    istenen dil → "tr" → key'in kendisi (asla crash etmez)
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_LOCALE_DIR = Path(__file__).parent / "locales"
_SUPPORTED   = frozenset({"tr", "en"})
_FALLBACK    = "tr"

# Locale verileri modül yüklendiğinde (import time) belleğe alınır.
# lru_cache kullanılmıyor: servis ayaktayken locale dosyası değiştirildiğinde
# cache eski veriyi tutardı; restart sonrası her zaman güncel dosya okunur.
_LOCALES: dict[str, dict] = {}
for _lang in _SUPPORTED:
    _path = _LOCALE_DIR / f"{_lang}.json"
    try:
        _LOCALES[_lang] = json.loads(_path.read_text(encoding="utf-8"))
    except Exception as _exc:  # pragma: no cover
        logger.error("i18n: locale yüklenemedi lang=%s exc=%s", _lang, _exc)
        _LOCALES[_lang] = {}


def _load(lang: str) -> dict:
    """Belleğe alınmış locale verisini döndürür."""
    return _LOCALES.get(lang, {})


def _lookup(key: str, lang: str) -> str | None:
    """Nokta-notasyonlu key'i locale dict'ten arar. Bulamazsa None döner."""
    node: object = _load(lang)
    for part in key.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node if isinstance(node, str) else None


def t(key: str, lang: str = _FALLBACK, **kwargs: object) -> str:
    """Lokalize string döndürür; bulamazsa tr fallback, sonra key'in kendisi.

    Args:
        key:    "totp.invalid" gibi nokta-notasyonlu key
        lang:   "tr" veya "en" (bilinmeyenler fallback'e düşer)
        kwargs: f-string şablonu parametreleri, örn. tries=2

    Returns:
        Lokalize ve interpolasyon uygulanmış string.
        Hiçbir durumda exception fırlatmaz.
    """
    if lang not in _SUPPORTED:
        lang = _FALLBACK

    val = _lookup(key, lang)

    # Bulunamadıysa tr fallback dene
    if val is None and lang != _FALLBACK:
        val = _lookup(key, _FALLBACK)

    # Hâlâ bulunamadıysa key'i döndür (sessiz — prod'da loglanır)
    if val is None:
        logger.warning("i18n: eksik key=%r lang=%s", key, lang)
        return key

    if not kwargs:
        return val

    try:
        return val.format_map(kwargs)
    except (KeyError, ValueError) as exc:
        logger.warning("i18n: interpolasyon hatası key=%r kwargs=%s exc=%s", key, kwargs, exc)
        return val


def t_or(key: str, default: str, lang: str = _FALLBACK) -> str:
    """Çevirisi varsa onu, yoksa `default`'u döndürür — eksik key UYARISI LOGLAMAZ.

    `t()` bulunamayan key'de key'in kendisini döndürür ve WARNING üretir; bu,
    her öğe için elle locale key'i tanımlanmayan DİNAMİK listelerde (katalogdan
    gelen model seçicisi gibi) her render'da log kirliliği yaratıyordu.
    Böyle yerlerde bu yardımcı kullanılır — eksik çeviri beklenen durumdur,
    hata değil.
    """
    if lang not in _SUPPORTED:
        lang = _FALLBACK
    val = _lookup(key, lang)
    if val is None and lang != _FALLBACK:
        val = _lookup(key, _FALLBACK)
    return default if val is None else val


def supported_langs() -> list[str]:
    """Desteklenen dil kodlarını döndürür."""
    return sorted(_SUPPORTED)


def get_namespace(namespace: str, lang: str = _FALLBACK) -> dict:
    """`namespace` altındaki tüm key'leri (iç içe dict olarak) `lang` için döndürür.

    Frontend'e tek seferde bir "bundle" göndermek için kullanılır (RWEB-I18N-1 —
    `/remote/api/i18n`). `t()` ile aynı fallback zincirini izler: `lang`'ta eksik
    olan alt-key'ler `tr` fallback'inden tamamlanır; hiçbir durumda exception
    fırlatmaz.
    """
    if lang not in _SUPPORTED:
        lang = _FALLBACK

    node = _load(lang).get(namespace)
    fallback_node = _load(_FALLBACK).get(namespace) if lang != _FALLBACK else None

    if not isinstance(fallback_node, dict):
        return node if isinstance(node, dict) else {}
    if not isinstance(node, dict):
        return fallback_node

    merged = dict(fallback_node)
    merged.update(node)
    return merged
