"""`/remote/api/calendar` — takvim REST API (RWEB-PAGE-2).

İnce REST katmanı; iş mantığı `features/calendar.py` üzerinden yeniden
kullanılır (bkz. `routers/api/calendar_api.py` — aynı feature fonksiyonlarını
`/agent/calendar` altında sunan kardeş endpoint). Yeni SQL/iş mantığı
eklenmedi.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...config import settings
from ._shared import _API_GUARDS

router = APIRouter(prefix="/remote")

_CALENDAR_DISABLED = HTTPException(status_code=503, detail="Calendar devre dışı (RESTRICT_CALENDAR=true)")


class EventCreateRequest(BaseModel):
    title: str = Field(..., min_length=1)
    event_time: float
    description: str = ""
    remind_before_minutes: int = 30
    recurring: str | None = None


@router.get("/api/calendar", dependencies=_API_GUARDS)
async def list_events() -> JSONResponse:
    """Yaklaşan takvim etkinliklerini listele."""
    if settings.restrict_calendar:
        raise _CALENDAR_DISABLED
    from ...features.calendar import list_upcoming
    events = await list_upcoming()
    return JSONResponse({"events": events})


@router.post("/api/calendar", dependencies=_API_GUARDS)
async def create_event(body: EventCreateRequest) -> JSONResponse:
    """Yeni takvim etkinliği oluştur."""
    if settings.restrict_calendar:
        raise _CALENDAR_DISABLED
    from ...features.calendar import create_event as _create_event
    event = await _create_event(body.title, body.event_time, body.description,
                                 body.remind_before_minutes, body.recurring)
    return JSONResponse(event)


@router.delete("/api/calendar/{event_id}", dependencies=_API_GUARDS)
async def delete_event(event_id: str) -> JSONResponse:
    """Etkinliği sil."""
    if settings.restrict_calendar:
        raise _CALENDAR_DISABLED
    from ...features.calendar import delete_event as _delete_event
    await _delete_event(event_id)
    return JSONResponse({"status": "deleted", "event_id": event_id})
