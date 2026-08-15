"""Takvim feature — create_event ve list_upcoming testleri.

DB çağrıları mock'lanır; gerçek SQLite bağlantısı açılmaz.
"""
import pytest
import time
from unittest.mock import AsyncMock, patch


async def test_create_event_returns_dict():
    """create_event → DB'ye yazar ve oluşturulan event dict döner."""
    fake_event = {
        "id": "evt-uuid-1",
        "title": "Doktor Randevusu",
        "event_time": time.time() + 86400,
        "description": "",
        "remind_before_minutes": 30,
        "recurring": None,
    }

    with patch(
        "backend.store.sqlite_wrapper.store.event_create",
        AsyncMock(return_value=fake_event),
    ):
        from backend.features.calendar import create_event

        result = await create_event(
            title="Doktor Randevusu",
            event_time=fake_event["event_time"],
        )

    assert result["id"] == "evt-uuid-1"
    assert result["title"] == "Doktor Randevusu"


async def test_list_upcoming_returns_list():
    """list_upcoming → DB'den gelecek etkinlikleri döner."""
    fake_events = [
        {"id": "e1", "title": "Toplantı", "event_time": time.time() + 3600},
        {"id": "e2", "title": "Randevu", "event_time": time.time() + 7200},
    ]

    with patch(
        "backend.store.sqlite_wrapper.store.event_list_upcoming",
        AsyncMock(return_value=fake_events),
    ):
        from backend.features.calendar import list_upcoming

        result = await list_upcoming(limit=5)

    assert len(result) == 2
    assert result[0]["title"] == "Toplantı"
    assert result[1]["id"] == "e2"


# ── BUG-DATA-2: tekrarlayan etkinlikler ───────────────────────────


def _ts(year, month, day, hour=9, minute=0) -> float:
    """Yapılandırılmış saat diliminde yerel duvar saatinden Unix timestamp."""
    import datetime
    from zoneinfo import ZoneInfo
    from backend.config import get_settings

    tz = ZoneInfo(get_settings().timezone)
    return datetime.datetime(year, month, day, hour, minute, tzinfo=tz).timestamp()


def _local(ts: float):
    """Timestamp → yapılandırılmış saat diliminde datetime."""
    import datetime
    from zoneinfo import ZoneInfo
    from backend.config import get_settings

    return datetime.datetime.fromtimestamp(ts, ZoneInfo(get_settings().timezone))


def test_next_occurrence_daily_keeps_wall_clock():
    """daily → ertesi gün, aynı duvar saati."""
    from backend.features.calendar_recurrence import next_occurrence

    start = _ts(2026, 5, 10)
    nxt = _local(next_occurrence(start, "daily", 30, now=start))

    assert (nxt.month, nxt.day) == (5, 11)
    assert (nxt.hour, nxt.minute) == (9, 0)


def test_next_occurrence_weekly_advances_seven_days():
    from backend.features.calendar_recurrence import next_occurrence

    start = _ts(2026, 5, 10)
    nxt = _local(next_occurrence(start, "weekly", 0, now=start))

    assert (nxt.month, nxt.day) == (5, 17)


def test_next_occurrence_monthly_clamps_to_short_month():
    """31 Ocak → 28 Şubat (ay sonu kırpması, gün taşması yok)."""
    from backend.features.calendar_recurrence import next_occurrence

    start = _ts(2026, 1, 31)
    nxt = _local(next_occurrence(start, "monthly", 0, now=start))

    assert (nxt.month, nxt.day) == (2, 28)


def test_next_occurrence_unknown_type_returns_none():
    """Tanınmayan/boş tekrar tipi → None (tek seferlik etkinlik gibi davranılır)."""
    from backend.features.calendar_recurrence import next_occurrence

    now = time.time()
    assert next_occurrence(now, None, 0) is None
    assert next_occurrence(now, "", 0) is None
    assert next_occurrence(now, "hourly", 0) is None


def test_next_occurrence_skips_ahead_when_lead_exceeds_period():
    """Hatırlatma süresi tekrar aralığından uzunsa hatırlatma anı geleceğe taşınır.

    Aksi halde etkinlik her dakika yeniden tetiklenirdi.
    """
    from backend.features.calendar_recurrence import next_occurrence

    now = _ts(2026, 5, 10)
    nxt = next_occurrence(now, "daily", 2880, now=now)  # 2 gün önce hatırlat

    assert nxt - 2880 * 60 > now


async def test_recurring_event_is_rescheduled_instead_of_marked_notified():
    """BUG-DATA-2: tekrarlayan etkinlik notified=1 ile kilitlenmemeli."""
    now = time.time()
    event = {
        "id": "evt-rec",
        "title": "Günlük Toplantı",
        "event_time": now + 1800,
        "remind_before_minutes": 30,
        "recurring": "daily",
    }
    reschedule, mark = AsyncMock(), AsyncMock()

    with patch(
        "backend.store.sqlite_wrapper.store.events_due_for_reminder",
        AsyncMock(return_value=[event]),
    ), patch(
        "backend.store.sqlite_wrapper.store.event_reschedule", reschedule
    ), patch(
        "backend.store.sqlite_wrapper.store.event_mark_notified", mark
    ):
        from backend.features.calendar import check_and_notify_reminders

        await check_and_notify_reminders(AsyncMock())

    mark.assert_not_awaited()
    reschedule.assert_awaited_once()
    event_id, next_time = reschedule.await_args.args
    assert event_id == "evt-rec"
    # Bir sonraki oluşum ~1 gün sonrası ve hatırlatma anı gelecekte
    assert next_time - event["event_time"] == pytest.approx(86400, abs=3600)
    assert next_time - 30 * 60 > now


async def test_one_shot_event_is_still_marked_notified():
    """Tekrarsız etkinlik davranışı değişmemeli."""
    event = {
        "id": "evt-one",
        "title": "Doktor",
        "event_time": time.time() + 1800,
        "remind_before_minutes": 30,
        "recurring": None,
    }
    reschedule, mark = AsyncMock(), AsyncMock()

    with patch(
        "backend.store.sqlite_wrapper.store.events_due_for_reminder",
        AsyncMock(return_value=[event]),
    ), patch(
        "backend.store.sqlite_wrapper.store.event_reschedule", reschedule
    ), patch(
        "backend.store.sqlite_wrapper.store.event_mark_notified", mark
    ):
        from backend.features.calendar import check_and_notify_reminders

        await check_and_notify_reminders(AsyncMock())

    mark.assert_awaited_once_with("evt-one")
    reschedule.assert_not_awaited()


async def test_failed_send_leaves_event_untouched():
    """Bildirim gönderilemezse etkinlik ilerletilmez — sonraki turda tekrar denenir."""
    event = {
        "id": "evt-rec",
        "title": "Günlük Toplantı",
        "event_time": time.time() + 1800,
        "remind_before_minutes": 30,
        "recurring": "daily",
    }
    reschedule, mark = AsyncMock(), AsyncMock()

    with patch(
        "backend.store.sqlite_wrapper.store.events_due_for_reminder",
        AsyncMock(return_value=[event]),
    ), patch(
        "backend.store.sqlite_wrapper.store.event_reschedule", reschedule
    ), patch(
        "backend.store.sqlite_wrapper.store.event_mark_notified", mark
    ):
        from backend.features.calendar import check_and_notify_reminders

        await check_and_notify_reminders(AsyncMock(side_effect=RuntimeError("boom")))

    reschedule.assert_not_awaited()
    mark.assert_not_awaited()
