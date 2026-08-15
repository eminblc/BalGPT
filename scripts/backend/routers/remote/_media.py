"""`GET /remote/api/media/{token}` — bot→web medya indirme (RWEB-MEDIA-1).
`POST /remote/api/upload` — web→bot medya yükleme (RWEB-MEDIA-3).

Bot→web: `WebMessenger._deliver_media()` tarafından `WebMediaStore.register()`
ile üretilen token'ı gerçek dosya yoluna çevirip `FileResponse` döner. Ham
dosya yolu hiçbir zaman istemciye çıkmaz — yalnızca bu endpoint token'ı
çözer; token geçersiz/süresi geçmiş veya dosya artık yoksa jenerik 404 döner
(var/yok bilgisi sızdırılmaz).

Web→bot (RWEB-MEDIA-3): Yüklenen dosya `data/media/web_uploads/` altına
kaydedilir, mime→msg_type (image/audio/video/document) ile sınıflandırılır ve
Telegram medyasıyla **simetrik** şekilde `_dispatcher.handle_common_message`'a
`raw_payload={"web_local_path": ..., "web_filename": ...}` ile dispatch edilir
(`_dispatcher._handle_media`'daki `tg_file_id` dalının yanına eklenen
yerel-yol dalı — indirme adımı atlanır). Bu tek kapı sayesinde `/upload-file`
hedef-dizin akışı ve Bridge'e giden genel medya iletimi web'de de çalışır.
"""
from __future__ import annotations

import logging
import mimetypes
import uuid
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from ...adapters.messenger.web_media_store import get_web_media_store
from ...app_types import InboundMessage
from ...config import settings
from ...guards import (
    blacklist_mgr, capability_guard, dedup, get_session_mgr, perm_mgr, rate_limiter,
    unauthorized_notify_limiter,
)
from ...guards.guard_chain import GuardChain, GuardContext as _GuardContext
from ...guards.message_guards import (
    BlacklistMessageGuard, DedupMessageGuard, OwnerPermissionGuard, RateLimitMessageGuard,
)
from ...guards.runtime_state import web_channel_context
from ...adapters.messenger.messenger_factory import get_messenger
from ...features.file_upload import save_uploaded_file
from .. import _dispatcher
from ._chat import _WEB_SESSION_ID_RE
from ._shared import _API_GUARDS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/remote")

_WEB_UPLOAD_DIR = Path(__file__).resolve().parents[4] / "data" / "media" / "web_uploads"

# OCP-1: WhatsApp/Telegram/`_chat` ile simetrik guard zinciri (bkz. o dosyalardaki aynı isimli not).
_guard_chain = GuardChain([
    DedupMessageGuard(dedup),
    BlacklistMessageGuard(blacklist_mgr),
    # SEC-AUTH-1: yetkisiz gönderen RateLimitMessageGuard'a ulaşmadan zincir kesilir.
    OwnerPermissionGuard(perm_mgr, settings, get_messenger,
                         notify_limiter=unauthorized_notify_limiter),
    RateLimitMessageGuard(rate_limiter, get_messenger),
    capability_guard,   # FEAT-3: yetenek kısıtlamaları (ör. RESTRICT_MEDIA) owner doğrulandıktan sonra
])


@router.get("/api/media/{token}", dependencies=_API_GUARDS)
async def get_media(token: str) -> FileResponse:
    entry = get_web_media_store().resolve(token)
    if entry is None:
        raise HTTPException(status_code=404, detail="Not found")

    path, filename = entry
    p = Path(path)
    if not p.is_file():
        raise HTTPException(status_code=404, detail="Not found")

    media_type, _ = mimetypes.guess_type(filename)
    return FileResponse(p, media_type=media_type or "application/octet-stream", filename=filename)


def _mime_to_msg_type(mime: str) -> str:
    """WhatsApp/Telegram ile simetrik kaba mime→msg_type sınıflandırması."""
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("video/"):
        return "video"
    return "document"


@router.post("/api/upload", dependencies=_API_GUARDS)
async def upload_media(
    file: UploadFile = File(...),
    session_id: str = Form(...),
    caption: str = Form(""),
) -> JSONResponse:
    """Web chat'ten dosya yükler; Telegram medyasıyla simetrik şekilde Bridge'e iletir (RWEB-MEDIA-3)."""
    if not _WEB_SESSION_ID_RE.match(session_id):
        raise HTTPException(status_code=400, detail="Invalid session_id")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")

    max_bytes = settings.remote_upload_max_mb * 1024 * 1024
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=413, detail=f"File too large (max {settings.remote_upload_max_mb} MB)"
        )

    mime = file.content_type or mimetypes.guess_type(file.filename or "")[0] or "application/octet-stream"
    msg_type = _mime_to_msg_type(mime)
    filename = Path(file.filename or "").name or f"upload{mimetypes.guess_extension(mime) or '.bin'}"

    _WEB_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    unique_name = f"{uuid.uuid4().hex[:10]}_{filename}"
    dest = save_uploaded_file(str(_WEB_UPLOAD_DIR), unique_name, content)

    await _dispatch_web_media(
        msg_type=msg_type,
        local_path=dest,
        filename=filename,
        caption=caption.strip(),
        session_id=session_id,
    )

    return JSONResponse({"ok": True, "filename": filename, "msg_type": msg_type})


_MEDIA_LABELS: dict[str, str] = {
    "image": "görsel",
    "audio": "ses mesajı",
    "video": "video",
    "document": "dosya",
}


async def _dispatch_web_media(
    *, msg_type: str, local_path: Path, filename: str, caption: str, session_id: str,
) -> None:
    """Yüklenen dosyayı WhatsApp/Telegram ile simetrik şekilde GuardChain + dispatcher'a verir.

    `web_channel_context(session_id)`: `_chat._process_remote_message` ile aynı desen —
    yanıt bu web sohbetine gider, Bridge session_id'si bu sohbete sabitlenir.
    """
    label = _MEDIA_LABELS.get(msg_type, "dosya")
    extra_desc = f"[Kullanıcı {label} gönderdi{': ' + caption if caption else ''}]"
    raw_payload = {"web_local_path": str(local_path), "web_filename": filename}

    sender = settings.owner_id
    msg_id = f"remote_{uuid.uuid4().hex}"

    with web_channel_context(session_id):
        s_mgr = get_session_mgr()
        session = s_mgr.get(sender)
        lang = session.get("lang", "tr") if session else "tr"

        ctx = _GuardContext(
            sender=sender, msg_id=msg_id, msg_type=msg_type,
            msg={"text": {"body": ""}},
            lang=lang,
        )
        if not (await _guard_chain.check(ctx)).passed:
            logger.info("upload_media: guard reddetti sender=%s msg_type=%s", sender, msg_type)
            return

        await _dispatcher.handle_common_message(
            sender, msg_id, msg_type, session,
            InboundMessage(text="", reply_id="", extra_desc=extra_desc, raw_payload=raw_payload),
        )
