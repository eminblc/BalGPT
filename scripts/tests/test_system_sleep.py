"""SLEEP-1 — `/sleep <süre>` testleri.

Kapsam: süre ayrıştırma + sınırlar, yetki (owner + matematik + TOTP kademesi,
ön doğrulamanın TOTP harcatmaması), RTC alarmı kurulamazsa/doğrulanamazsa
ASLA askıya alınmaması, mesaj sırası (planlanan saat → suspend → uyandım),
izin listesi (kapatma/yeniden başlatma çalıştırılamaz), uyanma tespiti.
Hiçbir test gerçek sudo / rtcwake / systemctl çağırmaz.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app_types import SessionState
from backend.features.system_sleep import (
    SleepDurationError,
    SleepDurationParser,
    SleepOutcome,
    SleepProblem,
    SystemSleepService,
)
from backend.features.system_sleep.privileged import (
    AllowlistedPrivilegedRunner,
    PrivilegedCommandRejected,
    is_allowed_sleep_argv,
)
from backend.features.system_sleep.rtc import RtcAlarmError, RtcWakeAlarm
from backend.features.system_sleep.support import SleepSupportChecker
from backend.features.system_sleep.suspend import SystemSuspender
from backend.features.system_sleep.wake_watch import WakeWatcher
from backend.guards.permission import Perm

NOW = 1_800_000_000.0


# ── Sahteler ───────────────────────────────────────────────────────

class FakeRunner:
    """PrivilegedRunner sahtesi — `rtcwake -m no` başarılıysa sysfs'e alarm yazar."""

    def __init__(self, wakealarm: Path, *, now: float = NOW, rtcwake_rc: int = 0,
                 write_alarm: bool = True, alarm_offset: int = 0, suspend_rc: int = 0,
                 events: list | None = None) -> None:
        self.calls: list[list[str]] = []
        self._wakealarm = wakealarm
        self._now = now
        self._rtcwake_rc = rtcwake_rc
        self._write_alarm = write_alarm
        self._alarm_offset = alarm_offset
        self._suspend_rc = suspend_rc
        self._events = events if events is not None else []

    async def run(self, argv, timeout):
        argv = list(argv)
        self.calls.append(argv)
        if argv[:1] == ["rtcwake"] and "no" in argv:
            self._events.append("arm")
            if self._rtcwake_rc != 0:
                return self._rtcwake_rc, "rtcwake: write error"
            if self._write_alarm:
                seconds = int(argv[-1])
                self._wakealarm.write_text(str(int(self._now) + seconds + self._alarm_offset))
            return 0, ""
        if argv[:1] == ["rtcwake"] and "disable" in argv:
            self._events.append("disarm")
            self._wakealarm.write_text("")
            return 0, ""
        if argv == ["systemctl", "suspend"]:
            self._events.append("suspend")
            return self._suspend_rc, "" if self._suspend_rc == 0 else "Failed to suspend"
        raise AssertionError(f"beklenmeyen argv: {argv}")


class FakeClock:
    """`suspend()` çağrısında askı süresini sıçratan saat."""

    def __init__(self) -> None:
        self.suspended = 100.0
        self.mono = 1000.0

    def suspended_seconds(self) -> float:
        return self.suspended

    def monotonic(self) -> float:
        return self.mono


class RecordingReporter:
    def __init__(self, events: list, *, planned_raises: bool = False) -> None:
        self.events = events
        self.planned_raises = planned_raises
        self.planned_args: dict | None = None
        self.failed_args: list[dict] = []
        self.woke_args: dict | None = None

    async def planned(self, *, minutes, wake_at_epoch):
        self.events.append("planned")
        if self.planned_raises:
            raise RuntimeError("telegram down")
        self.planned_args = {"minutes": minutes, "wake_at_epoch": wake_at_epoch}

    async def failed(self, *, key, params):
        self.events.append("failed")
        self.failed_args.append({"key": key, "params": params})

    async def woke(self, *, slept_seconds, planned_minutes):
        self.events.append("woke")
        self.woke_args = {"slept_seconds": slept_seconds, "planned_minutes": planned_minutes}


def _supported(tmp_path: Path) -> SleepSupportChecker:
    state = tmp_path / "state"
    state.write_text("freeze mem disk\n")
    return SleepSupportChecker(
        wakealarm_path=tmp_path / "rtc0" / "wakealarm",
        privilege_available=lambda: True,
        platform="linux",
        power_state_path=state,
        in_container=lambda: False,
    )


def _build(tmp_path: Path, *, slept_jump: float | None = 3600.0, **runner_kw):
    (tmp_path / "rtc0").mkdir(exist_ok=True)
    wakealarm = tmp_path / "rtc0" / "wakealarm"
    wakealarm.write_text("")
    events: list = []
    runner = FakeRunner(wakealarm, events=events, **runner_kw)
    clock = FakeClock()
    now_box = [NOW]

    async def _suspend_side_effect():
        await SystemSuspender.suspend(suspender)
        if slept_jump is not None:
            clock.suspended += slept_jump
            now_box[0] += slept_jump
            raw = wakealarm.read_text().strip()
            if raw and int(raw) <= now_box[0]:
                wakealarm.write_text("")  # alarm çaldı → çekirdek temizler

    suspender = SystemSuspender(AllowlistedPrivilegedRunner(runner))
    suspend_wrapper = MagicMock()
    suspend_wrapper.suspend = AsyncMock(side_effect=_suspend_side_effect)

    async def _fake_sleep(seconds):
        clock.mono += seconds

    service = SystemSleepService(
        alarm=RtcWakeAlarm(AllowlistedPrivilegedRunner(runner), sysfs_root=tmp_path, now=lambda: now_box[0]),
        suspender=suspend_wrapper,
        watcher=WakeWatcher(clock, sleep=_fake_sleep),
        support=_supported(tmp_path),
        settle_seconds=0,
        resume_grace_seconds=90,
        sleep=AsyncMock(),
    )
    return service, runner, events, wakealarm


# ── Süre ayrıştırma + sınırlar ─────────────────────────────────────

@pytest.mark.parametrize("arg,expected", [
    ("60", 60), (" 60 ", 60), ("30dk", 30), ("30 dk", 30), ("45m", 45), ("10dakika", 10),
    ("1s", 60), ("2sa", 120), ("1 saat", 60), ("3h", 180), ("1s30dk", 90), ("1S 30DK", 90),
    ("1", 1), ("720", 720), ("12s", 720),
])
def test_parse_valid(arg, expected):
    assert SleepDurationParser().parse(arg) == expected


@pytest.mark.parametrize("arg", ["", "   ", "abc", "-5", "1.5", "60x", "1 30", "60 dakika fazla", "1" * 40, "5sn"])
def test_parse_format_errors(arg):
    with pytest.raises(SleepDurationError) as exc:
        SleepDurationParser().parse(arg)
    assert exc.value.key == "sleep.err_format"


def test_parse_rejects_backtracking_input_quickly():
    """S5852: 32 karakterlik tavan içindeki rakam dizisi + geçersiz son karakter, eski iç içe
    niceleyicili desende üstel geri izlemeye giriyordu (26 karakterde ~3 sn)."""
    import time

    started = time.perf_counter()
    with pytest.raises(SleepDurationError):
        SleepDurationParser().parse("1" * 31 + "!")
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("arg", ["123456", "123456dk", "1s 30dk x"])
def test_parse_rejects_long_numbers_and_trailing_garbage(arg):
    with pytest.raises(SleepDurationError) as exc:
        SleepDurationParser().parse(arg)
    assert exc.value.key == "sleep.err_format"


@pytest.mark.parametrize("arg,minutes", [("0", 0), ("721", 721), ("13s", 780), ("99999", 99999)])
def test_parse_range_errors(arg, minutes):
    with pytest.raises(SleepDurationError) as exc:
        SleepDurationParser().parse(arg)
    assert exc.value.key == "sleep.err_range"
    assert exc.value.params == {"minutes": minutes, "min": 1, "max": 720}


def test_error_keys_exist_in_both_locales():
    import json
    base = Path(__file__).resolve().parents[1] / "backend" / "locales"
    for lang in ("tr", "en"):
        block = json.loads((base / f"{lang}.json").read_text(encoding="utf-8"))["sleep"]
        for key in ("err_format", "err_range", "preview", "planned", "failed", "woke", "woke_early",
                    "reason_busy", "reason_rtcwake_failed", "reason_alarm_missing",
                    "reason_alarm_mismatch", "reason_suspend_failed", "reason_not_suspended",
                    "reason_no_privilege", "reason_not_linux", "reason_container",
                    "reason_no_mem_sleep", "reason_no_rtc", "reason_unexpected",
                    "active_work_warning"):
            assert key in block, f"{lang}: sleep.{key} eksik"


# ── Yetki ──────────────────────────────────────────────────────────

def test_command_registered_with_owner_totp_and_math():
    from backend.guards import get_perm_mgr
    from backend.guards.commands import registry
    from backend.routers._text_router import _MATH_CHALLENGE_CMDS

    assert registry.get("/sleep") is not None
    assert get_perm_mgr().required_perm("/sleep") is Perm.OWNER_TOTP
    assert "/sleep" in _MATH_CHALLENGE_CMDS
    # Buton kısayolu yok — auth akışını atlatan ikinci giriş noktası olmasın.
    assert getattr(registry.get("/sleep"), "button_id", None) is None


@pytest.mark.asyncio
async def test_non_owner_is_blocked_by_guard_chain():
    from backend.guards.guard_chain import GuardContext
    from backend.guards.message_guards import OwnerPermissionGuard
    from backend.guards.permission import PermissionManager

    fake_settings = MagicMock()
    fake_settings.owner_id = "111"
    with patch("backend.guards.permission.settings", fake_settings):
        guard = OwnerPermissionGuard(PermissionManager(), fake_settings, MagicMock(return_value=AsyncMock()),
                                     notification_target=None)
        result = await guard.check(GuardContext("999", "m1", "text", {"text": {"body": "/sleep 60"}}))
    assert result.passed is False
    assert result.reason == "unauthorized"


def _session() -> SessionState:
    return SessionState(active_context="main", awaiting_totp=False, awaiting_math_challenge=False,
                        awaiting_guardrail_confirm=False, awaiting_confirm_command=False,
                        pending_command="", menu_page=0)


def _sleep_command_with(service):
    from backend.guards.commands import registry
    cmd = registry.get("/sleep")
    return patch.object(cmd, "_service_factory", lambda: service)


@pytest.mark.asyncio
async def test_valid_command_starts_math_challenge_not_execution():
    from backend.routers import _text_router

    service = MagicMock()
    service.check_support.return_value = None
    service.is_busy.return_value = False
    messenger = AsyncMock()
    session = _session()
    with _sleep_command_with(service), \
         patch.object(_text_router, "get_messenger", return_value=messenger), \
         patch.object(_text_router, "log_outbound"):
        await _text_router._route_text("111", "/sleep 60", session)

    assert session.get("awaiting_math_challenge") is True
    assert session.get("math_challenge_command") == "/sleep 60"
    service.start.assert_not_called()
    sent = [c.args[1] for c in messenger.send_text.await_args_list]
    assert any("60" in s and "💤" in s for s in sent)  # önizleme
    assert len(sent) == 2  # önizleme + matematik sorusu


@pytest.mark.asyncio
async def test_invalid_duration_rejected_before_auth_flow():
    """Hatalı süre matematik/TOTP akışı başlatmaz → TOTP kodu boşa gitmez."""
    from backend.routers import _text_router

    service = MagicMock()
    messenger = AsyncMock()
    session = _session()
    with _sleep_command_with(service), \
         patch.object(_text_router, "get_messenger", return_value=messenger), \
         patch.object(_text_router, "log_outbound"):
        await _text_router._route_text("111", "/sleep 9999", session)

    assert not session.get("awaiting_math_challenge")
    assert not session.get("awaiting_totp")
    messenger.send_text.assert_awaited_once()
    assert "720" in messenger.send_text.await_args.args[1]


@pytest.mark.asyncio
async def test_unsupported_machine_rejected_before_auth_flow():
    from backend.routers import _text_router

    service = MagicMock()
    service.check_support.return_value = SleepProblem("sleep.reason_no_privilege")
    messenger = AsyncMock()
    session = _session()
    with _sleep_command_with(service), \
         patch.object(_text_router, "get_messenger", return_value=messenger), \
         patch.object(_text_router, "log_outbound"):
        await _text_router._route_text("111", "/sleep 60", session)

    assert not session.get("awaiting_math_challenge")
    assert "SYSTEM" in messenger.send_text.await_args.args[1]


@pytest.mark.asyncio
async def test_totp_ok_executes_command_with_stored_argument():
    """Matematik → TOTP doğru → komut bir kez, saklanan argümanla çalışır."""
    from backend.routers import _auth_flows

    session = _session()
    session.start_totp(cmd="/sleep 45")
    fake_cmd = MagicMock()
    fake_cmd.execute = AsyncMock()
    fake_registry = MagicMock()
    fake_registry.get.return_value = fake_cmd
    perm = MagicMock()
    from backend.guards.permission import TotpVerdict
    perm.verify_totp_verdict.return_value = TotpVerdict.OK
    db = MagicMock()
    db.totp_get_lockout = AsyncMock(return_value=(0, None))
    db.totp_reset_lockout = AsyncMock()
    with patch.object(_auth_flows, "cmd_registry", fake_registry), \
         patch.object(_auth_flows, "get_perm_mgr", return_value=perm), \
         patch("backend.store.sqlite_wrapper.store", db), \
         patch.object(_auth_flows, "log_outbound"), \
         patch.object(_auth_flows, "log_inbound"):
        await _auth_flows.handle_totp("111", {"text": {"body": "123456"}, "id": "m"}, session)

    fake_cmd.execute.assert_awaited_once_with("111", "45", session)


@pytest.mark.asyncio
async def test_execute_starts_service_and_revalidates():
    from backend.guards.commands.sleep_cmd import SleepCommand

    service = MagicMock()
    service.check_support.return_value = None
    service.is_busy.return_value = False
    reporter_factory = MagicMock()
    cmd = SleepCommand(service_factory=lambda: service, reporter_factory=reporter_factory)
    messenger = AsyncMock()
    with patch("backend.adapters.messenger.get_messenger", return_value=messenger):
        await cmd.execute("111", "abc", _session())
        service.start.assert_not_called()
        await cmd.execute("111", "1s", _session())
    service.start.assert_called_once()
    assert service.start.call_args.args[0] == 60


# ── İzin listesi — kapatma/yeniden başlatma asla ───────────────────

@pytest.mark.parametrize("argv", [
    ["systemctl", "suspend"],
    ["rtcwake", "-d", "rtc0", "-m", "no", "-s", "3600"],
    ["rtcwake", "-d", "rtc0", "-m", "disable"],
])
def test_allowlist_accepts_only_sleep_shapes(argv):
    assert is_allowed_sleep_argv(argv)


@pytest.mark.parametrize("argv", [
    ["systemctl", "poweroff"], ["systemctl", "reboot"], ["systemctl", "hibernate"],
    ["systemctl", "suspend", "--force"], ["shutdown", "-h", "now"], ["reboot"],
    ["rtcwake", "-d", "rtc0", "-m", "off", "-s", "60"], ["rtcwake", "-d", "rtc0", "-m", "disk", "-s", "60"],
    ["rtcwake", "-d", "rtc0", "-m", "mem", "-s", "60"], ["rtcwake", "-m", "no", "-s", "60"],
    ["rtcwake", "-d", "../x", "-m", "no", "-s", "60"], ["rtcwake", "-d", "rtc0", "-m", "no", "-s", "60;reboot"],
])
def test_allowlist_rejects_everything_else(argv):
    assert not is_allowed_sleep_argv(argv)


@pytest.mark.asyncio
async def test_allowlisted_runner_raises_and_never_calls_inner():
    inner = AsyncMock()
    with pytest.raises(PrivilegedCommandRejected):
        await AllowlistedPrivilegedRunner(inner).run(["systemctl", "reboot"], 10)
    inner.run.assert_not_called()


# ── RTC alarmı ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_rtc_arm_verifies_sysfs(tmp_path):
    (tmp_path / "rtc0").mkdir()
    wakealarm = tmp_path / "rtc0" / "wakealarm"
    wakealarm.write_text("")
    alarm = RtcWakeAlarm(FakeRunner(wakealarm), sysfs_root=tmp_path, now=lambda: NOW)
    assert await alarm.arm(600) == int(NOW) + 600


@pytest.mark.asyncio
@pytest.mark.parametrize("runner_kw,key", [
    ({"rtcwake_rc": 1}, "sleep.reason_rtcwake_failed"),
    ({"write_alarm": False}, "sleep.reason_alarm_missing"),
    ({"alarm_offset": 3600}, "sleep.reason_alarm_mismatch"),
])
async def test_rtc_arm_failures(tmp_path, runner_kw, key):
    (tmp_path / "rtc0").mkdir()
    wakealarm = tmp_path / "rtc0" / "wakealarm"
    wakealarm.write_text("")
    alarm = RtcWakeAlarm(FakeRunner(wakealarm, **runner_kw), sysfs_root=tmp_path, now=lambda: NOW)
    with pytest.raises(RtcAlarmError) as exc:
        await alarm.arm(600)
    assert exc.value.key == key


# ── Servis akışı ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_happy_path_order_planned_before_suspend_then_woke(tmp_path):
    service, runner, events, _ = _build(tmp_path)
    reporter = RecordingReporter(events)
    outcome = await service.run(60, reporter)

    assert outcome is SleepOutcome.WOKE
    assert events == ["arm", "planned", "suspend", "woke"]
    assert reporter.planned_args == {"minutes": 60, "wake_at_epoch": int(NOW) + 3600}
    assert reporter.woke_args["slept_seconds"] == pytest.approx(3600.0)
    assert service.is_busy() is False
    for argv in runner.calls:
        assert is_allowed_sleep_argv(argv)


@pytest.mark.asyncio
@pytest.mark.parametrize("runner_kw", [{"rtcwake_rc": 1}, {"write_alarm": False}, {"alarm_offset": -7200}])
async def test_alarm_failure_never_suspends(tmp_path, runner_kw):
    service, runner, events, _ = _build(tmp_path, **runner_kw)
    reporter = RecordingReporter(events)
    outcome = await service.run(60, reporter)

    assert outcome is SleepOutcome.ALARM_FAILED
    assert "suspend" not in events
    assert "planned" not in events
    assert reporter.failed_args and reporter.failed_args[0]["key"].startswith("sleep.reason_")
    assert ["systemctl", "suspend"] not in runner.calls


@pytest.mark.asyncio
async def test_unsupported_never_touches_rtc_or_suspend(tmp_path):
    service, runner, events, _ = _build(tmp_path)
    service._support = SleepSupportChecker(wakealarm_path=tmp_path / "nope", privilege_available=lambda: False,
                                           platform="linux", power_state_path=tmp_path / "missing")
    reporter = RecordingReporter(events)
    assert await service.run(60, reporter) is SleepOutcome.UNSUPPORTED
    assert runner.calls == []


@pytest.mark.asyncio
async def test_planned_message_failure_disarms_and_does_not_suspend(tmp_path):
    service, runner, events, wakealarm = _build(tmp_path)
    reporter = RecordingReporter(events, planned_raises=True)
    outcome = await service.run(60, reporter)

    assert outcome is SleepOutcome.NOTIFY_FAILED
    assert "suspend" not in events
    assert events[-1] == "disarm"
    assert wakealarm.read_text() == ""


@pytest.mark.asyncio
async def test_suspend_failure_disarms_alarm(tmp_path):
    service, runner, events, wakealarm = _build(tmp_path, suspend_rc=1)
    reporter = RecordingReporter(events)
    outcome = await service.run(30, reporter)

    assert outcome is SleepOutcome.SUSPEND_FAILED
    assert "disarm" in events
    assert reporter.failed_args[0]["key"] == "sleep.reason_suspend_failed"
    assert "woke" not in events


@pytest.mark.asyncio
async def test_suspend_accepted_but_no_sleep_reports_and_disarms(tmp_path):
    service, runner, events, _ = _build(tmp_path, slept_jump=None)
    reporter = RecordingReporter(events)
    outcome = await service.run(30, reporter)

    assert outcome is SleepOutcome.NOT_SUSPENDED
    assert events[-2:] == ["disarm", "failed"]
    assert reporter.failed_args[0]["key"] == "sleep.reason_not_suspended"


@pytest.mark.asyncio
async def test_second_run_while_busy_is_rejected(tmp_path):
    service, runner, events, _ = _build(tmp_path)
    service._busy = True
    reporter = RecordingReporter(events)
    assert await service.run(60, reporter) is SleepOutcome.BUSY
    assert runner.calls == []
    assert reporter.failed_args[0]["key"] == "sleep.reason_busy"


@pytest.mark.asyncio
async def test_early_wake_clears_pending_alarm(tmp_path):
    service, runner, events, wakealarm = _build(tmp_path, slept_jump=600.0)
    reporter = RecordingReporter(events)
    assert await service.run(60, reporter) is SleepOutcome.WOKE
    # Alarm hâlâ gelecekte (NOW+3600) → uyanınca temizlenir.
    assert events == ["arm", "planned", "suspend", "disarm", "woke"]
    assert reporter.woke_args["slept_seconds"] == pytest.approx(600.0)


# ── Destek kontrolü ────────────────────────────────────────────────

def test_support_checker_reasons(tmp_path):
    state = tmp_path / "state"
    state.write_text("freeze mem\n")
    wake = tmp_path / "wakealarm"
    wake.write_text("")

    def make(**kw):
        base = dict(wakealarm_path=wake, privilege_available=lambda: True, platform="linux",
                    power_state_path=state, in_container=lambda: False)
        base.update(kw)
        return SleepSupportChecker(**base).problem()

    assert make() is None
    assert make(platform="darwin").key == "sleep.reason_not_linux"
    assert make(in_container=lambda: True).key == "sleep.reason_container"
    assert make(power_state_path=tmp_path / "none").key == "sleep.reason_no_mem_sleep"
    assert make(wakealarm_path=tmp_path / "none").key == "sleep.reason_no_rtc"
    assert make(privilege_available=lambda: False).key == "sleep.reason_no_privilege"


# ── Reporter ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_woke_message_retries_until_network_is_back():
    from backend.guards.commands._sleep_reporter import MessengerSleepReporter

    send = AsyncMock(side_effect=[OSError("net down"), OSError("net down"), None])
    sleeps = AsyncMock()
    reporter = MessengerSleepReporter("111", "tr", send, sleep=sleeps, retry_delays=(1, 2, 3))
    await reporter.woke(slept_seconds=3599, planned_minutes=60)

    assert send.await_count == 3
    text = send.await_args.args[1]
    assert "Uyandım" in text
    assert "erken" not in text


@pytest.mark.asyncio
async def test_planned_message_failure_propagates():
    from backend.guards.commands._sleep_reporter import MessengerSleepReporter

    send = AsyncMock(side_effect=OSError("net down"))
    reporter = MessengerSleepReporter("111", "tr", send)
    with pytest.raises(OSError):
        await reporter.planned(minutes=60, wake_at_epoch=int(NOW))
    assert send.await_count == 1  # uyku öncesi mesaj için yeniden deneme yok


@pytest.mark.asyncio
async def test_failed_message_contains_reason():
    from backend.guards.commands._sleep_reporter import MessengerSleepReporter

    send = AsyncMock()
    reporter = MessengerSleepReporter("111", "tr", send)
    await reporter.failed(key="sleep.reason_rtcwake_failed", params={"rc": 1, "output": "write error"})
    text = send.await_args.args[1]
    assert "uyutulmadı" in text and "write error" in text


# ── Uyanma tespiti ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_wake_watcher_ignores_small_jumps_and_times_out():
    clock = FakeClock()

    async def tick(seconds):
        clock.mono += seconds
        clock.suspended += 0.5  # 5 sn altı sıçramalar uyku sayılmaz

    watcher = WakeWatcher(clock, sleep=tick, poll_seconds=1, min_jump_seconds=5)
    baseline = watcher.mark()
    clock.suspended += 1
    assert await watcher.wait_for_resume(baseline, grace_seconds=3) is None


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="CLOCK_BOOTTIME yalnız Linux'ta")
def test_linux_clock_reads_non_negative_suspended_time():
    from backend.features.system_sleep.wake_watch import LinuxSuspendClock

    clock = LinuxSuspendClock()
    assert clock.suspended_seconds() >= 0
    assert clock.monotonic() > 0


def test_preflight_hook_ignores_commands_without_method():
    from backend.guards.commands._preflight import PreflightResult, run_preflight

    class _Plain:
        pass

    assert run_preflight(None, "x", "tr").ok is True
    assert run_preflight(_Plain(), "x", "tr").ok is True
    assert run_preflight(MagicMock(), "x", "tr") == PreflightResult(ok=True)  # sahte nesne ön kontrol üretmez


@pytest.mark.asyncio
async def test_math_challenge_numbers_come_from_csprng():
    """S2245: soru sayıları `random` (Mersenne Twister — çıktılardan durum kestirilebilir) yerine
    `secrets` ile üretilir; yanıt iki iki basamaklı sayının toplamıdır."""
    from backend.routers import _text_router

    service = MagicMock()
    service.check_support.return_value = None
    service.is_busy.return_value = False
    session = _session()
    with _sleep_command_with(service), \
         patch.object(_text_router, "get_messenger", return_value=AsyncMock()), \
         patch.object(_text_router, "log_outbound"), \
         patch("random.randint", side_effect=AssertionError("random kullanılmamalı")):
        await _text_router._route_text("111", "/sleep 60", session)

    assert session.get("awaiting_math_challenge") is True
    assert 20 <= session.get("math_challenge_answer") <= 198
