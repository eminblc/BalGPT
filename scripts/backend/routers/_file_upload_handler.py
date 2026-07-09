"""Telegram dosya yükleme akışı — pending state kontrolü + medya yakalama (UPLOAD-1).

Sorumluluk (SRP): /upload-file akışı sırasında gelen belge/foto/video/ses
mesajlarını yakalayıp features/file_upload.py aracılığıyla hedef dizine
kaydetmek. _backup_import_handler.py ile aynı desen (is_X_pending + handle_X_bytes),
_dispatcher._handle_media tarafından çağrılır.
"""
from __future__ import annotations

import logging

from ..constants import TG_MAX_UPLOAD_BYTES
from ..features.file_upload import save_uploaded_file
from ..i18n import t

logger = logging.getLogger(__name__)


def is_upload_pending(session: dict) -> bool:
    """Upload akışı aktif mi — bir hedef dizin seçilmiş ve dosya bekleniyor mu?"""
    return bool(session.get("pending_upload_dir"))


async def handle_upload_bytes(sender: str, filename: str, raw_bytes: bytes, session: dict) -> bool:
    """Yüklenen dosyayı pending_upload_dir'e kaydeder.

    Returns:
        True  — mesaj bu handler tarafından tüketildi (çağıran başka işlem yapmamalı).
        False — upload akışı aktif değil, çağıran normal akışa devam etmeli.
    """
    from ..adapters.messenger import get_messenger

    if not is_upload_pending(session):
        return False

    lang = session.get("lang", "tr")
    messenger = get_messenger()
    target_dir = session.get("pending_upload_dir", "")

    if len(raw_bytes) > TG_MAX_UPLOAD_BYTES:
        await messenger.send_text(sender, t("upload.file_too_large", lang))
        return True

    try:
        dest = save_uploaded_file(target_dir, filename, raw_bytes)
    except Exception as exc:
        logger.exception("Upload kaydetme hatası: sender=%s hata=%s", sender, exc)
        await messenger.send_text(sender, t("upload.save_error", lang))
        return True

    await messenger.send_buttons(
        sender,
        t("upload.saved", lang, path=str(dest)),
        [{"id": "upload_done", "title": t("upload.btn_done", lang)}],
    )
    return True
