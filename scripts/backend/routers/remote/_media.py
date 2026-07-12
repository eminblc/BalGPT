"""`GET /remote/api/media/{token}` — bot→web medya indirme (RWEB-MEDIA-1).

`WebMessenger._deliver_media()` tarafından `WebMediaStore.register()` ile
üretilen token'ı gerçek dosya yoluna çevirip `FileResponse` döner. Ham dosya
yolu hiçbir zaman istemciye çıkmaz — yalnızca bu endpoint token'ı çözer;
token geçersiz/süresi geçmiş veya dosya artık yoksa jenerik 404 döner (var/yok
bilgisi sızdırılmaz).
"""
from __future__ import annotations

import mimetypes
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from ...adapters.messenger.web_media_store import get_web_media_store
from ._shared import _API_GUARDS

router = APIRouter(prefix="/remote")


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
