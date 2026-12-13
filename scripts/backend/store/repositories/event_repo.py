"""Calendar Events repository — calendar_events tablosu için veri erişimi (SRP)."""
from __future__ import annotations

import time

from ._thread_runner import run_in_thread
import uuid

from .._connection import _conn


def _sync_event_create(title: str, event_time: float, description: str = "",
                       remind_before_minutes: int = 30, recurring: str | None = None,
                       anchor_day: int | None = None) -> dict:
    event_id = str(uuid.uuid4())
    now = time.time()
    with _conn() as con:
        con.execute(
            "INSERT INTO calendar_events "
            "(id,title,description,event_time,remind_before_minutes,recurring,created_at,anchor_day) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (event_id, title, description, event_time, remind_before_minutes, recurring, now,
             anchor_day),
        )
    return _sync_event_get(event_id)


def _sync_event_get(event_id: str) -> dict | None:
    # Expected keys: id, title, description, event_time, remind_before_minutes, recurring,
    #                notified, created_at, anchor_day
    with _conn() as con:
        row = con.execute("SELECT * FROM calendar_events WHERE id=?", (event_id,)).fetchone()
        return dict(row) if row else None


def _sync_event_list_upcoming(limit: int = 10) -> list[dict]:
    # Expected keys per row: id, title, description, event_time, remind_before_minutes,
    #                        recurring, notified, created_at, anchor_day
    now = time.time()
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM calendar_events WHERE event_time > ? ORDER BY event_time LIMIT ?",
            (now, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def _sync_event_mark_notified(event_id: str) -> None:
    with _conn() as con:
        con.execute("UPDATE calendar_events SET notified=1 WHERE id=?", (event_id,))


def _sync_event_reschedule(event_id: str, next_time: float) -> None:
    """Etkinliği bir sonraki tekrara taşı ve hatırlatma bayrağını sıfırla (BUG-DATA-2).

    `next_time` hesabı feature katmanının işi (features/calendar_recurrence.py);
    burada yalnızca yazma yapılır.
    """
    with _conn() as con:
        con.execute(
            "UPDATE calendar_events SET event_time=?, notified=0 WHERE id=?",
            (next_time, event_id),
        )


def _sync_event_delete(event_id: str) -> None:
    with _conn() as con:
        con.execute("DELETE FROM calendar_events WHERE id=?", (event_id,))


def _sync_events_due_for_reminder() -> list[dict]:
    """Hatırlatma zamanı gelmiş, henüz bildirilmemiş etkinlikleri döndür."""
    now = time.time()
    with _conn() as con:
        rows = con.execute(
            """SELECT * FROM calendar_events
               WHERE notified=0
               AND (event_time - remind_before_minutes * 60) <= ?
               AND event_time > ?""",
            (now, now - 60),
        ).fetchall()
        return [dict(r) for r in rows]


def _sync_events_missed_recurring() -> list[dict]:
    """Bildirilmemiş ve `event_time`'ı 60 sn'lik tarama penceresini geçmiş tekrarlayan etkinlikler.

    CAL-RECUR-MISSED-1: `_sync_events_due_for_reminder` bunları döndürmez (servis o
    sırada kapalıydıysa etkinlik takılıyordu). Tek seferlik (`recurring` boş)
    etkinlikler bilerek dışarıda — onların davranışı değişmez.
    """
    now = time.time()
    with _conn() as con:
        rows = con.execute(
            """SELECT * FROM calendar_events
               WHERE notified=0
               AND recurring IS NOT NULL AND recurring != ''
               AND event_time <= ?""",
            (now - 60,),
        ).fetchall()
        return [dict(r) for r in rows]


# ── Async public API ──────────────────────────────────────────────

async def event_create(
    title: str,
    event_time: float,
    description: str = "",
    remind_before_minutes: int = 30,
    recurring: str | None = None,
    anchor_day: int | None = None,
) -> dict:
    return await run_in_thread(
        _sync_event_create, title, event_time, description, remind_before_minutes, recurring,
        anchor_day,
    )


async def event_get(event_id: str) -> dict | None:
    return await run_in_thread(_sync_event_get, event_id)


async def event_list_upcoming(limit: int = 10) -> list[dict]:
    return await run_in_thread(_sync_event_list_upcoming, limit)


async def event_mark_notified(event_id: str) -> None:
    return await run_in_thread(_sync_event_mark_notified, event_id)


async def event_reschedule(event_id: str, next_time: float) -> None:
    return await run_in_thread(_sync_event_reschedule, event_id, next_time)


async def event_delete(event_id: str) -> None:
    return await run_in_thread(_sync_event_delete, event_id)


async def events_due_for_reminder() -> list[dict]:
    return await run_in_thread(_sync_events_due_for_reminder)


async def events_missed_recurring() -> list[dict]:
    return await run_in_thread(_sync_events_missed_recurring)
