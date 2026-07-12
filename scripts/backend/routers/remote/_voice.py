"""`GET /remote/api/voice/tts/{token}` — Piper TTS ses teslimi (RVOICE-2).

`features/voice/tts_service.py` içindeki `TTSService.synthesize_sentences()`
her cümle için kısa ömürlü (`VOICE_TTS_TOKEN_TTL_S`) bir teslim token'ı
üretir; bu endpoint token'ı gerçek wav byte'larına çevirip döner. Ham ses
hiçbir zaman diskteki bir dosya yolu olarak açığa çıkmaz — token geçersiz/
süresi geçmişse jenerik 404 döner (var/yok bilgisi sızdırılmaz), `_media.py`
ile simetrik.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from ...features.voice.tts_service import get_tts_service
from ._shared import _API_GUARDS

router = APIRouter(prefix="/remote")


@router.get("/api/voice/tts/{token}", dependencies=_API_GUARDS)
async def get_tts_audio(token: str) -> Response:
    audio_bytes = get_tts_service().resolve_token(token)
    if audio_bytes is None:
        raise HTTPException(status_code=404, detail="Not found")

    return Response(content=audio_bytes, media_type="audio/wav")
