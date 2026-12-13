"""CAL-RECUR-MISSED-1 — servis kapalıyken kaçırılan tekrarlayan etkinlik + aylık gün kayması.

Bölüm A: aylık tekrar asıl günü (anchor_day) korur: 31 Ocak → 28 Şubat → 31 Mart.
Bölüm B: kaçırılan tekrarlayan etkinlik ileri sarılır, tek "kaçırıldı" bildirimi gider.
Bölüm C: tek seferlik etkinliğin bugünkü davranışı değişmez.
Bölüm D: anchor_day kolonu göçü — idempotent, veri kaybı yok, mevcut satırlar doldurulur.
"""
from __future__ import annotations

import datetime
import sqlite3
import time
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest


def _tz():
    from backend.config import get_settings
    return ZoneInfo(get_settings().timezone)


def _ts(year, month, day, hour=9, minute=0) -> float:
    return datetime.datetime(year, month, day, hour, minute, tzinfo=_tz()).timestamp()


def _local(ts: float) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(ts, _tz())


@pytest.fixture
def tmp_db(tmp_path):
    db_file = tmp_path / "test_cal.db"
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store import sqlite_store
        sqlite_store.init_db()
        sqlite_store.init_db_migrations()
        yield db_file


# ── A: aylık tekrar asıl günü korur ───────────────────────────────

def test_monthly_keeps_anchor_day_across_short_month():
    """31 Ocak aylık → 28 Şub → 31 Mar (kırpılan gün sonraki aylara taşınmaz)."""
    from backend.features.calendar_recurrence import next_occurrence

    jan = _ts(2026, 1, 31)
    feb = next_occurrence(jan, "monthly", 0, now=jan, anchor_day=31)
    assert (_local(feb).month, _local(feb).day) == (2, 28)
    mar = next_occurrence(feb, "monthly", 0, now=feb, anchor_day=31)
    assert (_local(mar).month, _local(mar).day) == (3, 31)


def test_monthly_leap_year_feb_29_then_back_to_31():
    from backend.features.calendar_recurrence import next_occurrence

    jan = _ts(2028, 1, 31)
    feb = next_occurrence(jan, "monthly", 0, now=jan, anchor_day=31)
    assert (_local(feb).month, _local(feb).day) == (2, 29)
    mar = next_occurrence(feb, "monthly", 0, now=feb, anchor_day=31)
    assert (_local(mar).month, _local(mar).day) == (3, 31)


def test_monthly_without_anchor_falls_back_to_current_day():
    """anchor_day yoksa (eski satır) davranış eskisi gibi: mevcut günden hesapla."""
    from backend.features.calendar_recurrence import next_occurrence

    jan = _ts(2026, 1, 31)
    feb = next_occurrence(jan, "monthly", 0, now=jan)
    assert (_local(feb).month, _local(feb).day) == (2, 28)
    mar = next_occurrence(feb, "monthly", 0, now=feb)
    assert (_local(mar).month, _local(mar).day) == (3, 28)


def test_anchor_day_of_uses_configured_timezone():
    from backend.features.calendar_recurrence import anchor_day_of

    assert anchor_day_of(_ts(2026, 1, 31, 23, 30)) == 31


def test_daily_and_weekly_ignore_anchor_day():
    from backend.features.calendar_recurrence import next_occurrence

    start = _ts(2026, 5, 10)
    assert _local(next_occurrence(start, "daily", 0, now=start, anchor_day=3)).day == 11
    assert _local(next_occurrence(start, "weekly", 0, now=start, anchor_day=3)).day == 17


# ── B: kaçırılan tekrarlayan etkinlik ileri sarılır ───────────────

def test_fast_forward_daily_skips_all_missed_and_counts_them():
    from backend.features.calendar_recurrence import fast_forward

    start = _ts(2026, 5, 10)
    now = _ts(2026, 5, 13, 10, 0)  # 10, 11, 12, 13 (09:00) kaçırıldı
    nxt, skipped = fast_forward(start, "daily", now=now)

    assert skipped == 4
    assert (_local(nxt).day, _local(nxt).hour) == (14, 9)


def test_fast_forward_keeps_occurrence_still_inside_grace_window():
    """Henüz 60 sn'lik normal pencerede olan oluşum atlanmaz (olağan akış bildirir)."""
    from backend.features.calendar_recurrence import fast_forward

    start = _ts(2026, 5, 10)
    now = start + 30
    nxt, skipped = fast_forward(start, "daily", now=now)

    assert nxt == start
    assert skipped == 0


def test_fast_forward_monthly_uses_anchor_day():
    from backend.features.calendar_recurrence import fast_forward

    feb = _ts(2026, 2, 28)  # 31'inde kurulmuş etkinlik, Şubat'a kırpılmış
    now = _ts(2026, 3, 5)
    nxt, skipped = fast_forward(feb, "monthly", now=now, anchor_day=31)

    assert skipped == 1
    assert (_local(nxt).month, _local(nxt).day) == (3, 31)


def test_fast_forward_unknown_type_returns_none():
    from backend.features.calendar_recurrence import fast_forward

    assert fast_forward(_ts(2026, 5, 10), "hourly", now=_ts(2026, 6, 1)) is None
    assert fast_forward(_ts(2026, 5, 10), None, now=_ts(2026, 6, 1)) is None


def _missed_event(**over):
    start = _ts(2026, 5, 10)
    ev = {
        "id": "evt-m", "title": "Günlük Toplantı", "event_time": start,
        "remind_before_minutes": 30, "recurring": "daily", "anchor_day": 10,
        "notified": 0,
    }
    ev.update(over)
    return ev


async def test_missed_recurring_event_is_fast_forwarded_with_single_notice():
    event = _missed_event()
    now = _ts(2026, 5, 13, 10, 0)
    reschedule, mark, send = AsyncMock(), AsyncMock(), AsyncMock()

    with patch("backend.store.sqlite_wrapper.store.events_missed_recurring",
               AsyncMock(return_value=[event])), \
         patch("backend.store.sqlite_wrapper.store.event_reschedule", reschedule), \
         patch("backend.store.sqlite_wrapper.store.event_mark_notified", mark):
        from backend.features.calendar import check_and_notify_missed

        await check_and_notify_missed(send, now=now)

    send.assert_awaited_once()
    msg = send.await_args.args[0]
    assert "Günlük Toplantı" in msg
    assert "4" in msg  # kaçırılan tekrar sayısı
    mark.assert_not_awaited()
    reschedule.assert_awaited_once()
    event_id, next_time = reschedule.await_args.args
    assert event_id == "evt-m"
    assert (_local(next_time).day, _local(next_time).hour) == (14, 9)


async def test_missed_notice_failure_leaves_event_untouched():
    reschedule = AsyncMock()
    with patch("backend.store.sqlite_wrapper.store.events_missed_recurring",
               AsyncMock(return_value=[_missed_event()])), \
         patch("backend.store.sqlite_wrapper.store.event_reschedule", reschedule):
        from backend.features.calendar import check_and_notify_missed

        await check_and_notify_missed(AsyncMock(side_effect=RuntimeError("boom")),
                                      now=_ts(2026, 5, 13, 10, 0))

    reschedule.assert_not_awaited()


async def test_missed_ignores_unrecognised_recurring_type():
    reschedule, send = AsyncMock(), AsyncMock()
    with patch("backend.store.sqlite_wrapper.store.events_missed_recurring",
               AsyncMock(return_value=[_missed_event(recurring="hourly")])), \
         patch("backend.store.sqlite_wrapper.store.event_reschedule", reschedule):
        from backend.features.calendar import check_and_notify_missed

        await check_and_notify_missed(send, now=_ts(2026, 5, 13, 10, 0))

    send.assert_not_awaited()
    reschedule.assert_not_awaited()


def test_missed_notice_text_exists_in_both_locales():
    from backend.i18n import t

    for lang in ("tr", "en"):
        text = t("calendar.missed", lang, title="X", time="01.01.2026 09:00", count=3,
                 next="02.01.2026 09:00")
        assert text != "calendar.missed"
        assert "X" in text and "3" in text


# ── C: store sorguları — tek seferlik etkinlik değişmez ───────────

async def test_store_missed_query_returns_only_unnotified_past_recurring(tmp_db):
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.sqlite_wrapper import store

        now = time.time()
        rec = await store.event_create("rec", now - 7200, "", 30, "daily", anchor_day=1)
        await store.event_create("one-shot", now - 7200, "", 30, None)
        fut = await store.event_create("future", now + 7200, "", 30, "daily", anchor_day=1)
        done = await store.event_create("done", now - 7200, "", 30, "daily", anchor_day=1)
        await store.event_mark_notified(done["id"])

        missed = await store.events_missed_recurring()
        due = await store.events_due_for_reminder()

    ids = {e["id"] for e in missed}
    assert ids == {rec["id"]}
    assert fut["id"] not in {e["id"] for e in due}
    assert all(e["title"] != "one-shot" for e in due + missed)  # eski davranış: dokunulmaz


async def test_store_reschedule_after_fast_forward_resets_notified(tmp_db):
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.store.sqlite_wrapper import store

        now = time.time()
        ev = await store.event_create("rec", now - 7200, "", 30, "daily", anchor_day=1)
        await store.event_reschedule(ev["id"], now + 3600)
        assert await store.events_missed_recurring() == []
        got = await store.event_get(ev["id"])

    assert got["event_time"] == pytest.approx(now + 3600)
    assert got["notified"] == 0
    assert got["anchor_day"] == 1


async def test_feature_create_event_stores_anchor_day(tmp_db):
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        from backend.features.calendar import create_event

        ev = await create_event("aylik", _ts(2026, 1, 31, 8, 0), recurring="monthly")

    assert ev["anchor_day"] == 31


# ── D: anchor_day göçü ────────────────────────────────────────────

def _legacy_db(path):
    """anchor_day kolonu OLMAYAN eski şema + mevcut satırlar."""
    con = sqlite3.connect(path)
    con.execute(
        """CREATE TABLE calendar_events (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT DEFAULT '',
            event_time REAL NOT NULL, remind_before_minutes INTEGER DEFAULT 30,
            recurring TEXT, notified INTEGER DEFAULT 0, created_at REAL NOT NULL)"""
    )
    rows = [
        ("a", "aylik-31", _ts(2026, 1, 31), "monthly"),
        ("b", "gunluk", _ts(2026, 5, 10), "daily"),
        ("c", "tek", _ts(2026, 5, 12), None),
    ]
    for rid, title, ts, rec in rows:
        con.execute(
            "INSERT INTO calendar_events (id,title,event_time,recurring,created_at) VALUES (?,?,?,?,?)",
            (rid, title, ts, rec, 0.0),
        )
    con.commit()
    con.close()


def test_migration_adds_anchor_day_and_backfills_from_event_time(tmp_path):
    db_file = tmp_path / "legacy.db"
    _legacy_db(db_file)
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store import sqlite_store
        from backend.store._connection import _conn

        sqlite_store.init_db()  # canlı akış: önce init_db, sonra göçler
        sqlite_store.init_db_migrations()
        with _conn() as con:
            rows = {r["id"]: dict(r) for r in con.execute("SELECT * FROM calendar_events")}

    assert rows["a"]["anchor_day"] == 31
    assert rows["b"]["anchor_day"] == 10
    assert rows["c"]["anchor_day"] == 12
    # Veri kaybı yok
    assert {r["title"] for r in rows.values()} == {"aylik-31", "gunluk", "tek"}
    assert rows["a"]["event_time"] == _ts(2026, 1, 31)


def test_migration_is_idempotent_and_does_not_overwrite_existing_anchor(tmp_path):
    db_file = tmp_path / "legacy2.db"
    _legacy_db(db_file)
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store import sqlite_store
        from backend.store._connection import _conn

        sqlite_store.init_db()
        sqlite_store.init_db_migrations()
        with _conn() as con:
            # Şubat'a kırpılmış etkinlik: event_time 28 ama asıl gün 31 (elle yazılmış)
            con.execute("UPDATE calendar_events SET event_time=?, anchor_day=31 WHERE id='a'",
                        (_ts(2026, 2, 28),))
        sqlite_store.init_db_migrations()
        sqlite_store.init_db_migrations()
        with _conn() as con:
            a = dict(con.execute("SELECT * FROM calendar_events WHERE id='a'").fetchone())
            n = con.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0]

    assert a["anchor_day"] == 31
    assert n == 3
