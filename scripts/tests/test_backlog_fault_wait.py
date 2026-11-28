"""EXEC-NET-RESILIENCE-1 — Kısa bağlantı kopmasında backlog koşusu iptal olmaz, bekler.

Katmanlar:
  * Sınıflandırma — `FailureClassifier` koşu hatasının nedenini (beklenir / hemen iptal).
  * Politika — `FaultWaitPolicy` (saf).
  * Kapı — `FaultGate` (sahte yoklama + sahte saat; gerçek bekleme yok).
  * Runner bütünleşik — gerçek `BacklogExecutorAgent.run()`; Bridge, yoklama ve saat
    sahte. Eski yol (paralel = 1) + worktree modu (paralel > 1) + birleştirme fazı.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from backend.features.backlog_executor._failures import (
    FailureCause,
    FailureClassifier,
    FailureKind,
    FailureVerdict,
    RunAbort,
)
from backend.features.backlog_executor._fault_wait import (
    NO_FAULT_WAIT,
    FaultGate,
    FaultWaitConfig,
    FaultWaitPolicy,
    FaultWaitStatus,
    ProbeResult,
    WaitClock,
)
from backend.features.backlog_executor._failures import BridgeOutcome
from backend.features.backlog_executor._fault_probe import DEFAULT_UPSTREAM
from backend.features.backlog_executor.runner import BacklogExecutorAgent
from tests.test_backlog_executor_worktree import (
    _assert_clean,
    _assert_no_worktrees,
    _backlog,
    _commit_all,
    _exec_branches,
    _git,
    _make_repo,
    _write,
)

_RUNNER = "backend.features.backlog_executor.runner"
_PROJECT_ID = "proj"

_TRANSIENT = FailureVerdict(FailureKind.RUN, "Bridge HTTP 500", FailureCause.BRIDGE_ERROR)


@pytest.fixture(autouse=True)
def _reset_runtime_state():
    from backend.features.backlog_executor.runner import _RUN_LOCKS
    from backend.guards import runtime_state

    runtime_state._backlog_cancel_requested.clear()
    runtime_state._active_backlog_runs.clear()
    _RUN_LOCKS.clear()
    yield
    runtime_state._backlog_cancel_requested.clear()
    runtime_state._active_backlog_runs.clear()
    _RUN_LOCKS.clear()


# ─────────────────────────────────────────────────────────────────────────────
# Sahte saat + sahte yoklama
# ─────────────────────────────────────────────────────────────────────────────

class FakeClock:
    """Uyku anında döner, saati ilerletir — testler gerçek beklemez."""

    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []
        self.on_sleep = None

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds
        if self.on_sleep is not None:
            self.on_sleep(self)
        await asyncio.sleep(0)

    def wait_clock(self) -> WaitClock:
        return WaitClock(now=self.now, sleep=self.sleep)


class FakeProbe:
    """Sırayla verilen sonuçları döndürür; liste bitince son sonucu yineler."""

    def __init__(self, results: list[bool], clock: FakeClock | None = None) -> None:
        self._results = list(results)
        self._clock = clock
        self.calls = 0
        self.times: list[float] = []
        self.first_call = asyncio.Event()

    async def check(self) -> ProbeResult:
        self.calls += 1
        self.times.append(self._clock.t if self._clock else 0.0)
        self.first_call.set()
        ok = self._results.pop(0) if len(self._results) > 1 else self._results[0]
        return ProbeResult(ok, "bağlantı var" if ok else "api.anthropic.com erişilemiyor: TimeoutError")


class _Reporter:
    def __init__(self) -> None:
        self.events: list[tuple[str, FaultWaitStatus]] = []

    async def waiting(self, status):
        self.events.append(("waiting", status))

    async def still_waiting(self, status):
        self.events.append(("still", status))

    async def finished(self, status):
        self.events.append(("finished", status))

    def names(self) -> list[str]:
        return [name for name, _ in self.events]


# ═════════════════════════════════════════════════════════════════════════════
# Sınıflandırma: beklenir mi, hemen iptal mi?
# ═════════════════════════════════════════════════════════════════════════════

class TestClassification:
    def _cls(self) -> FailureClassifier:
        return FailureClassifier()

    @pytest.mark.parametrize(("status", "detail"), [
        (500, ""),
        (500, "API Error: Connection error."),
        (500, "CLI çıkış kodu 1: fetch failed"),
        (502, "empty_cli_response"),
        (503, ""),
        (429, "bridge_capacity_full"),
        (408, ""),
    ])
    def test_undistinguished_bridge_errors_are_transient(self, status, detail):
        verdict = self._cls().classify_http_status(status, detail)
        assert verdict.aborts_run and verdict.transient
        assert verdict.reason == f"Bridge HTTP {status}"       # gerekçe metni değişmedi

    @pytest.mark.parametrize(("status", "detail", "cause"), [
        (401, "Unauthorized", FailureCause.AUTH),
        (402, "", FailureCause.AUTH),
        (403, "", FailureCause.AUTH),
        (500, 'API Error: 401 {"type":"error","error":{"type":"authentication_error"}}', FailureCause.AUTH),
        (500, "CLI çıkış kodu 1: Invalid API key · Please run /login", FailureCause.AUTH),
        (500, "OAuth token has expired", FailureCause.AUTH),
        (500, "Claude AI usage limit reached|1760000000", FailureCause.QUOTA),
        (500, "API Error: Your credit balance is too low", FailureCause.QUOTA),
        (500, "Zaman aşımı (10800000ms)", FailureCause.TIMEOUT),
        (500, "İzin zaman aşımı — araç otomatik reddedildi", FailureCause.TIMEOUT),
    ])
    def test_auth_quota_and_timeout_are_not_waited(self, status, detail, cause):
        verdict = self._cls().classify_http_status(status, detail)
        assert verdict.aborts_run and not verdict.transient
        assert verdict.cause is cause

    def test_unreachable_bridge_is_transient(self):
        verdict = self._cls().classify_exception(httpx.ConnectError("refused"))
        assert verdict.transient and verdict.cause is FailureCause.UNREACHABLE

    def test_limit_message_is_quota_and_not_waited(self):
        verdict = self._cls().classify_limit_message()
        assert verdict.aborts_run and not verdict.transient and verdict.cause is FailureCause.QUOTA

    def test_item_failures_are_never_transient(self):
        assert not self._cls().classify_http_status(400).transient
        assert not self._cls().classify_exception(httpx.ReadTimeout("slow")).transient

    def test_unspecified_run_failure_keeps_old_behaviour(self):
        """Nedeni verilmeden kurulan koşu hatası beklenmez (eski davranış)."""
        assert not FailureVerdict(FailureKind.RUN, "bilinmeyen").transient


# ═════════════════════════════════════════════════════════════════════════════
# Politika (saf)
# ═════════════════════════════════════════════════════════════════════════════

class TestPolicy:
    def _policy(self, budget: float = 900.0) -> FaultWaitPolicy:
        return FaultWaitPolicy(FaultWaitConfig(budget_seconds=budget))

    def _on(self, verdict=_TRANSIENT, *, budget=900.0, waits_done=0, waited=0.0, item_faults=1,
            waiting=False):
        return self._policy(budget).on_fault(
            verdict, waits_done=waits_done, waited_seconds=waited, item_faults=item_faults,
            waiting=waiting,
        )

    def test_application_default_is_fifteen_minutes(self):
        from backend.config import Settings

        assert Settings.model_fields["backlog_fault_wait_seconds"].default == 900

    def test_settings_without_the_field_disable_waiting(self):
        for settings in (SimpleNamespace(), MagicMock()):
            assert not FaultWaitConfig.from_settings(settings).enabled
        for bad in (None, "900", -5, True, 0):
            assert not FaultWaitConfig.from_settings(
                SimpleNamespace(backlog_fault_wait_seconds=bad),
            ).enabled
        cfg = FaultWaitConfig.from_settings(SimpleNamespace(backlog_fault_wait_seconds=900))
        assert cfg.enabled and cfg.budget_seconds == 900 and cfg.max_waits == 5
        assert cfg.max_repeat_faults == 2

    def test_transient_fault_waits(self):
        decision = self._on()
        assert decision.wait and decision.reason == ""

    def test_setting_zero_keeps_old_behaviour(self):
        """Ayar 0 → geçici hata da hemen iptal; gerekçeye ek yok (eski metin)."""
        decision = self._on(budget=0)
        assert not decision.wait and decision.reason == ""

    @pytest.mark.parametrize("cause", [
        FailureCause.AUTH, FailureCause.QUOTA, FailureCause.TIMEOUT, FailureCause.UNSPECIFIED,
    ])
    def test_non_transient_causes_abort_immediately(self, cause):
        decision = self._on(FailureVerdict(FailureKind.RUN, "Bridge HTTP 401", cause))
        assert not decision.wait and decision.reason == ""

    def test_budget_exhausted_aborts(self):
        assert self._on(waited=899.0).wait
        decision = self._on(waited=900.0)
        assert not decision.wait and "bekleme bütçesi (15 dk) doldu" in decision.reason

    def test_wait_count_cap_aborts(self):
        assert self._on(waits_done=4).wait
        decision = self._on(waits_done=5)
        assert not decision.wait and "5 kez beklendi" in decision.reason

    def test_same_item_failing_again_and_again_aborts(self):
        """İlk hata + bağlantı döndükten sonra 2 hata daha → sorun bağlantı değil."""
        assert self._on(item_faults=1).wait
        assert self._on(item_faults=2).wait
        decision = self._on(item_faults=3)
        assert not decision.wait and "sorun bağlantı değil" in decision.reason

    def test_fault_during_a_wait_joins_it_without_new_budget_checks(self):
        assert self._on(waiting=True, waits_done=5, waited=5000.0).wait
        assert not self._on(waiting=True, item_faults=3).wait      # madde tavanı yine geçerli

    def test_probe_delay_grows_and_respects_the_budget(self):
        policy = self._policy(900.0)
        assert policy.next_delay(1, 0.0) == 30.0
        assert policy.next_delay(2, 30.0) == 45.0
        assert policy.next_delay(3, 75.0) == 60.0                  # tavan 60 sn
        assert policy.next_delay(9, 880.0) == 20.0                 # bütçenin kalanı
        assert policy.next_delay(9, 900.0) is None


# ═════════════════════════════════════════════════════════════════════════════
# Kapı — sahte yoklama + sahte saat
# ═════════════════════════════════════════════════════════════════════════════

def _gate(probe_results: list[bool], *, budget: float = 900.0, cancel=lambda: False):
    clock = FakeClock()
    probe = FakeProbe(probe_results, clock)
    reporter = _Reporter()
    abort = RunAbort()
    gate = FaultGate(
        policy=FaultWaitPolicy(FaultWaitConfig(budget_seconds=budget)),
        probe=probe, abort=abort, cancel_requested=cancel, reporter=reporter,
        clock=clock.wait_clock(),
    )
    return SimpleNamespace(gate=gate, clock=clock, probe=probe, reporter=reporter, abort=abort)


class TestGate:
    async def test_waits_until_the_probe_passes_then_retries(self):
        env = _gate([False, False, True])

        assert await env.gate.should_retry(_TRANSIENT, "A-1") is True

        assert env.probe.calls == 3
        assert env.clock.t == 75.0                                  # 30 + 45 sn
        assert not env.abort.triggered
        assert env.reporter.names() == ["waiting", "still", "finished"]
        first, last = env.reporter.events[0][1], env.reporter.events[-1][1]
        assert first.waiting and first.reason == "Bridge HTTP 500" and first.subjects == ("A-1",)
        assert first.remaining_seconds == 900.0
        assert not last.waiting and last.outcome == "resumed" and last.episode_seconds == 75.0
        assert last.waits == 1 and last.subjects == ("A-1",)

    async def test_immediate_recovery_is_silent(self):
        """İlk yoklama geçerse beklenmez, mesaj gitmez — madde hemen yeniden denenir."""
        env = _gate([True])
        assert await env.gate.should_retry(_TRANSIENT, "A-1") is True
        assert env.clock.sleeps == [] and env.reporter.events == []

    async def test_budget_exhausted_aborts_the_run_with_a_telling_reason(self):
        env = _gate([False])

        assert await env.gate.should_retry(_TRANSIENT, "A-1") is False

        assert env.clock.t == 900.0
        assert env.abort.triggered
        assert env.abort.reason.startswith("Bridge HTTP 500 — bağlantı 15 dk içinde dönmedi")
        assert env.reporter.events[-1][1].outcome == "gave_up"

    async def test_simultaneous_faults_share_one_wait(self):
        env = _gate([False, True])

        results = await asyncio.gather(
            env.gate.should_retry(_TRANSIENT, "A-1"),
            env.gate.should_retry(_TRANSIENT, "B-2"),
            env.gate.should_retry(_TRANSIENT, "C-3"),
        )

        assert results == [True, True, True]
        assert env.probe.calls == 2                                 # tek bekleme, tek yoklama döngüsü
        finished = env.reporter.events[-1][1]
        assert finished.waits == 1 and finished.subjects == ("A-1", "B-2", "C-3")

    async def test_gate_blocks_new_work_while_waiting(self):
        env = _gate([False, True])
        order: list[str] = []

        async def newcomer():
            await env.probe.first_call.wait()      # kapı kapandıktan sonra gel
            await env.gate.wait_until_open()
            order.append(f"yeni madde t={env.clock.t:.0f}")

        async def faulted():
            await env.gate.should_retry(_TRANSIENT, "A-1")
            order.append(f"yeniden deneme t={env.clock.t:.0f}")

        await asyncio.gather(newcomer(), faulted())

        assert sorted(order) == ["yeni madde t=30", "yeniden deneme t=30"]

    async def test_open_gate_does_not_block(self):
        env = _gate([True])
        await asyncio.wait_for(env.gate.wait_until_open(), timeout=1)

    async def test_same_item_gives_up_after_two_more_faults(self):
        env = _gate([True])
        assert await env.gate.should_retry(_TRANSIENT, "A-1") is True
        assert await env.gate.should_retry(_TRANSIENT, "A-1") is True
        assert await env.gate.should_retry(_TRANSIENT, "A-1") is False
        assert "sorun bağlantı değil" in env.abort.reason
        assert await env.gate.should_retry(_TRANSIENT, "B-2") is False      # koşu iptal edildi

    async def test_wait_count_cap(self):
        """Koşuda 5 kez gerçekten beklendiyse 6. hata beklenmez."""
        env = _gate([False, True] * 5 + [True])
        for n in range(5):
            assert await env.gate.should_retry(_TRANSIENT, f"A-{n}") is True
        assert env.clock.t == 150.0                                 # 5 × 30 sn
        assert await env.gate.should_retry(_TRANSIENT, "A-9") is False
        assert "5 kez beklendi" in env.abort.reason

    async def test_late_faults_after_recovery_do_not_use_up_the_wait_count(self):
        """Bağlantı döndükten sonra düşen gecikmiş hatalar (ilk yoklama geçer) bekleme
        hakkını tüketmez — yalnız maddenin kendi tekrar tavanına sayılır."""
        env = _gate([True])
        for n in range(12):
            assert await env.gate.should_retry(_TRANSIENT, f"A-{n}") is True
        assert not env.abort.triggered and env.clock.t == 0.0

    async def test_cancel_during_wait_stops_within_a_poll(self):
        cancelled = {"flag": False}
        env = _gate([False], cancel=lambda: cancelled["flag"])
        env.clock.on_sleep = lambda clock: cancelled.__setitem__("flag", clock.t >= 3)

        assert await env.gate.should_retry(_TRANSIENT, "A-1") is False

        assert env.clock.t == 3.0                                   # 30 sn'lik uykuyu beklemedi
        assert env.abort.reason == "kullanıcı iptal etti (bağlantı beklenirken)"
        assert env.reporter.events[-1][1].outcome == "cancelled"

    async def test_fatal_failure_from_another_item_ends_the_wait(self):
        env = _gate([False])
        env.clock.on_sleep = lambda clock: clock.t >= 2 and env.abort.trigger("Bridge HTTP 401")

        assert await env.gate.should_retry(_TRANSIENT, "A-1") is False
        assert env.abort.reason == "Bridge HTTP 401" and env.clock.t == 2.0

    async def test_non_transient_and_item_failures_are_not_waited(self):
        env = _gate([True])
        auth = FailureVerdict(FailureKind.RUN, "Bridge HTTP 401", FailureCause.AUTH)
        item = FailureVerdict(FailureKind.ITEM, "STATUS: failed")
        assert await env.gate.should_retry(auth, "A-1") is False
        assert await env.gate.should_retry(item, "A-1") is False
        assert await env.gate.should_retry(None, "A-1") is False
        assert env.probe.calls == 0 and not env.abort.triggered     # iptali çağıran yapar (eski yol)

    async def test_probe_exception_counts_as_no_connection(self):
        env = _gate([True])
        calls = {"n": 0}

        async def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("dns")
            return ProbeResult(True, "bağlantı var")

        env.probe.check = flaky
        assert await env.gate.should_retry(_TRANSIENT, "A-1") is True
        assert calls["n"] == 2 and env.clock.t == 30.0

    async def test_reporter_failure_does_not_break_the_wait(self):
        env = _gate([False, True])
        env.gate._reporter = SimpleNamespace(
            waiting=AsyncMock(side_effect=RuntimeError("telegram yok")),
            still_waiting=AsyncMock(), finished=AsyncMock(side_effect=RuntimeError("telegram yok")),
        )
        assert await env.gate.should_retry(_TRANSIENT, "A-1") is True
        await asyncio.wait_for(env.gate.wait_until_open(), timeout=1)

    async def test_guard_retries_and_runs_the_cleanup_between_attempts(self):
        env = _gate([True])
        attempts: list[str] = []
        outcomes = [BridgeOutcome.failed(_TRANSIENT), BridgeOutcome(answer="tamam", status_ok=True)]

        async def attempt():
            attempts.append("deneme")
            return outcomes.pop(0)

        async def cleanup():
            attempts.append("temizlik")

        outcome = await env.gate.guard("MERGE-x", attempt, before_retry=cleanup)
        assert outcome.ok and attempts == ["deneme", "temizlik", "deneme"]

    async def test_no_fault_wait_is_a_transparent_null_object(self):
        calls = 0

        async def attempt():
            nonlocal calls
            calls += 1
            return BridgeOutcome.failed(_TRANSIENT)

        await NO_FAULT_WAIT.wait_until_open()
        assert await NO_FAULT_WAIT.should_retry(_TRANSIENT, "A-1") is False
        outcome = await NO_FAULT_WAIT.guard("A-1", attempt)
        assert not outcome.ok and calls == 1


# ═════════════════════════════════════════════════════════════════════════════
# Yoklama adaptörü
# ═════════════════════════════════════════════════════════════════════════════

class TestProbeAdapter:
    def _client(self, *, status: int | None = 200, exc: Exception | None = None):
        client = AsyncMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.get = AsyncMock(side_effect=exc) if exc else AsyncMock(return_value=MagicMock(status_code=status))
        return client

    async def test_passes_when_bridge_and_upstream_answer(self):
        from backend.features.backlog_executor import _fault_probe

        writer = MagicMock()
        writer.wait_closed = AsyncMock()
        client = self._client()
        with patch.object(_fault_probe.httpx, "AsyncClient", return_value=client), \
             patch.object(_fault_probe.asyncio, "open_connection",
                          new=AsyncMock(return_value=(MagicMock(), writer))) as connect:
            result = await _fault_probe.BridgeAndUpstreamProbe("http://bridge.test/").check()

        assert result.ok
        client.get.assert_awaited_once_with("http://bridge.test/health")
        args, kwargs = connect.await_args
        assert args == ("api.anthropic.com", 443) and kwargs["server_hostname"] == "api.anthropic.com"
        writer.close.assert_called_once()                          # yalnız el sıkışması, istek yok

    async def test_fails_when_upstream_is_unreachable(self):
        from backend.features.backlog_executor import _fault_probe

        with patch.object(_fault_probe.httpx, "AsyncClient", return_value=self._client()), \
             patch.object(_fault_probe.asyncio, "open_connection",
                          new=AsyncMock(side_effect=OSError("network unreachable"))):
            result = await _fault_probe.BridgeAndUpstreamProbe("http://bridge.test").check()

        assert not result.ok and "api.anthropic.com erişilemiyor" in result.detail

    async def test_fails_when_bridge_is_down_without_touching_upstream(self):
        from backend.features.backlog_executor import _fault_probe

        client = self._client(exc=httpx.ConnectError("refused"))
        with patch.object(_fault_probe.httpx, "AsyncClient", return_value=client), \
             patch.object(_fault_probe.asyncio, "open_connection", new=AsyncMock()) as connect:
            result = await _fault_probe.BridgeAndUpstreamProbe("http://bridge.test").check()

        assert not result.ok and "Bridge sağlık ucu" in result.detail
        connect.assert_not_awaited()


# ═════════════════════════════════════════════════════════════════════════════
# Runner bütünleşik
# ═════════════════════════════════════════════════════════════════════════════

_OK = "Madde tamamlandı: ilgili dosyalar güncellendi ve testler geçti.\nSTATUS: ok"


class StatusBridge:
    """Sahte Bridge: handler her çağrı için (HTTP kodu, gövde) döndürür."""

    def __init__(self, handler, clock: FakeClock) -> None:
        self.handler = handler
        self.clock = clock
        self.calls: list[tuple[str, float]] = []        # (oturum, sahte saat)

    def client(self, *_args, **_kwargs):
        bridge = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def post(self, url, json=None, headers=None):
                subject = json["session_id"].removeprefix("executor_")
                bridge.calls.append((subject, bridge.clock.t))
                attempt = sum(1 for s, _ in bridge.calls if s == subject)
                status, payload = await bridge.handler(subject, attempt, json)
                resp = MagicMock()
                resp.status_code = status
                resp.json.return_value = payload
                return resp

        return _Client()

    def subjects(self) -> list[str]:
        return [s for s, _ in self.calls]

    def count(self, subject: str) -> int:
        return self.subjects().count(subject)



def _rooted(settings: SimpleNamespace, root: Path) -> SimpleNamespace:
    """EXEC-BRIDGE-ROOTS-1: proje kökü Bridge'in izinli kökü değilse koşu başlamaz — testin
    kendi `projects_dir`'i yoksa projenin üst dizini kök olur."""
    if not getattr(settings, "projects_dir", ""):
        settings.projects_dir = str(Path(root).parent)
    return settings

def _settings(**over) -> SimpleNamespace:
    base = dict(
        claude_bridge_url="http://bridge.test",
        api_key=MagicMock(get_secret_value=MagicMock(return_value="k")),
        backlog_fault_wait_seconds=900,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _lifecycle() -> MagicMock:
    lifecycle = MagicMock()
    lifecycle.start_run = AsyncMock(side_effect=[f"agent-run-{n}" for n in range(1, 20)])
    lifecycle.mark_running = AsyncMock()
    lifecycle.mark_completed = AsyncMock()
    lifecycle.mark_failed = AsyncMock()
    lifecycle.mark_cancelled = AsyncMock()  # EXEC-RUN-CANCELLED-1
    return lifecycle


async def _run(root: Path, progress_file: Path, bridge: StatusBridge, probe: FakeProbe,
               *, settings=None, lifecycle=None, **kw):
    project = {"path": str(root), "id": _PROJECT_ID, "name": "Demo Proje"}
    lifecycle = lifecycle or _lifecycle()
    builder = MagicMock(return_value=probe)
    with patch(f"{_RUNNER}.project_get", new=AsyncMock(return_value=project)), \
         patch(f"{_RUNNER}.AgentLifecycleManager", return_value=lifecycle), \
         patch(f"{_RUNNER}.get_settings", return_value=_rooted(settings or _settings(), root)), \
         patch(f"{_RUNNER}._progress_file_path", return_value=progress_file), \
         patch(f"{_RUNNER}.httpx.AsyncClient", side_effect=bridge.client), \
         patch(f"{_RUNNER}.build_connectivity_probe", builder), \
         patch(f"{_RUNNER}.WaitClock", return_value=bridge.clock.wait_clock()):
        result = await BacklogExecutorAgent().run(_PROJECT_ID, **kw)
    return SimpleNamespace(result=result, lifecycle=lifecycle, probe_builder=builder)


def _sent(messenger) -> list[str]:
    return [call.args[1] for call in messenger.send_text.await_args_list]


@pytest.fixture
def legacy(tmp_path):
    root = tmp_path / "proje"
    root.mkdir()
    return SimpleNamespace(root=root, backlog=root / "BACKLOG.md", progress=tmp_path / "progress.json")


class TestRunnerLegacy:
    """Eski yol (paralel = 1): madde bağlantı dönünce aynı checkout'ta yeniden denenir."""

    async def test_transient_500_waits_and_resumes(self, legacy, _no_real_messenger_sends):
        legacy.backlog.write_text("- [ ] SEC-001 Bir\n- [ ] SEC-002 İki\n", encoding="utf-8")
        clock = FakeClock()
        probe = FakeProbe([False, False, True], clock)

        async def handler(subject, attempt, _body):
            if subject == "SEC-001" and attempt == 1:
                return 500, {"error": "API Error: Connection error."}
            return 200, {"answer": _OK}

        bridge = StatusBridge(handler, clock)
        out = await _run(legacy.root, legacy.progress, bridge, probe, parallel=1)

        # EXEC-ENGINE-PROBE-1: yoklama hedefi koşunun motorundan; varsayılan motorda değişmedi.
        assert out.probe_builder.call_args.kwargs["upstream"]() == DEFAULT_UPSTREAM
        assert bridge.calls == [("SEC-001", 0.0), ("SEC-001", 75.0), ("SEC-002", 75.0)]
        assert (out.result["completed"], out.result["failed"], out.result["skipped"]) == (2, 0, 0)
        text = legacy.backlog.read_text(encoding="utf-8")
        assert "- [x] SEC-001" in text and "- [x] SEC-002" in text
        assert "başarısız)" not in text                          # deneme sayacı artmadı
        out.lifecycle.mark_completed.assert_awaited_once()
        out.lifecycle.mark_failed.assert_not_awaited()

        progress = json.loads(legacy.progress.read_text(encoding="utf-8"))
        assert progress["status"] == "completed"
        assert progress["fault_wait"] == {
            "waiting": False, "reason": "Bridge HTTP 500", "waits": 1, "waited_seconds": 75,
            "budget_seconds": 900, "items": ["SEC-001"], "outcome": "resumed",
            "detail": "bağlantı var",
        }

        sent = _sent(_no_real_messenger_sends)
        lost = [m for m in sent if "Bağlantı koptu — koşu bekliyor" in m]
        back = [m for m in sent if "Bağlantı döndü" in m]
        assert len(lost) == 1 and "(en çok 15 dk)" in lost[0] and "SEC-001" in lost[0]
        assert "Demo Proje" in lost[0] and "Bridge HTTP 500" in lost[0]
        assert len(back) == 1 and "1 madde yeniden kuyruğa alındı, sürüyor" in back[0]
        assert sent.index(lost[0]) < sent.index(back[0])
        assert "Backlog Executor Tamamlandı" in sent[-1]

    async def test_probe_never_passes_ends_as_fault_like_today(self, legacy, _no_real_messenger_sends):
        """Yoklama hiç geçmez → bütçe dolunca bugünkü gibi altyapı iptali; zincir sürmez."""
        legacy.backlog.write_text("- [ ] SEC-001 Bir\n- [ ] SEC-002 İki\n", encoding="utf-8")
        clock = FakeClock()
        probe = FakeProbe([False], clock)

        async def handler(_subject, _attempt, _body):
            return 500, {"error": "API Error: Connection error."}

        bridge = StatusBridge(handler, clock)
        out = await _run(
            legacy.root, legacy.progress, bridge, probe,
            settings=_settings(backlog_auto_continue_max=3), parallel=1,
        )

        assert bridge.subjects() == ["SEC-001"]                  # tek çağrı; SEC-002 hiç denenmedi
        assert clock.t == 900.0                                  # bütçe kadar beklendi, fazlası değil
        assert (out.result["completed"], out.result["failed"], out.result["skipped"]) == (0, 0, 2)
        text = legacy.backlog.read_text(encoding="utf-8")
        assert text.count("- [ ] ") == 2 and "başarısız)" not in text and "- [!]" not in text

        error = out.lifecycle.mark_failed.await_args.kwargs["error_msg"]
        assert error.startswith("aborted (Bridge HTTP 500 — bağlantı 15 dk içinde dönmedi")
        assert "completed=0 failed=0 skipped=2 total=2" in error
        progress = json.loads(legacy.progress.read_text(encoding="utf-8"))
        assert progress["status"] == "failed" and "bağlantı 15 dk içinde dönmedi" in progress["error"]
        assert progress["fault_wait"]["outcome"] == "gave_up" and not progress["fault_wait"]["waiting"]

        # Zincir kuralı değişmedi: arızayla biten koşudan sonra devam yok.
        assert out.lifecycle.start_run.await_count == 1
        assert out.result["chain"]["stop"] == "fault"
        sent = _sent(_no_real_messenger_sends)
        assert any("Backlog Executor Altyapı Hatasıyla Durdu" in m and "bağlantı 15 dk içinde dönmedi" in m for m in sent)
        assert not any("Bağlantı döndü" in m for m in sent)

    async def test_cancel_during_wait_stops_immediately(self, legacy):
        from backend.guards.runtime_state import request_backlog_cancel

        legacy.backlog.write_text("- [ ] SEC-001 Bir\n- [ ] SEC-002 İki\n", encoding="utf-8")
        clock = FakeClock()
        clock.on_sleep = lambda c: c.t >= 2 and request_backlog_cancel(_PROJECT_ID)
        probe = FakeProbe([False], clock)

        async def handler(_subject, _attempt, _body):
            return 500, {"error": "API Error: Connection error."}

        bridge = StatusBridge(handler, clock)
        out = await _run(
            legacy.root, legacy.progress, bridge, probe,
            settings=_settings(backlog_auto_continue_max=3), parallel=1,
        )

        assert clock.t == 2.0 and probe.calls == 1               # 30 sn'lik uyku yarıda kesildi
        assert bridge.subjects() == ["SEC-001"]
        assert out.result["completed"] == 0 and out.result["skipped"] == 2
        text = legacy.backlog.read_text(encoding="utf-8")
        assert text.count("- [ ] ") == 2 and "başarısız)" not in text
        # EXEC-RUN-CANCELLED-1: bekleme sırasında durdurma kullanıcının işi — tur 'cancelled' kapanır, 'failed' değil.
        out.lifecycle.mark_failed.assert_not_awaited()
        assert "cancelled by user" in out.lifecycle.mark_cancelled.await_args.kwargs["output"]
        assert json.loads(legacy.progress.read_text(encoding="utf-8"))["status"] == "cancelled"
        assert out.result["chain"]["stop"] == "cancelled"
        assert out.lifecycle.start_run.await_count == 1

    async def test_same_item_keeps_failing_after_connection_is_back(self, legacy):
        """Yoklama geçiyor ama madde yine 500 alıyor → 2 ek denemeden sonra iptal."""
        legacy.backlog.write_text("- [ ] SEC-001 Bir\n", encoding="utf-8")
        clock = FakeClock()
        probe = FakeProbe([True], clock)

        async def handler(_subject, _attempt, _body):
            return 500, {"error": "CLI çıkış kodu 1: beklenmedik hata"}

        bridge = StatusBridge(handler, clock)
        out = await _run(legacy.root, legacy.progress, bridge, probe, parallel=1)

        assert bridge.count("SEC-001") == 3 and clock.t == 0.0
        assert "sorun bağlantı değil" in out.lifecycle.mark_failed.await_args.kwargs["error_msg"]
        text = legacy.backlog.read_text(encoding="utf-8")
        assert "- [ ] SEC-001" in text and "başarısız)" not in text

    @pytest.mark.parametrize(("status", "payload"), [
        (401, {"error": "Unauthorized"}),
        (500, {"error": 'API Error: 401 {"error":{"type":"authentication_error"}}'}),
        (500, {"error": "Claude AI usage limit reached|1760000000"}),
        (500, {"error": "Zaman aşımı (10800000ms)"}),
    ])
    async def test_auth_quota_and_timeout_abort_immediately(self, legacy, status, payload):
        legacy.backlog.write_text("- [ ] SEC-001 Bir\n- [ ] SEC-002 İki\n", encoding="utf-8")
        clock = FakeClock()
        probe = FakeProbe([True], clock)

        async def handler(_subject, _attempt, _body):
            return status, payload

        bridge = StatusBridge(handler, clock)
        out = await _run(legacy.root, legacy.progress, bridge, probe, parallel=1)

        assert bridge.subjects() == ["SEC-001"] and probe.calls == 0 and clock.sleeps == []
        assert out.result["skipped"] == 2
        error = out.lifecycle.mark_failed.await_args.kwargs["error_msg"]
        assert error.startswith(f"aborted (Bridge HTTP {status}) — ")     # gerekçe eski metin
        assert "fault_wait" not in json.loads(legacy.progress.read_text(encoding="utf-8"))

    async def test_quota_answer_aborts_immediately(self, legacy):
        """HTTP 200 + kota duyurusu (EXEC-LIMIT-GUARD-1) da beklenmez."""
        legacy.backlog.write_text("- [ ] SEC-001 Bir\n", encoding="utf-8")
        clock = FakeClock()
        probe = FakeProbe([True], clock)

        async def handler(_subject, _attempt, _body):
            return 200, {"answer": "You've reached your usage limit. Your limit will reset at 5am."}

        bridge = StatusBridge(handler, clock)
        out = await _run(legacy.root, legacy.progress, bridge, probe, parallel=1)

        assert bridge.count("SEC-001") == 1 and probe.calls == 0
        assert "kota/limit" in out.lifecycle.mark_failed.await_args.kwargs["error_msg"]

    async def test_setting_zero_keeps_immediate_abort(self, legacy, _no_real_messenger_sends):
        """BACKLOG_FAULT_WAIT_SECONDS=0 → 500 koşuyu hemen iptal eder; yoklama kurulmaz."""
        legacy.backlog.write_text("- [ ] SEC-001 Bir\n- [ ] SEC-002 İki\n", encoding="utf-8")
        clock = FakeClock()
        probe = FakeProbe([True], clock)

        async def handler(_subject, _attempt, _body):
            return 500, {"error": "API Error: Connection error."}

        bridge = StatusBridge(handler, clock)
        out = await _run(
            legacy.root, legacy.progress, bridge, probe,
            settings=_settings(backlog_fault_wait_seconds=0), parallel=1,
        )

        out.probe_builder.assert_not_called()
        assert bridge.subjects() == ["SEC-001"] and probe.calls == 0
        assert out.result["skipped"] == 2
        error = out.lifecycle.mark_failed.await_args.kwargs["error_msg"]
        assert error.startswith("aborted (Bridge HTTP 500) — ")
        assert not any("Bağlantı koptu" in m for m in _sent(_no_real_messenger_sends))

    async def test_unreachable_bridge_waits_too(self, legacy):
        legacy.backlog.write_text("- [ ] SEC-001 Bir\n", encoding="utf-8")
        clock = FakeClock()
        probe = FakeProbe([False, True], clock)
        attempts = {"n": 0}

        async def handler(_subject, _attempt, _body):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise httpx.ConnectError("bridge kapalı")
            return 200, {"answer": _OK}

        bridge = StatusBridge(handler, clock)
        out = await _run(legacy.root, legacy.progress, bridge, probe, parallel=1)

        assert out.result["completed"] == 1 and clock.t == 30.0
        assert "başarısız)" not in legacy.backlog.read_text(encoding="utf-8")


# ─────────────────────────────────────────────────────────────────────────────
# Worktree modu (paralel > 1)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def wt(tmp_path):
    projects = Path(os.path.realpath(tmp_path)) / "projects"
    projects.mkdir()
    settings = _settings(projects_dir=str(projects), backlog_worktree_enabled=True)
    return SimpleNamespace(
        projects=projects, settings=settings, progress=tmp_path / "progress.json",
    )


def _edit_and_commit(body: dict, files: dict[str, str], message: str) -> None:
    worktree = Path(body["project_path"])
    for rel, content in files.items():
        _write(worktree / rel, content)
    _commit_all(worktree, message)


class TestRunnerWorktree:
    async def test_three_items_fail_together_then_all_complete(self, wt, _no_real_messenger_sends):
        """Olayın yeniden canlandırması: üç madde aynı anda 500 alır, yoklama iki tur
        düşer, sonra geçer → koşu sürer, üçü de tamamlanır, sayaçlar artmaz. O sırada
        sorunsuz çalışan madde dokunulmadan biter; sıradaki madde bekleme bitmeden
        dağıtılmaz."""
        repo = _make_repo(wt.projects, "".join(f"- [ ] [{i}] iş\n" for i in ("A-1", "B-2", "C-3", "D-4", "E-5")))
        clock = FakeClock()
        gates: list[FaultGate] = []

        class GatheringProbe(FakeProbe):
            """Üç madde kapıda toplanmadan ve sorunsuz çalışan D-4 bitmeden geçmez; D-4
            bittikten sonra da bir süre düşmeye devam eder ki boşalan işçi (kapı olmasaydı)
            sıradaki maddeyi beklerken almaya fırsat bulsun. (Sahte saat beklemeyi anında
            bitirir; her yoklama git alt süreçlerine biraz gerçek zaman tanır.)"""

            settle = 0

            async def check(self) -> ProbeResult:
                self.calls += 1
                self.first_call.set()
                gathered = bool(gates) and len(gates[0]._subjects) >= 3
                if gathered and "- [x] [D-4]" in _backlog(repo):
                    self.settle += 1
                ok = self.settle > 60
                if not ok:
                    await asyncio.sleep(0.005)
                return ProbeResult(ok, "bağlantı var" if ok else "api.anthropic.com erişilemiyor")

        probe = GatheringProbe([False], clock)
        together = asyncio.Barrier(3)

        def capture_gate(**kwargs) -> FaultGate:
            gates.append(FaultGate(**kwargs))
            return gates[-1]

        async def handler(subject, attempt, body):
            if subject in ("A-1", "B-2", "C-3") and attempt == 1:
                _edit_and_commit(body, {f"yarim-{subject}.txt": "yarım iş\n"}, f"wip: {subject}")
                await together.wait()                       # üçü aynı anda düşer
                return 500, {"error": "API Error: Connection error."}
            if subject == "D-4":
                await probe.first_call.wait()               # bekleme başladıktan sonra biter
            _edit_and_commit(body, {f"{subject}.txt": f"{subject}\n"}, f"feat: {subject}")
            await asyncio.sleep(0)
            return 200, {"answer": f"{subject} tamamlandı: dosya eklendi ve commit atıldı.\nSTATUS: ok"}

        bridge = StatusBridge(handler, clock)
        # Bütçe bu senaryoda sınır değil (sahte saat toplanmayı beklerken hızla akar).
        settings = SimpleNamespace(**{**vars(wt.settings), "backlog_fault_wait_seconds": 10**9})
        with patch(f"{_RUNNER}.FaultGate", side_effect=capture_gate):
            out = await _run(repo, wt.progress, bridge, probe, settings=settings, parallel=4)

        assert (out.result["completed"], out.result["failed"], out.result["skipped"]) == (5, 0, 0)
        assert out.result["unmerged_branches"] == []
        for subject in ("A-1", "B-2", "C-3"):
            assert bridge.count(subject) == 2               # bir kez düştü, bir kez yeniden denendi
        assert bridge.count("D-4") == 1                     # sorunsuz çalışan maddeye dokunulmadı
        assert bridge.count("E-5") == 1
        resumed_at = clock.t
        assert probe.calls >= 3 and resumed_at >= 75.0      # en az iki tur düştü, sonra geçti
        times = dict(reversed(bridge.calls))                # her maddenin İLK çağrı zamanı
        assert times["E-5"] == resumed_at                   # beklerken yeni madde dağıtılmadı
        # D-4 bekleme bitmeden tamamlandı (yoklama onu bekledi) — çalışan maddeye dokunulmadı;
        # düşen üç madde ancak bağlantı dönünce yeniden denendi.
        assert times["D-4"] < resumed_at
        assert [t for s, t in bridge.calls if s in ("A-1", "B-2", "C-3")].count(resumed_at) == 3

        text = _backlog(repo)
        for subject in ("A-1", "B-2", "C-3", "D-4", "E-5"):
            assert f"- [x] [{subject}]" in text
            assert (repo / f"{subject}.txt").exists()
        assert "başarısız)" not in text                     # deneme sayaçları artmadı
        # Yarım dal atıldı: ilk denemenin yarım işi taban dala girmedi.
        assert not list(repo.glob("yarim-*.txt"))
        assert _exec_branches(repo) == []
        _assert_no_worktrees(wt, repo)
        _assert_clean(repo)
        out.lifecycle.mark_completed.assert_awaited_once()
        out.lifecycle.mark_failed.assert_not_awaited()

        progress = json.loads(wt.progress.read_text(encoding="utf-8"))
        wait = progress["fault_wait"]
        assert wait["outcome"] == "resumed" and wait["waits"] == 1      # üç hata TEK bekleme
        assert wait["waited_seconds"] == int(resumed_at)
        assert sorted(wait["items"]) == ["A-1", "B-2", "C-3"]
        sent = _sent(_no_real_messenger_sends)
        assert sum("Bağlantı koptu — koşu bekliyor" in m for m in sent) == 1
        assert sum("Bağlantı döndü — 3 madde yeniden kuyruğa alındı, sürüyor" in m.replace("*", "") for m in sent) == 1

    async def test_budget_exhausted_in_worktree_mode_leaves_a_clean_state(self, wt):
        repo = _make_repo(wt.projects, "- [ ] [A-1] iş\n- [ ] [B-2] iş\n- [ ] [C-3] iş\n")
        clock = FakeClock()
        probe = FakeProbe([False], clock)

        async def handler(subject, _attempt, body):
            _edit_and_commit(body, {f"yarim-{subject}.txt": "yarım\n"}, f"wip: {subject}")
            return 500, {"error": "API Error: Connection error."}

        bridge = StatusBridge(handler, clock)
        out = await _run(repo, wt.progress, bridge, probe, settings=wt.settings, parallel=2)

        assert clock.t == 900.0
        assert (out.result["completed"], out.result["failed"], out.result["skipped"]) == (0, 0, 3)
        assert sorted(bridge.subjects()) == ["A-1", "B-2"]   # üçüncü madde hiç dağıtılmadı
        text = _backlog(repo)
        assert text.count("- [ ] [") == 4 and "başarısız)" not in text and "[~]" not in text
        assert _exec_branches(repo) == []
        _assert_no_worktrees(wt, repo)
        _assert_clean(repo)
        assert "bağlantı 15 dk içinde dönmedi" in out.lifecycle.mark_failed.await_args.kwargs["error_msg"]

    async def test_merge_agent_500_waits_then_merges(self, wt, _no_real_messenger_sends):
        """Birleştirme fazı da aynı korumadan geçer: ajan 500 alır → bekle → geç → birleşir."""
        repo = _make_repo(wt.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n")
        clock = FakeClock()
        probe = FakeProbe([False, True], clock)
        together = asyncio.Barrier(2)
        edits = {
            "A-1": "satır-1\nA'nın satırı\nsatır-3\n",
            "B-2": "satır-1\nB'nin satırı\nsatır-3\n",
        }

        async def handler(subject, attempt, body):
            if not subject.startswith("merge_"):
                await together.wait()
                _edit_and_commit(body, {"app.txt": edits[subject]}, f"feat: {subject}")
                return 200, {"answer": f"{subject} tamamlandı: app.txt güncellendi.\nSTATUS: ok"}
            root = Path(body["project_path"])
            branch = re.search(r"`(exec/[0-9a-f]{8}/[A-Z0-9-]+)`", body["message"]).group(1)
            if attempt == 1:
                _git(root, "merge", "--no-ff", branch, check=False)     # yarım merge bırak
                return 500, {"error": "API Error: Connection error."}
            assert _git(root, "status", "--porcelain").strip() == ""    # yeniden denemeden önce temizlendi
            _git(root, "merge", "--no-ff", branch, check=False)
            _write(root / "app.txt", "satır-1\nA'nın satırı\nB'nin satırı\nsatır-3\n")
            _git(root, "add", "app.txt")
            _git(root, "commit", "-q", "--no-edit")
            return 200, {"answer": f"{branch} iki taraf korunarak birleştirildi.\nSTATUS: ok"}

        bridge = StatusBridge(handler, clock)
        out = await _run(repo, wt.progress, bridge, probe, settings=wt.settings, parallel=2)

        merge_calls = [s for s in bridge.subjects() if s.startswith("merge_")]
        assert len(merge_calls) == 2 and clock.t == 30.0
        assert out.result["completed"] == 2 and out.result["unmerged_branches"] == []
        text = _backlog(repo)
        assert "- [x] [A-1]" in text and "- [x] [B-2]" in text
        assert "birleştirme bekliyor" not in text and "birleştirilemedi" not in text
        assert "B'nin satırı" in (repo / "app.txt").read_text() and "A'nın satırı" in (repo / "app.txt").read_text()
        assert _exec_branches(repo) == []
        _assert_no_worktrees(wt, repo)
        _assert_clean(repo)
        progress = json.loads(wt.progress.read_text(encoding="utf-8"))
        assert progress["merge_failed"] == [] and progress["fault_wait"]["outcome"] == "resumed"
        assert progress["fault_wait"]["items"][0].startswith("MERGE-")
        assert any("Bağlantı döndü" in m for m in _sent(_no_real_messenger_sends))

    async def test_merge_agent_budget_exhausted_keeps_the_branch(self, wt):
        """Birleştirme fazında bağlantı dönmezse bugünkü gibi dal korunur."""
        repo = _make_repo(wt.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n")
        clock = FakeClock()
        probe = FakeProbe([False], clock)
        together = asyncio.Barrier(2)

        async def handler(subject, _attempt, body):
            if subject.startswith("merge_"):
                return 500, {"error": "API Error: Connection error."}
            await together.wait()
            _edit_and_commit(body, {"app.txt": f"satır-1\n{subject}\nsatır-3\n"}, f"feat: {subject}")
            return 200, {"answer": f"{subject} tamamlandı: app.txt güncellendi.\nSTATUS: ok"}

        bridge = StatusBridge(handler, clock)
        out = await _run(repo, wt.progress, bridge, probe, settings=wt.settings, parallel=2)

        assert clock.t == 900.0
        assert out.result["completed"] == 1 and len(out.result["unmerged_branches"]) == 1
        branch = out.result["unmerged_branches"][0]
        assert _exec_branches(repo) == [branch]
        assert f"⚠️ birleştirilemedi: {branch}" in _backlog(repo)
        _assert_no_worktrees(wt, repo)
        _assert_clean(repo)


# ═════════════════════════════════════════════════════════════════════════════
# Durum yüzeyi
# ═════════════════════════════════════════════════════════════════════════════

class TestSurfaces:
    def test_status_line_only_while_waiting(self):
        from backend.guards.commands.backlog_cmd import BacklogCommand

        assert BacklogCommand._fault_wait_line("tr", {}) == ""
        assert BacklogCommand._fault_wait_line("tr", {"fault_wait": {"waiting": False, "waits": 1}}) == ""
        line = BacklogCommand._fault_wait_line("tr", {"fault_wait": {
            "waiting": True, "waits": 2, "waited_seconds": 195, "budget_seconds": 900,
            "reason": "Bridge HTTP 500",
        }})
        assert "Bağlantı bekleniyor" in line and "3 dk beklendi" in line
        assert "en çok 15 dk" in line and "2. bekleme" in line and "Bridge HTTP 500" in line

    def test_running_block_includes_the_waiting_line(self):
        from backend.guards.commands.backlog_cmd import BacklogCommand

        lines = BacklogCommand._render_running_block("tr", {
            "project_id": "demo", "total_items": 4, "completed": 1,
            "fault_wait": {"waiting": True, "waits": 1, "waited_seconds": 30, "budget_seconds": 900,
                           "reason": "Bridge HTTP 500"},
        })
        assert any("Bağlantı bekleniyor" in line for line in lines)

    def test_locales_have_the_same_fault_wait_keys(self):
        from backend.i18n import _LOCALES

        keys = ("fault_wait_started", "fault_wait_resumed", "status_fault_wait")
        for lang in ("tr", "en"):
            assert all(k in _LOCALES[lang]["backlog"] for k in keys)
