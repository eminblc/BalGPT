"""Owner'ın kalıcı dil tercihini oturum dışı bağlamlarda çözer (IMP-9).

Sorumluluk (SRP): Yalnızca "hangi dil?" sorusunu yanıtlar; metni çeviren
`i18n.t()`, mesajı gönderen ise messenger katmanıdır.

Neden gerekli: Zamanlayıcı gibi arka plan işlerinin bir `session` sözlüğü yoktur.
Bu yüzden `t()` çağrıları sabit `"tr"` ile yapılıyor ve `/lang en` ile seçilen
tercih bildirimlerde yok sayılıyordu. `/lang` seçimi hem session'a hem de
`user_settings` tablosuna yazıldığı için (bkz. `guards/commands/lang_cmd.py`)
kalıcı kayıt, session'daki değerle her zaman aynıdır ve oturum yokken de okunabilir.

Çözüm sırası:
    user_settings["lang"] → settings.default_language
"""
from __future__ import annotations

import logging

from ..config import get_settings
from ..i18n import supported_langs

logger = logging.getLogger(__name__)


def _validated(stored: str | None) -> str:
    """Kayıtlı değeri doğrular; desteklenmiyorsa varsayılan dile düşer."""
    if stored and stored in supported_langs():
        return stored
    return get_settings().default_language


async def owner_lang() -> str:
    """Owner'ın kayıtlı arayüz dilini döndürür. Asla exception fırlatmaz."""
    owner = get_settings().owner_id
    if not owner:
        return get_settings().default_language
    try:
        from ..store.repositories.settings_repo import user_setting_get
        return _validated(await user_setting_get(owner, "lang"))
    except Exception as exc:
        logger.warning("owner_lang: kayıtlı dil okunamadı: %s", exc)
        return get_settings().default_language


def owner_lang_sync() -> str:
    """`owner_lang()`'in senkron eşleniği — async olmayan çağrı yolları için.

    `guards/session.py::_apply_persisted_settings` ile aynı desen: tek satırlık
    bir SQLite okuması thread'e devredilmeden yapılır.
    """
    owner = get_settings().owner_id
    if not owner:
        return get_settings().default_language
    try:
        from ..store.repositories.settings_repo import _sync_user_setting_get
        return _validated(_sync_user_setting_get(owner, "lang"))
    except Exception as exc:
        logger.warning("owner_lang_sync: kayıtlı dil okunamadı: %s", exc)
        return get_settings().default_language
