"""EXEC-LIMIT-DETECT-002 — Claude kotası dolunca koşu iptal olmaz, sıfırlanmayı bekleyip sürer.

Katmanlar:
  * Okuma — `parse_reset_at` (iletideki sıfırlanma anı).
  * Sınıflandırma — Bridge'in `502 empty_cli_response` + `cli_tail` gövdesi kota sayılır.
  * Politika — `QuotaWaitPolicy` (saf).
  * Kapı — `FaultGate` kota yolu (sahte saat; gerçek bekleme yok).
  * Runner bütünleşik — gerçek `BacklogExecutorAgent.run()`; Bridge ve saat sahte.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from backend.features.backlog_executor._failures import (
    LIMIT_MESSAGE_RE,
    FailureCause,
    FailureClassifier,
    FailureKind,
    FailureVerdict,
    RunAbort,
)
from backend.features.backlog_executor._fault_wait import (
    FaultGate,
    FaultWaitConfig,
    FaultWaitPolicy,
    WaitClock,
)
from backend.features.backlog_executor._quota_wait import (
    QuotaWaitConfig,
    QuotaWaitPolicy,
    parse_reset_at,
)
from tests.test_backlog_fault_wait import (  # noqa: F401 — fikstürler
    _OK,
    FakeClock,
    FakeProbe,
    StatusBridge,
    _reset_runtime_state,
    _Reporter,
    _run,
    _sent,
    _settings,
    legacy,
)

IST = ZoneInfo("Europe/Istanbul")
NOW = datetime(2026, 10, 16, 1, 0, tzinfo=IST)
LIMIT_5H = "You've hit your 5-hour limit · resets 3am (Europe/Istanbul)"
LIMIT_WEEK = "You've hit your weekly limit · resets Oct 18 at 7pm (Europe/Istanbul)"


def _quota(detail: str) -> FailureVerdict:
    return FailureVerdict(FailureKind.RUN, "Bridge HTTP 502", FailureCause.QUOTA, detail)


# ═════════════════════════════════════════════════════════════════════════════
# Okuma
# ═════════════════════════════════════════════════════════════════════════════

class TestParseResetAt:
    def test_hour_only_same_day(self):
        assert parse_reset_at(LIMIT_5H, NOW) == datetime(2026, 10, 16, 3, 0, tzinfo=IST)

    def test_hour_already_passed_rolls_to_next_day(self):
        assert parse_reset_at("resets 7pm", NOW.replace(hour=20)) == datetime(2026, 10, 17, 19, 0, tzinfo=IST)

    def test_minutes_and_date(self):
        assert parse_reset_at("resets 7:30pm", NOW) == datetime(2026, 10, 16, 19, 30, tzinfo=IST)
        assert parse_reset_at(LIMIT_WEEK, NOW) == datetime(2026, 10, 18, 19, 0, tzinfo=IST)

    def test_zone_in_message_wins(self):
        now_utc = NOW.astimezone(timezone.utc)
        reset = parse_reset_at(LIMIT_5H, now_utc)
        assert reset == datetime(2026, 10, 16, 0, 0, tzinfo=timezone.utc)   # 03:00 İstanbul

    def test_unreadable(self):
        assert parse_reset_at("empty_cli_response", NOW) is None
        assert parse_reset_at("resets 25pm", NOW) is None
        assert parse_reset_at(LIMIT_5H, NOW.replace(tzinfo=None)) is None


# ═════════════════════════════════════════════════════════════════════════════
# Sınıflandırma
# ═════════════════════════════════════════════════════════════════════════════

class TestClassification:
    def test_current_cli_wording_is_a_limit(self):
        assert LIMIT_MESSAGE_RE.search(LIMIT_5H)
        assert LIMIT_MESSAGE_RE.search(LIMIT_WEEK)
        assert LIMIT_MESSAGE_RE.search("You've hit your limit · resets 3am")

    def test_bridge_empty_response_with_tail_is_quota_and_keeps_text(self):
        detail = f"empty_cli_response · {LIMIT_5H}"
        verdict = FailureClassifier().classify_http_status(502, detail)
        assert verdict.cause is FailureCause.QUOTA and verdict.aborts_run
        assert verdict.detail == detail

    def test_empty_response_without_tail_stays_bridge_error(self):
        verdict = FailureClassifier().classify_http_status(502, "empty_cli_response")
        assert verdict.cause is FailureCause.BRIDGE_ERROR

    def test_limit_answer_keeps_message(self):
        verdict = FailureClassifier().classify_limit_message(LIMIT_5H)
        assert verdict.cause is FailureCause.QUOTA and verdict.detail == LIMIT_5H


# ═════════════════════════════════════════════════════════════════════════════
# Politika
# ═════════════════════════════════════════════════════════════════════════════

class TestPolicy:
    def _policy(self, max_wait: float = 21600) -> QuotaWaitPolicy:
        return QuotaWaitPolicy(QuotaWaitConfig(max_wait_seconds=max_wait))

    def test_waits_until_reset_plus_margin(self):
        plan = self._policy().plan(LIMIT_5H, NOW, 0)
        assert plan.wait and plan.seconds == 2 * 3600 + 120
        assert plan.reset_at == datetime(2026, 10, 16, 3, 0, tzinfo=IST)

    def test_unreadable_reset_polls(self):
        plan = self._policy().plan("usage limit reached", NOW, 0)
        assert plan.wait and plan.seconds == 900 and plan.reset_at is None

    def test_beyond_cap_aborts_with_restart_time(self):
        plan = self._policy().plan(LIMIT_WEEK, NOW, 0)
        assert not plan.wait
        assert "18.10 19:00" in plan.reason and "yeniden başlat" in plan.reason

    def test_total_cap_counts_previous_waits(self):
        plan = self._policy(max_wait=3600).plan("usage limit reached", NOW, 3000)
        assert not plan.wait

    def test_disabled(self):
        plan = QuotaWaitPolicy(QuotaWaitConfig()).plan(LIMIT_5H, NOW, 0)
        assert not plan.wait and plan.reason == ""

    def test_config_from_settings(self):
        assert QuotaWaitConfig.from_settings(SimpleNamespace(backlog_quota_wait_max_seconds=7200)).max_wait_seconds == 7200
        assert not QuotaWaitConfig.from_settings(SimpleNamespace()).enabled
        assert not QuotaWaitConfig.from_settings(SimpleNamespace(backlog_quota_wait_max_seconds=True)).enabled


# ═════════════════════════════════════════════════════════════════════════════
# Kapı
# ═════════════════════════════════════════════════════════════════════════════

def _clock_at(start: datetime) -> tuple[FakeClock, WaitClock]:
    """Sahte saat + ona bağlı duvar saati; runner yardımcısı da (`wait_clock()`) aynısını alır."""
    clock = FakeClock()
    wait_clock = WaitClock(now=clock.now, sleep=clock.sleep, wall=lambda: start + timedelta(seconds=clock.t))
    clock.wait_clock = lambda: wait_clock
    return clock, wait_clock


def _gate(*, max_wait: float = 21600, connection_budget: float = 900.0, cancel=lambda: False):
    clock, wait_clock = _clock_at(NOW)
    reporter = _Reporter()
    abort = RunAbort()
    gate = FaultGate(
        policy=FaultWaitPolicy(FaultWaitConfig(budget_seconds=connection_budget)),
        probe=FakeProbe([True], clock), abort=abort, cancel_requested=cancel, reporter=reporter,
        clock=wait_clock, quota_policy=QuotaWaitPolicy(QuotaWaitConfig(max_wait_seconds=max_wait)),
    )
    return SimpleNamespace(gate=gate, clock=clock, reporter=reporter, abort=abort)


class TestGate:
    async def test_waits_until_reset_then_retries(self):
        env = _gate()
        assert await env.gate.should_retry(_quota(LIMIT_5H), "A-1") is True
        assert env.clock.t == 2 * 3600 + 120
        assert env.reporter.names() == ["waiting", "finished"]
        started, finished = env.reporter.events[0][1], env.reporter.events[1][1]
        assert started.kind == "quota" and started.resume_at == "16.10 03:00" and started.subjects == ("A-1",)
        assert finished.outcome == "resumed" and not env.abort.triggered

    async def test_repeated_quota_is_not_an_item_fault(self):
        env = _gate()
        for _ in range(4):   # bağlantı yolunun "aynı madde 2 kez daha" tavanı burada geçerli değil
            assert await env.gate.should_retry(_quota("usage limit reached"), "A-1") is True
        assert not env.abort.triggered

    async def test_concurrent_workers_share_one_wait(self):
        env = _gate()
        results = await asyncio.gather(
            env.gate.should_retry(_quota(LIMIT_5H), "A-1"),
            env.gate.should_retry(_quota(LIMIT_5H), "B-2"),
        )
        assert results == [True, True]
        assert env.reporter.names() == ["waiting", "finished"]
        assert env.reporter.events[1][1].subjects == ("A-1", "B-2")

    async def test_dispatch_is_held_while_waiting(self):
        env = _gate()
        order: list[str] = []

        async def dispatcher():
            await asyncio.sleep(0)
            await env.gate.wait_until_open()
            order.append(f"dispatch@{env.clock.t:.0f}")

        await asyncio.gather(env.gate.should_retry(_quota(LIMIT_5H), "A-1"), dispatcher())
        assert order == [f"dispatch@{2 * 3600 + 120}"]

    async def test_weekly_limit_aborts_with_reason(self):
        env = _gate()
        assert await env.gate.should_retry(_quota(LIMIT_WEEK), "A-1") is False
        assert env.abort.triggered and "18.10 19:00" in env.abort.reason
        assert env.reporter.names() == []

    async def test_cancel_during_wait(self):
        flag = {"cancel": False}
        env = _gate(cancel=lambda: flag["cancel"])
        env.clock.on_sleep = lambda c: flag.update(cancel=c.t >= 60)
        assert await env.gate.should_retry(_quota(LIMIT_5H), "A-1") is False
        assert env.abort.triggered and "kota beklenirken" in env.abort.reason

    async def test_disabled_quota_aborts_like_before(self):
        env = _gate(max_wait=0)
        # Eski davranış: kota beklenmez; iptali çağıran (runner) eskisi gibi tetikler.
        assert await env.gate.should_retry(_quota(LIMIT_5H), "A-1") is False
        assert env.reporter.names() == [] and env.clock.t == 0

    async def test_connection_budget_is_not_consumed(self):
        env = _gate()
        await env.gate.should_retry(_quota(LIMIT_5H), "A-1")
        transient = FailureVerdict(FailureKind.RUN, "Bridge HTTP 500", FailureCause.BRIDGE_ERROR)
        assert await env.gate.should_retry(transient, "A-1") is True   # bağlantı bütçesi dolmadı


# ═════════════════════════════════════════════════════════════════════════════
# Runner bütünleşik — eski yol (paralel = 1)
# ═════════════════════════════════════════════════════════════════════════════

class TestRunner:
    async def test_quota_502_waits_for_reset_and_completes(self, legacy, _no_real_messenger_sends):
        legacy.backlog.write_text("- [ ] SEC-001 Bir\n- [ ] SEC-002 İki\n", encoding="utf-8")
        clock, wait_clock = _clock_at(NOW)

        async def handler(subject, attempt, _body):
            if subject == "SEC-001" and attempt == 1:
                return 502, {"error": "empty_cli_response", "session_id": "x", "cli_tail": LIMIT_5H}
            return 200, {"answer": _OK}

        bridge = StatusBridge(handler, clock)
        settings = _settings(backlog_quota_wait_max_seconds=21600)
        out = await _run(legacy.root, legacy.progress, bridge, FakeProbe([True], clock), settings=settings, parallel=1)

        assert bridge.calls[0] == ("SEC-001", 0.0)
        assert bridge.calls[1] == ("SEC-001", 2 * 3600 + 120)          # sıfırlanma + pay
        assert (out.result["completed"], out.result["failed"]) == (2, 0)
        text = legacy.backlog.read_text(encoding="utf-8")
        assert "- [x] SEC-001" in text and "- [x] SEC-002" in text and "başarısız)" not in text
        progress = json.loads(legacy.progress.read_text(encoding="utf-8"))
        assert progress["status"] == "completed"
        assert progress["fault_wait"]["kind"] == "quota" and progress["fault_wait"]["outcome"] == "resumed"

        sent = _sent(_no_real_messenger_sends)
        wait = [m for m in sent if "Claude kotası doldu" in m]
        back = [m for m in sent if "Kota açıldı" in m]
        assert len(wait) == 1 and "16.10 03:00" in wait[0] and "SEC-001" in wait[0]
        assert len(back) == 1 and sent.index(wait[0]) < sent.index(back[0])
        assert not any("İptal" in m for m in sent)
