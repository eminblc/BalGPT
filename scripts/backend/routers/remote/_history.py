"""`/remote/api/history` — konuşma geçmişi REST API (RWEB-PAGE-4).

İnce REST katmanı; iş mantığı `features/history.py` üzerinden yeniden
kullanılır (bkz. `guards/commands/history_cmd.py` — aynı feature fonksiyonlarını
WhatsApp `/history` komutu altında sunan kardeş tüketici). Yeni SQL/iş mantığı
eklenmedi.

Tek kullanıcılı sistem olduğundan `sender` her zaman `settings.owner_id`'dir.
Telefon numarası, `store/message_logger.py::_mask_phone` ile aynı algoritmayla
yanıtta maskelenir — ham `sender`/`raw_json` alanları hiç JSON'a taşınmaz.
"""
from __future__ import annotations

from fastapi.responses import JSONResponse
from fastapi import APIRouter

from ...config import settings
from ._shared import _API_GUARDS

router = APIRouter(prefix="/remote")


def _mask_phone(phone: str) -> str:
    """`message_logger._mask_phone` ile birebir aynı maskeleme (ortası gizli)."""
    s = str(phone)
    if len(s) > 8:
        return s[:4] + "****" + s[-4:]
    return "***"


@router.get("/api/history", dependencies=_API_GUARDS)
async def get_history(limit: int = 20) -> JSONResponse:
    """Son mesajları (maskeli) + session özetlerini döndür."""
    from ...features.history import get_recent_messages, get_session_summaries

    limit = max(1, min(limit, 200))
    sender = settings.owner_id
    masked = _mask_phone(sender)

    messages = await get_recent_messages(sender, limit=limit)
    summaries = await get_session_summaries(sender, limit=10)

    messages_out = [
        {
            "id": m["id"],
            "direction": m["direction"],
            "msg_type": m["msg_type"],
            "content": m.get("content", ""),
            "has_media": bool(m.get("media_id")),
            "context_id": m.get("context_id", "main"),
            "ts": m["ts"],
            "sender_masked": masked,
        }
        for m in messages
    ]
    summaries_out = [
        {
            "id": s["id"],
            "context_id": s["context_id"],
            "started_at": s["started_at"],
            "ended_at": s["ended_at"],
            "msg_count": s["msg_count"],
            "summary": s.get("summary", ""),
        }
        for s in summaries
    ]
    return JSONResponse({"messages": messages_out, "summaries": summaries_out})
