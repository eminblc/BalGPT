"""EXEC-AUTO-CONTINUE-1 — Backlog executor otomatik devam testleri.

Üç katman:
  * Saf birimler — `AutoContinueConfig`, `AutoContinuePolicy`, `ChainLedger`,
    `AutoContinueChain` (sahte koşu/kuyruk/raporlayıcıyla, I/O yok).
  * Runner bütünleşik — gerçek `BacklogExecutorAgent.run()`; Bridge sahte bir
    "ajan"dır. Eski yolda (paralel = 1) ajan BACKLOG.md'ye doğrudan madde ekler;
    worktree modunda (paralel = 2) madde kuyruğuna yazar.
  * Sihirbaz — başlatma akışındaki "otomatik devam edilsin mi?" adımı.
  * Yüzeyler — durum satırı, rcc `backlog_run` parametresi + job özeti, istek modelleri.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.backlog_executor._auto_continue import (
    BACKLOG_AUTO_CONTINUE_LIMIT,
    ROUND_REPORT_KEY,
    STANDALONE_ROUND,
    AutoContinueChain,
    AutoContinueConfig,
    AutoContinuePolicy,
    ChainDecision,
    ChainLedger,
    ChainRound,
    ChainStop,
    ChainSummary,
    RoundOutcome,
    auto_continue_cap,
    auto_continue_options,
    normalize_auto_continue,
)
from backend.features.backlog_executor.runner import BacklogExecutorAgent
from tests.test_backlog_executor_worktree import (
    FakeBridge,
    _assert_clean,
    _assert_no_worktrees,
    _backlog,
    _make_repo,
    edit_agent,
)


@pytest.fixture(autouse=True)
def _skip_notes_question(monkeypatch):
    """EXEC-POSTRUN-NOTES-1'in son sorusu bu dosyanın konusu değil: doğrudan başlatır
    (sorunun kendi testleri `test_backlog_notes_analysis.py`)."""
    from backend.features import menu

    async def _direct(sender, session):
        await menu._trigger_backlog_executor(sender, session)

    monkeypatch.setattr(menu, "ask_notes_analysis", _direct)


_RUNNER = "backend.features.backlog_executor.runner"
_PROJECT_ID = "proj"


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


# ═════════════════════════════════════════════════════════════════════════════
# AutoContinueConfig
# ═════════════════════════════════════════════════════════════════════════════

def _cfg(max_setting, **kw) -> AutoContinueConfig:
    return AutoContinueConfig.resolve(SimpleNamespace(backlog_auto_continue_max=max_setting), **kw)


class TestConfig:
    def test_application_default_is_three_and_is_the_only_switch(self):
        """Tek anahtar: BACKLOG_AUTO_CONTINUE_MAX, varsayılan 3; ayrı aç/kapa anahtarı yok."""
        from backend.config import Settings

        assert Settings.model_fields["backlog_auto_continue_max"].default == 3
        assert "backlog_auto_continue" not in Settings.model_fields
        assert BACKLOG_AUTO_CONTINUE_LIMIT == 3

    def test_call_without_parameter_takes_the_setting_default(self):
        assert _cfg(3).max_continues == 3 and _cfg(3).active
        assert _cfg(2).max_continues == 2
        assert _cfg(1, requested=None).max_continues == 1

    def test_zero_setting_means_no_auto_continue(self):
        """Ayar 0 → parametre ne olursa olsun otomatik devam yok."""
        assert not _cfg(0).active
        assert not _cfg(0, requested=3).active

    @pytest.mark.parametrize("requested", [0, 1, 2, 3])
    def test_requested_count_is_used_as_is_within_the_cap(self, requested):
        cfg = _cfg(3, requested=requested)
        assert cfg.max_continues == requested and cfg.active is (requested > 0)

    def test_request_above_the_setting_is_clamped_to_it(self):
        assert _cfg(2, requested=3).max_continues == 2
        assert _cfg(3, requested=99).max_continues == 3

    def test_setting_cannot_exceed_the_hard_limit_of_three(self):
        """owner: "maksimum 3 kere" — ayar 10 yazılsa da tavan 3."""
        assert auto_continue_cap(SimpleNamespace(backlog_auto_continue_max=10)) == 3
        assert _cfg(10).max_continues == 3
        assert _cfg(10, requested=7).max_continues == 3

    def test_settings_without_the_field_keep_old_behaviour(self):
        """Alanı taşımayan / sayı vermeyen ayar nesnesi (eski kurulum, test sahtesi) → 0."""
        for settings in (SimpleNamespace(), MagicMock()):
            assert auto_continue_cap(settings) == 0
            assert not AutoContinueConfig.resolve(settings).active
        for bad in (None, "3", -1, True, 2.0):
            assert auto_continue_cap(SimpleNamespace(backlog_auto_continue_max=bad)) == 0

    def test_booleans_are_accepted_as_a_convenience(self):
        """JSON'da `false` = 0 (devam yok), `true` = varsayılan."""
        assert normalize_auto_continue(False) == 0
        assert normalize_auto_continue(True) is None
        assert normalize_auto_continue(None) is None
        assert normalize_auto_continue(2) == 2
        assert not _cfg(3, requested=False).active
        assert _cfg(3, requested=True).max_continues == 3

    def test_negative_request_means_none(self):
        assert not _cfg(3, requested=-2).active

    def test_dry_run_never_chains(self):
        assert not _cfg(3, dry_run=True).active
        assert not _cfg(3, requested=3, dry_run=True).active

    def test_wizard_options_follow_the_setting(self):
        """Seçenekler: 0 (Hayır) … tavan; ayar 0 → seçenek yok (soru sorulmaz)."""
        assert auto_continue_options(SimpleNamespace(backlog_auto_continue_max=3)) == (0, 1, 2, 3)
        assert auto_continue_options(SimpleNamespace(backlog_auto_continue_max=1)) == (0, 1)
        assert auto_continue_options(SimpleNamespace(backlog_auto_continue_max=0)) == ()
        assert auto_continue_options(SimpleNamespace(backlog_auto_continue_max=9)) == (0, 1, 2, 3)


# ═════════════════════════════════════════════════════════════════════════════
# AutoContinuePolicy — saf karar
# ═════════════════════════════════════════════════════════════════════════════

class TestPolicy:
    def _decide(self, *, completed=1, cancelled=False, fault="", pending=("A-2",),
                unfinished=(), continues_done=0, max_continues=3) -> ChainDecision:
        return AutoContinuePolicy(max_continues).decide(
            RoundOutcome(completed=completed, cancelled=cancelled, fault=fault),
            pending=list(pending), unfinished=set(unfinished), continues_done=continues_done,
        )

    def test_continues_when_progress_and_open_items(self):
        decision = self._decide(pending=("A-2", "A-3"))
        assert decision.proceed and decision.stop is None
        assert decision.open_items == 2 and decision.leftover == 0

    def test_stops_when_no_items_left(self):
        decision = self._decide(pending=())
        assert decision.stop is ChainStop.NO_ITEMS and not decision.proceed

    def test_stops_when_only_unfinished_items_remain(self):
        """Zincirde başarısız olan / atlanan madde tek başına devam sebebi değildir."""
        decision = self._decide(pending=("A-1", "A-9"), unfinished=("A-1", "A-9"))
        assert decision.stop is ChainStop.ONLY_UNFINISHED
        assert decision.open_items == 0 and decision.leftover == 2

    def test_unfinished_items_do_not_block_fresh_ones(self):
        decision = self._decide(pending=("A-1", "A-2"), unfinished=("A-1",))
        assert decision.proceed
        assert decision.open_items == 1 and decision.leftover == 1

    def test_stops_without_progress(self):
        decision = self._decide(completed=0, pending=("A-2",))
        assert decision.stop is ChainStop.NO_PROGRESS and decision.open_items == 1

    def test_no_items_wins_over_no_progress(self):
        assert self._decide(completed=0, pending=()).stop is ChainStop.NO_ITEMS

    def test_limit_after_three_auto_continues(self):
        """İlk koşudan sonra en çok 3 otomatik devam — 4.sü başlamaz."""
        assert self._decide(continues_done=0).proceed
        assert self._decide(continues_done=1).proceed
        assert self._decide(continues_done=2).proceed
        decision = self._decide(continues_done=3)
        assert decision.stop is ChainStop.LIMIT and decision.open_items == 1

    def test_zero_max_never_continues(self):
        assert self._decide(max_continues=0).stop is ChainStop.LIMIT

    def test_no_items_wins_over_limit(self):
        assert self._decide(continues_done=3, pending=()).stop is ChainStop.NO_ITEMS

    def test_cancel_stops_even_with_progress_and_items(self):
        assert self._decide(cancelled=True).stop is ChainStop.CANCELLED

    def test_fault_stops_and_carries_reason(self):
        decision = self._decide(fault="Bridge HTTP 401")
        assert decision.stop is ChainStop.FAULT and decision.detail == "Bridge HTTP 401"

    def test_cancel_wins_over_fault(self):
        assert self._decide(cancelled=True, fault="Bridge HTTP 500").stop is ChainStop.CANCELLED

    def test_duplicate_ids_counted_once(self):
        assert self._decide(pending=("A-2", "A-2")).open_items == 1


# ═════════════════════════════════════════════════════════════════════════════
# ChainRound / ChainLedger / ChainSummary
# ═════════════════════════════════════════════════════════════════════════════

def _result(completed=0, failed=0, skipped=0, item_ids=(), fault="", **extra) -> dict:
    data = {
        "project_id": _PROJECT_ID, "prefix": "", "total": completed + failed + skipped,
        "completed": completed, "failed": failed, "skipped": skipped,
        "run_id": "run", "agent_run_id": "agent-run", **extra,
    }
    data[ROUND_REPORT_KEY] = {"item_ids": list(item_ids), "fault": fault}
    return data


class TestRoundAndLedger:
    def test_standalone_round_leaves_no_trace(self):
        result: dict = {"total": 1}
        STANDALONE_ROUND.stamp(result, ["A-1"], "arıza")
        assert result == {"total": 1}
        assert STANDALONE_ROUND.metadata() == {}
        assert STANDALONE_ROUND.progress_fields() == {}
        assert STANDALONE_ROUND.exclude == frozenset()

    def test_tracked_round_stamps_and_describes_itself(self):
        chain_round = ChainRound(chain_id="abc", run_no=2, max_continues=3, tracked=True,
                                 totals={"completed": 4})
        result: dict = {}
        chain_round.stamp(result, ["A-1"], "")
        assert result[ROUND_REPORT_KEY] == {"item_ids": ["A-1"], "fault": ""}
        assert chain_round.metadata() == {"chain_id": "abc", "chain_run": 2}
        chain = chain_round.progress_fields()["chain"]
        assert chain["run"] == 2 and chain["auto_continues"] == 1
        assert chain["max_auto_continues"] == 3 and chain["status"] == "running"
        assert chain["totals"] == {"completed": 4}

    def test_ledger_accumulates_and_excludes_unfinished(self):
        ledger = ChainLedger(3)
        first = ledger.next_round()
        assert first.run_no == 1 and first.exclude == frozenset() and first.tracked

        fault = ledger.record(_result(completed=1, failed=1, item_ids=["A-1", "A-2"]))
        assert fault == ""
        ledger.settle(["A-2", "A-3"])            # A-2 başarısız (hâlâ açık), A-3 yeni
        assert ledger.unfinished == {"A-2"}

        second = ledger.next_round()
        assert second.run_no == 2 and second.exclude == {"A-2"}
        assert second.totals == {"total": 2, "completed": 1, "failed": 1, "skipped": 0}
        assert ledger.continues == 1

    def test_ledger_result_sums_counts_and_keeps_last_ids(self):
        ledger = ChainLedger(3)
        ledger.next_round()
        ledger.record(_result(completed=2, item_ids=["A-1", "A-2"], run_id="r1", agent_run_id="a1",
                              worktree_mode=True, unmerged_branches=["exec/x/A-9"]))
        ledger.settle([])
        ledger.next_round()
        ledger.record(_result(completed=1, failed=1, item_ids=["A-3", "A-4"], run_id="r2",
                              agent_run_id="a2", worktree_mode=True, unmerged_branches=[]))
        ledger.settle(["A-4"])
        summary = ledger.summary(ChainDecision(ChainStop.ONLY_UNFINISHED, 0, 1))
        merged = ledger.result(summary)

        assert (merged["total"], merged["completed"], merged["failed"], merged["skipped"]) == (4, 3, 1, 0)
        assert merged["run_id"] == "r2" and merged["agent_run_id"] == "a2"
        assert merged["unmerged_branches"] == ["exec/x/A-9"] and merged["worktree_mode"] is True
        assert ROUND_REPORT_KEY not in merged
        assert merged["chain"]["run"] == 2 and merged["chain"]["auto_continues"] == 1
        assert merged["chain"]["stop"] == "only_unfinished" and merged["chain"]["status"] == "stopped"

    def test_summary_announces_only_when_it_adds_information(self):
        def summary(runs, stop, open_items=0):
            return ChainSummary("id", runs, 3, {}, stop=stop, open_items=open_items)

        assert not summary(1, ChainStop.NO_ITEMS).worth_announcing          # sıradan tek koşu
        assert not summary(1, ChainStop.ONLY_UNFINISHED).worth_announcing
        assert not summary(1, ChainStop.CANCELLED, 2).worth_announcing
        assert summary(1, ChainStop.NO_PROGRESS, 2).worth_announcing        # açık madde var ama devam yok
        assert summary(2, ChainStop.NO_ITEMS).worth_announcing              # otomatik devam yapıldı
        assert not summary(2, None).worth_announcing                        # zincir sürüyor


# ═════════════════════════════════════════════════════════════════════════════
# AutoContinueChain — sahte koşu / kuyruk / raporlayıcı
# ═════════════════════════════════════════════════════════════════════════════

class _Recorder:
    def __init__(self):
        self.continuing: list[ChainSummary] = []
        self.stopped: list[ChainSummary] = []

    async def continuing_cb(self, summary):
        self.continuing.append(summary)

    async def stopped_cb(self, summary):
        self.stopped.append(summary)

    def port(self):
        return SimpleNamespace(continuing=self.continuing_cb, stopped=self.stopped_cb)


def _chain(rounds: list, queues: list[list[str]], *, max_continues=3, cancel=lambda: False):
    """`rounds[i]` i. koşunun sonucu (ya da fırlatılacak istisna), `queues[i]` sonrasındaki kuyruk."""
    seen: list[ChainRound] = []
    recorder = _Recorder()

    async def run_round(chain_round: ChainRound) -> dict:
        seen.append(chain_round)
        outcome = rounds[len(seen) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def open_item_ids() -> list[str]:
        return queues[len(seen) - 1]

    chain = AutoContinueChain(
        config=AutoContinueConfig(max_continues=max_continues),
        run_round=run_round, open_item_ids=open_item_ids, cancel_requested=cancel,
        reporter=recorder.port(),
    )
    return chain, seen, recorder


class TestChainLoop:
    @pytest.mark.asyncio
    async def test_stops_after_three_auto_continues_even_with_open_items(self):
        """Tavan: 1 elle + 3 otomatik = 4 koşu; 5. koşu açık madde olsa da başlamaz."""
        rounds = [_result(completed=1, item_ids=[f"A-{n}"]) for n in range(1, 9)]
        queues = [[f"A-{n + 1}", "A-99"] for n in range(1, 9)]
        chain, seen, recorder = _chain(rounds, queues)

        result = await chain.run()

        assert [r.run_no for r in seen] == [1, 2, 3, 4]
        assert [s.continues for s in recorder.continuing] == [1, 2, 3]
        assert all(s.max_continues == 3 and s.stop is None for s in recorder.continuing)
        assert len(recorder.stopped) == 1
        stop = recorder.stopped[0]
        assert stop.stop is ChainStop.LIMIT and stop.continues == 3 and stop.open_items == 2
        assert result["completed"] == 4 and result["chain"]["stop"] == "limit"

    @pytest.mark.asyncio
    async def test_zero_runs_exactly_once_without_chain_trace(self):
        """Seçim 0 → hiç devam etmez; koşu zincir bağlamı olmadan (eski yoldan) yürür
        ve sonucu dokunulmadan döner."""
        chain, seen, recorder = _chain(["ham-sonuç"], [["A-2"]], max_continues=0)
        assert await chain.run() == "ham-sonuç"
        assert seen == [STANDALONE_ROUND]
        assert recorder.continuing == [] and recorder.stopped == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("chosen", [1, 2, 3])
    async def test_counter_is_single_for_the_whole_chain(self, chosen):
        """Seçilen sayı zincirin tek sayacıdır: 1/N … N/N, sonra durur."""
        rounds = [_result(completed=1, item_ids=[f"A-{n}"]) for n in range(1, 9)]
        queues = [[f"A-{n + 1}"] for n in range(1, 9)]
        chain, seen, recorder = _chain(rounds, queues, max_continues=chosen)

        result = await chain.run()

        assert len(seen) == chosen + 1
        assert [(s.continues, s.max_continues) for s in recorder.continuing] == [
            (n, chosen) for n in range(1, chosen + 1)
        ]
        assert result["chain"]["stop"] == "limit" and result["chain"]["max_auto_continues"] == chosen

    @pytest.mark.asyncio
    async def test_unfinished_items_are_excluded_from_next_round(self):
        rounds = [
            _result(completed=1, failed=1, item_ids=["A-1", "A-2"]),   # A-2 başarısız
            _result(completed=1, item_ids=["A-3"]),
        ]
        queues = [["A-2", "A-3"], ["A-2"]]
        chain, seen, recorder = _chain(rounds, queues)

        result = await chain.run()

        assert [r.exclude for r in seen] == [frozenset(), frozenset({"A-2"})]
        assert recorder.continuing[0].open_items == 1
        assert recorder.stopped[0].stop is ChainStop.ONLY_UNFINISHED
        assert recorder.stopped[0].leftover == 1
        assert (result["completed"], result["failed"]) == (2, 1)

    @pytest.mark.asyncio
    async def test_no_progress_stops_the_chain(self):
        chain, seen, recorder = _chain([_result(failed=1, item_ids=["A-1"])], [["A-1", "A-2"]])
        await chain.run()
        assert len(seen) == 1
        assert recorder.stopped[0].stop is ChainStop.NO_PROGRESS

    @pytest.mark.asyncio
    async def test_infra_fault_stops_the_chain(self):
        rounds = [_result(skipped=2, item_ids=["A-1", "A-2"], fault="Bridge HTTP 401")]
        chain, seen, recorder = _chain(rounds, [["A-1", "A-2", "A-3"]])
        result = await chain.run()
        assert len(seen) == 1
        assert recorder.stopped[0].stop is ChainStop.FAULT
        assert result["chain"]["detail"] == "Bridge HTTP 401"

    @pytest.mark.asyncio
    async def test_cancel_stops_the_chain(self):
        chain, seen, recorder = _chain(
            [_result(completed=1, item_ids=["A-1"])], [["A-2"]], cancel=lambda: True,
        )
        await chain.run()
        assert len(seen) == 1
        assert recorder.stopped[0].stop is ChainStop.CANCELLED

    @pytest.mark.asyncio
    async def test_first_round_exception_propagates_unchanged(self):
        chain, _seen, recorder = _chain([ValueError("Proje bulunamadı")], [[]])
        with pytest.raises(ValueError, match="Proje bulunamadı"):
            await chain.run()

    @pytest.mark.asyncio
    async def test_first_round_exception_closes_the_chain_with_fault(self):
        """EXEC-CHAIN-FIRST-ROUND-FAULT-1: zincir "running" kalmasın; istisna yine çıkar."""
        chain, seen, recorder = _chain([RuntimeError("kanca rc=127")], [[]])
        with pytest.raises(RuntimeError, match="kanca rc=127"):
            await chain.run()
        assert len(seen) == 1 and len(recorder.stopped) == 1
        stop = recorder.stopped[0]
        assert stop.stop is ChainStop.FAULT and stop.runs == 1
        assert "RuntimeError: kanca rc=127" in stop.detail
        assert stop.to_dict()["status"] == "stopped"

    @pytest.mark.asyncio
    async def test_later_round_exception_keeps_earlier_result(self):
        rounds = [_result(completed=2, item_ids=["A-1", "A-2"]), RuntimeError("ana checkout temiz değil")]
        chain, seen, recorder = _chain(rounds, [["A-3"], []])

        result = await chain.run()

        assert len(seen) == 2
        assert result["completed"] == 2
        stop = recorder.stopped[0]
        assert stop.stop is ChainStop.FAULT and "ana checkout temiz değil" in stop.detail
        assert stop.open_items == 1

    @pytest.mark.asyncio
    async def test_reporter_failure_does_not_break_the_chain(self):
        rounds = [_result(completed=1, item_ids=["A-1"]), _result(completed=1, item_ids=["A-2"])]
        chain, seen, _recorder = _chain(rounds, [["A-2"], []])
        chain._reporter = SimpleNamespace(
            continuing=AsyncMock(side_effect=RuntimeError("telegram yok")),
            stopped=AsyncMock(side_effect=RuntimeError("telegram yok")),
        )
        result = await chain.run()
        assert len(seen) == 2 and result["completed"] == 2


# ═════════════════════════════════════════════════════════════════════════════
# Runner bütünleşik — eski yol (paralel = 1): ajan BACKLOG.md'ye doğrudan yazar
# ═════════════════════════════════════════════════════════════════════════════

_ANSWER_OK = "Madde tamamlandı: ilgili dosyalar güncellendi ve testler geçti.\nSTATUS: ok"
_ANSWER_FAILED = "Madde tamamlanamadı: gereken bağımlılık projede bulunamadı.\nSTATUS: failed"


class ScriptedBridge:
    """Sahte Bridge: madde başına betik — yanıt metni, HTTP kodu, yan etki."""

    def __init__(self, on_item=None, answers: dict[str, str] | None = None,
                 statuses: dict[str, int] | None = None):
        self.on_item = on_item
        self.answers = answers or {}
        self.statuses = statuses or {}
        self.calls: list[dict] = []

    def client(self, *_args, **_kwargs):
        bridge = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def post(self, url, json=None, headers=None):
                bridge.calls.append(json)
                item_id = json["session_id"].removeprefix("executor_")
                if bridge.on_item is not None:
                    bridge.on_item(item_id)
                resp = MagicMock()
                resp.status_code = bridge.statuses.get(item_id, 200)
                resp.json.return_value = {"answer": bridge.answers.get(item_id, _ANSWER_OK)}
                return resp

        return _Client()

    def items(self) -> list[str]:
        return [c["session_id"].removeprefix("executor_") for c in self.calls]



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
        backlog_auto_continue_max=3,
    )
    base.update(over)
    return SimpleNamespace(**base)


@pytest.fixture
def legacy(tmp_path):
    """Git'siz proje dizini + BACKLOG.md + sahte lifecycle + progress dosyası."""
    root = tmp_path / "proje"
    root.mkdir()
    lifecycle = MagicMock()
    lifecycle.start_run = AsyncMock(side_effect=[f"agent-run-{n}" for n in range(1, 20)])
    lifecycle.mark_running = AsyncMock()
    lifecycle.mark_completed = AsyncMock()
    lifecycle.mark_failed = AsyncMock()
    lifecycle.mark_cancelled = AsyncMock()  # EXEC-RUN-CANCELLED-1
    return SimpleNamespace(
        root=root, backlog=root / "BACKLOG.md", lifecycle=lifecycle,
        progress_file=tmp_path / "progress.json",
    )


def _append(backlog: Path, line: str) -> None:
    with backlog.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


async def _run_legacy(legacy, bridge: ScriptedBridge, settings=None, **kw):
    """Gerçek `run()`; `_run_locked` çağrıları (ayar taşınıyor mu?) casusla kaydedilir."""
    project = {"path": str(legacy.root), "id": _PROJECT_ID, "name": "Demo Proje"}
    original = BacklogExecutorAgent._run_locked
    rounds: list[tuple] = []

    async def spy(self, *args, **kwargs):
        rounds.append(args)
        return await original(self, *args, **kwargs)

    with patch(f"{_RUNNER}.project_get", new=AsyncMock(return_value=project)), \
         patch(f"{_RUNNER}.AgentLifecycleManager", return_value=legacy.lifecycle), \
         patch(f"{_RUNNER}.get_settings", return_value=_rooted(settings or _settings(), legacy.root)), \
         patch(f"{_RUNNER}._progress_file_path", return_value=legacy.progress_file), \
         patch(f"{_RUNNER}.httpx.AsyncClient", side_effect=bridge.client), \
         patch.object(BacklogExecutorAgent, "_run_locked", spy):
        result = await BacklogExecutorAgent().run(_PROJECT_ID, **kw)
    return result, rounds


def _sent(messenger) -> list[str]:
    return [call.args[1] for call in messenger.send_text.await_args_list]


class TestRunnerChain:
    @pytest.mark.asyncio
    async def test_new_item_starts_a_second_run_with_the_same_settings(self, legacy, _no_real_messenger_sends):
        """İlk koşu bir maddeyi bitirirken BACKLOG'a yeni madde eklenir → ikinci koşu
        aynı ayarlarla başlar; üçüncü koşu başlamaz (açık madde kalmadı)."""
        legacy.backlog.write_text(
            "## 🟠 Yüksek\n"
            "- [ ] SEC-001 İlk iş\n"
            "- [ ] BUG-001 Başka prefix — süzgeç dışı\n",
            encoding="utf-8",
        )

        def on_item(item_id: str) -> None:
            if item_id == "SEC-001":      # ajan takip maddesi açıyor
                _append(legacy.backlog, "- [ ] SEC-002 Takip maddesi")
                _append(legacy.backlog, "- [ ] BUG-002 Başka prefix'te takip")

        bridge = ScriptedBridge(on_item)
        result, rounds = await _run_legacy(
            legacy, bridge, prefix="SEC", max_items=2, parallel=1,
            model="opus5", effort="max", thinking=True,
        )

        # İki koşu, üçüncüsü yok.
        assert bridge.items() == ["SEC-001", "SEC-002"]
        assert len(rounds) == 2
        assert legacy.lifecycle.start_run.await_count == 2

        # Başlangıç ayarları birebir taşındı (proje, prefix, adet, paralel, kuru,
        # model, dosya, efor, düşünme) — değişen yalnız zincir bağlamı.
        assert rounds[0][:9] == rounds[1][:9] == (
            _PROJECT_ID, "SEC", 2, 1, False, "opus5", None, "max", True,
        )
        assert [r[9].run_no for r in rounds] == [1, 2]
        first_call, second_call = bridge.calls
        for key in ("model", "effort", "thinking", "timeout_ms"):
            assert first_call[key] == second_call[key]

        # Prefix süzgeci ikinci koşuda da geçerli: BUG maddelerine dokunulmadı.
        text = legacy.backlog.read_text(encoding="utf-8")
        assert "- [x] SEC-001" in text and "- [x] SEC-002" in text
        assert "- [ ] BUG-001" in text and "- [ ] BUG-002" in text

        # Birleşik sonuç + zincir özeti.
        assert (result["total"], result["completed"], result["failed"]) == (2, 2, 0)
        assert result["agent_run_id"] == "agent-run-2"
        chain = result["chain"]
        assert chain["run"] == 2 and chain["auto_continues"] == 1
        assert chain["max_auto_continues"] == 3 and chain["stop"] == "no_items"
        assert "round_report" not in result

        # Koşu kayıtları zincir kimliğini ve sırasını taşıyor.
        metas = [c.kwargs["metadata"] for c in legacy.lifecycle.start_run.await_args_list]
        assert [m["chain_run"] for m in metas] == [1, 2]
        assert metas[0]["chain_id"] == metas[1]["chain_id"] == chain["id"]

        # İlerleme dosyası (backlog_status'un okuduğu) zincirin son hâlini taşıyor.
        progress = json.loads(legacy.progress_file.read_text(encoding="utf-8"))
        assert progress["status"] == "completed"
        assert progress["chain"]["status"] == "stopped" and progress["chain"]["stop"] == "no_items"
        assert progress["chain"]["totals"]["completed"] == 2

        # Mesajlar: iki koşu özeti + "otomatik devam 1/3" + zincir bitişi.
        sent = _sent(_no_real_messenger_sends)
        continue_msgs = [m for m in sent if "Otomatik devam 1/3" in m]
        assert len(continue_msgs) == 1
        assert "1 açık madde var, aynı ayarlarla sürüyor" in continue_msgs[0]
        assert "Demo Proje" in continue_msgs[0]
        assert "paralel 1 · model opus5 · efor max · prefix SEC · adet 2" in continue_msgs[0]
        done_msgs = [m for m in sent if "Backlog zinciri bitti" in m]
        assert len(done_msgs) == 1
        assert "açık madde kalmadı" in done_msgs[0] and "Tamamlanan: 2/2" in done_msgs[0]

    @pytest.mark.asyncio
    async def test_limit_three_auto_continues_then_stops_with_open_item(self, legacy, _no_real_messenger_sends):
        """Her koşu yeni madde açsa da: 1 elle + 3 otomatik = 4 koşu, 5.si başlamaz."""
        legacy.backlog.write_text("- [ ] SEC-001 İlk iş\n", encoding="utf-8")

        def on_item(item_id: str) -> None:
            nxt = int(item_id.split("-")[1]) + 1
            _append(legacy.backlog, f"- [ ] SEC-{nxt:03d} Zincirleme takip")

        bridge = ScriptedBridge(on_item)
        result, rounds = await _run_legacy(legacy, bridge, parallel=1)

        assert bridge.items() == ["SEC-001", "SEC-002", "SEC-003", "SEC-004"]
        assert len(rounds) == 4
        assert "- [ ] SEC-005" in legacy.backlog.read_text(encoding="utf-8")   # açık kaldı
        assert result["completed"] == 4
        assert result["chain"]["auto_continues"] == 3 and result["chain"]["stop"] == "limit"
        assert result["chain"]["open_items"] == 1

        sent = _sent(_no_real_messenger_sends)
        for n in (1, 2, 3):
            assert sum(f"Otomatik devam {n}/3*" in m for m in sent) == 1
        assert not any("Otomatik devam 4/3" in m for m in sent)
        done = [m for m in sent if "Backlog zinciri bitti" in m]
        assert len(done) == 1
        assert "3 otomatik devam yapıldı, 1 açık madde kaldı — sürdürmek için yeniden başlat" in done[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["outside_roots", "worktree_refused"])
    async def test_first_round_start_failure_closes_chain_in_progress_file(
        self, legacy, _no_real_messenger_sends, failure,
    ):
        """EXEC-CHAIN-FIRST-ROUND-FAULT-1: ilk tur başlarken düşerse ilerleme dosyasındaki zincir
        `stopped/fault` olur (proje "meşgul" görünmez); istisna çağırana aynen ulaşır."""
        from backend.features.backlog_executor._worktrees import ModeDecision, ModeKind, WorktreeModeError
        from backend.features.backlog_executor._bridge_paths import ProjectOutsideRootsError

        legacy.backlog.write_text("- [ ] SEC-001 İlk iş\n", encoding="utf-8")
        if failure == "outside_roots":
            expected, reason = ProjectOutsideRootsError, "kök izinli değil"
            guard = patch(f"{_RUNNER}.project_root_refusal", return_value=reason)
        else:
            expected, reason = WorktreeModeError, "kanca rc=127"
            guard = patch.object(
                BacklogExecutorAgent, "_decide_mode",
                new=AsyncMock(return_value=ModeDecision(ModeKind.REFUSED, reason)),
            )

        with guard, pytest.raises(expected, match=reason):
            await _run_legacy(legacy, ScriptedBridge(), parallel=1)

        chain = json.loads(legacy.progress_file.read_text(encoding="utf-8"))["chain"]
        assert chain["status"] == "stopped" and chain["stop"] == "fault"
        assert reason in chain["detail"]

    @pytest.mark.asyncio
    async def test_setting_zero_never_continues(self, legacy, _no_real_messenger_sends):
        """BACKLOG_AUTO_CONTINUE_MAX=0 → yeni madde açılsa da tek koşu, zincir izi yok."""
        legacy.backlog.write_text("- [ ] SEC-001 İlk iş\n", encoding="utf-8")
        bridge = ScriptedBridge(lambda _id: _append(legacy.backlog, "- [ ] SEC-002 Takip"))

        result, rounds = await _run_legacy(
            legacy, bridge, settings=_settings(backlog_auto_continue_max=0), parallel=1,
        )

        assert bridge.items() == ["SEC-001"] and len(rounds) == 1
        assert "chain" not in result
        assert "chain" not in json.loads(legacy.progress_file.read_text(encoding="utf-8"))
        assert len(_sent(_no_real_messenger_sends)) == 1          # yalnız koşunun kendi özeti

    @pytest.mark.asyncio
    async def test_answer_no_keeps_old_single_run_behaviour(self, legacy, _no_real_messenger_sends):
        """Sihirbazda "Hayır" (auto_continue=0): koşu sonunda açık madde olsa da devam
        yok; koşu özellikten önceki gibi, zincir izi bırakmadan yürür."""
        legacy.backlog.write_text("- [ ] SEC-001 İlk iş\n", encoding="utf-8")
        bridge = ScriptedBridge(lambda _id: _append(legacy.backlog, "- [ ] SEC-002 Takip"))

        result, rounds = await _run_legacy(legacy, bridge, parallel=1, auto_continue=0)

        assert bridge.items() == ["SEC-001"] and len(rounds) == 1
        assert "- [ ] SEC-002" in legacy.backlog.read_text(encoding="utf-8")   # açık madde duruyor
        assert rounds[0][9] is STANDALONE_ROUND                    # zincir bağlamı yok
        assert "chain" not in result and "round_report" not in result
        metadata = legacy.lifecycle.start_run.await_args.kwargs["metadata"]
        assert "chain_id" not in metadata and "chain_run" not in metadata
        assert "chain" not in json.loads(legacy.progress_file.read_text(encoding="utf-8"))
        assert len(_sent(_no_real_messenger_sends)) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("chosen", "runs"), [(1, 2), (2, 3), (3, 4)])
    async def test_chosen_count_limits_the_chain(self, legacy, _no_real_messenger_sends, chosen, runs):
        """Seçilen sayı (1/2/3) zincirin tavanıdır; her koşu yeni madde açsa da aşılmaz."""
        legacy.backlog.write_text("- [ ] SEC-001 İlk iş\n", encoding="utf-8")

        def on_item(item_id: str) -> None:
            nxt = int(item_id.split("-")[1]) + 1
            _append(legacy.backlog, f"- [ ] SEC-{nxt:03d} Zincirleme takip")

        bridge = ScriptedBridge(on_item)
        result, rounds = await _run_legacy(legacy, bridge, parallel=1, auto_continue=chosen)

        assert len(rounds) == runs and len(bridge.items()) == runs
        assert result["chain"]["auto_continues"] == chosen
        assert result["chain"]["max_auto_continues"] == chosen and result["chain"]["stop"] == "limit"
        sent = _sent(_no_real_messenger_sends)
        for n in range(1, chosen + 1):
            assert sum(f"Otomatik devam {n}/{chosen}*" in m for m in sent) == 1
        done = [m for m in sent if "Backlog zinciri bitti" in m]
        assert len(done) == 1 and f"{chosen} otomatik devam yapıldı, 1 açık madde kaldı" in done[0]

    @pytest.mark.asyncio
    async def test_call_without_parameter_uses_the_setting(self, legacy):
        """Parametresiz çağrı ayardaki varsayılanı alır (burada 2 → en çok 3 koşu)."""
        legacy.backlog.write_text("- [ ] SEC-001 İlk iş\n", encoding="utf-8")

        def on_item(item_id: str) -> None:
            nxt = int(item_id.split("-")[1]) + 1
            _append(legacy.backlog, f"- [ ] SEC-{nxt:03d} Zincirleme takip")

        bridge = ScriptedBridge(on_item)
        result, rounds = await _run_legacy(
            legacy, bridge, settings=_settings(backlog_auto_continue_max=2), parallel=1,
        )

        assert len(rounds) == 3
        assert result["chain"]["max_auto_continues"] == 2 and result["chain"]["stop"] == "limit"

    @pytest.mark.asyncio
    async def test_request_above_the_setting_is_clamped(self, legacy):
        legacy.backlog.write_text("- [ ] SEC-001 İlk iş\n", encoding="utf-8")

        def on_item(item_id: str) -> None:
            nxt = int(item_id.split("-")[1]) + 1
            _append(legacy.backlog, f"- [ ] SEC-{nxt:03d} Zincirleme takip")

        bridge = ScriptedBridge(on_item)
        result, rounds = await _run_legacy(
            legacy, bridge, settings=_settings(backlog_auto_continue_max=1), parallel=1,
            auto_continue=3,
        )

        assert len(rounds) == 2 and result["chain"]["max_auto_continues"] == 1

    @pytest.mark.asyncio
    async def test_chain_never_asks_again(self, legacy, _no_real_messenger_sends):
        """Zincirdeki otomatik koşular soru sormaz: yalnız düz bilgi mesajı gider,
        seçim listesi / düğme gönderilmez; seçim ilk koşudaki değerle kalır."""
        legacy.backlog.write_text("- [ ] SEC-001 İlk iş\n", encoding="utf-8")

        def on_item(item_id: str) -> None:
            if item_id == "SEC-001":
                _append(legacy.backlog, "- [ ] SEC-002 Takip")

        bridge = ScriptedBridge(on_item)
        result, rounds = await _run_legacy(legacy, bridge, parallel=1, auto_continue=2)

        assert len(rounds) == 2
        messenger = _no_real_messenger_sends
        messenger.send_list.assert_not_called()
        messenger.send_buttons.assert_not_called()
        assert [r[9].max_continues for r in rounds] == [2, 2]
        assert result["chain"]["max_auto_continues"] == 2

    @pytest.mark.asyncio
    async def test_item_limit_applies_to_every_run(self, legacy, _no_real_messenger_sends):
        """Adet sınırı (-n) her koşuda aynen geçerli: 3 madde, n=1 → 3 koşu, koşu başına 1."""
        legacy.backlog.write_text(
            "- [ ] SEC-001 Bir\n- [ ] SEC-002 İki\n- [ ] SEC-003 Üç\n", encoding="utf-8",
        )
        bridge = ScriptedBridge()

        result, rounds = await _run_legacy(legacy, bridge, max_items=1, parallel=1)

        assert bridge.items() == ["SEC-001", "SEC-002", "SEC-003"]
        assert len(rounds) == 3 and all(r[2] == 1 for r in rounds)
        totals = [c.kwargs["metadata"]["max_items"] for c in legacy.lifecycle.start_run.await_args_list]
        assert totals == [1, 1, 1]
        assert result["completed"] == 3 and result["chain"]["stop"] == "no_items"
        # Açık madde sınırdan çoksa mesaj koşunun kaçını alacağını da söyler.
        first_continue = next(m for m in _sent(_no_real_messenger_sends) if "Otomatik devam 1/3" in m)
        assert "2 açık madde var, aynı ayarlarla sürüyor (bu koşuda en çok 1)." in first_continue
        assert "prefix tümü · adet 1" in first_continue

    @pytest.mark.asyncio
    async def test_failed_item_is_not_retried_within_the_chain(self, legacy, _no_real_messenger_sends):
        """Başarısız madde zincirde bir kez denenir; taze madde yine de işlenir,
        geriye yalnız o kalınca zincir durur. Deneme sayacı bir kez artar."""
        legacy.backlog.write_text(
            "- [ ] SEC-001 Başarılı\n- [ ] SEC-002 Başarısız olacak\n", encoding="utf-8",
        )

        def on_item(item_id: str) -> None:
            if item_id == "SEC-001":
                _append(legacy.backlog, "- [ ] SEC-003 Takip")

        bridge = ScriptedBridge(on_item, answers={"SEC-002": _ANSWER_FAILED})
        result, rounds = await _run_legacy(legacy, bridge, parallel=1)

        assert bridge.items() == ["SEC-001", "SEC-002", "SEC-003"]     # SEC-002 yeniden denenmedi
        assert len(rounds) == 2 and rounds[1][9].exclude == {"SEC-002"}
        text = legacy.backlog.read_text(encoding="utf-8")
        assert text.count("1/3 başarısız") == 1 and "2/3 başarısız" not in text
        assert (result["completed"], result["failed"]) == (2, 1)
        assert result["chain"]["stop"] == "only_unfinished" and result["chain"]["leftover_items"] == 1
        done = [m for m in _sent(_no_real_messenger_sends) if "Backlog zinciri bitti" in m]
        assert len(done) == 1 and "tamamlanamayan 1 madde kaldı" in done[0]

    @pytest.mark.asyncio
    async def test_only_failed_item_left_does_not_start_another_run(self, legacy, _no_real_messenger_sends):
        legacy.backlog.write_text(
            "- [ ] SEC-001 Başarılı\n- [ ] SEC-002 Başarısız olacak\n", encoding="utf-8",
        )
        bridge = ScriptedBridge(answers={"SEC-002": _ANSWER_FAILED})

        result, rounds = await _run_legacy(legacy, bridge, parallel=1)

        assert len(rounds) == 1
        assert result["chain"]["stop"] == "only_unfinished" and result["chain"]["auto_continues"] == 0
        assert not any("zinciri" in m for m in _sent(_no_real_messenger_sends))   # sıradan tek koşu

    @pytest.mark.asyncio
    async def test_no_progress_does_not_continue_and_says_so(self, legacy, _no_real_messenger_sends):
        """Koşuda hiçbir madde tamamlanmadıysa açık madde olsa da devam edilmez."""
        legacy.backlog.write_text(
            "- [ ] SEC-001 Başarısız olacak\n- [ ] SEC-002 Sırada bekliyor\n", encoding="utf-8",
        )
        bridge = ScriptedBridge(answers={"SEC-001": _ANSWER_FAILED})

        result, rounds = await _run_legacy(legacy, bridge, max_items=1, parallel=1)

        assert bridge.items() == ["SEC-001"] and len(rounds) == 1
        assert result["chain"]["stop"] == "no_progress" and result["chain"]["open_items"] == 1
        done = [m for m in _sent(_no_real_messenger_sends) if "Backlog zinciri bitti" in m]
        assert len(done) == 1 and "hiçbir madde tamamlanmadı; 1 açık madde duruyor" in done[0]

    @pytest.mark.asyncio
    async def test_infra_failure_ends_the_chain(self, legacy, _no_real_messenger_sends):
        """İkinci koşu altyapı hatasıyla (Bridge 401) biterse üçüncüsü başlamaz;
        madde sayaca yazılmaz, zincir 'arıza' nedeniyle durur."""
        legacy.backlog.write_text("- [ ] SEC-001 İlk iş\n", encoding="utf-8")

        def on_item(item_id: str) -> None:
            if item_id == "SEC-001":
                _append(legacy.backlog, "- [ ] SEC-002 Takip")
                _append(legacy.backlog, "- [ ] SEC-003 Takip")

        bridge = ScriptedBridge(on_item, statuses={"SEC-002": 401})
        result, rounds = await _run_legacy(legacy, bridge, parallel=1)

        assert bridge.items() == ["SEC-001", "SEC-002"] and len(rounds) == 2
        text = legacy.backlog.read_text(encoding="utf-8")
        assert "- [ ] SEC-002" in text and "- [ ] SEC-003" in text and "başarısız)" not in text
        assert result["chain"]["stop"] == "fault" and "401" in result["chain"]["detail"]
        assert (result["completed"], result["skipped"]) == (1, 2)
        done = [m for m in _sent(_no_real_messenger_sends) if "Backlog zinciri bitti" in m]
        assert len(done) == 1 and "arızayla bitti" in done[0] and "401" in done[0]

    @pytest.mark.asyncio
    async def test_infra_failure_in_first_run_does_not_continue(self, legacy):
        legacy.backlog.write_text("- [ ] SEC-001 Bir\n- [ ] SEC-002 İki\n", encoding="utf-8")
        bridge = ScriptedBridge(statuses={"SEC-001": 500})

        result, rounds = await _run_legacy(legacy, bridge, max_items=1, parallel=1)

        assert len(rounds) == 1 and result["chain"]["stop"] == "fault"

    @pytest.mark.asyncio
    async def test_user_cancel_ends_the_chain(self, legacy):
        """İptal edilen koşudan sonra yenisi başlamaz (yeni madde açılmış olsa da)."""
        from backend.guards.runtime_state import request_backlog_cancel

        legacy.backlog.write_text("- [ ] SEC-001 İlk iş\n", encoding="utf-8")

        def on_item(_item_id: str) -> None:
            _append(legacy.backlog, "- [ ] SEC-002 Takip")
            request_backlog_cancel(_PROJECT_ID)

        bridge = ScriptedBridge(on_item)
        result, rounds = await _run_legacy(legacy, bridge, parallel=1)

        assert bridge.items() == ["SEC-001"] and len(rounds) == 1
        assert result["chain"]["stop"] == "cancelled"
        assert "- [ ] SEC-002" in legacy.backlog.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_dry_run_never_chains(self, legacy):
        """Kuru çalışma + adet sınırı: yalnız sınır kadar madde işaretlenir."""
        legacy.backlog.write_text("- [ ] SEC-001 Bir\n- [ ] SEC-002 İki\n", encoding="utf-8")
        bridge = ScriptedBridge()

        result, rounds = await _run_legacy(legacy, bridge, max_items=1, parallel=1, dry_run=True)

        assert len(rounds) == 1 and bridge.calls == []
        text = legacy.backlog.read_text(encoding="utf-8")
        assert "- [x] SEC-001" in text and "- [ ] SEC-002" in text
        assert "chain" not in result

    @pytest.mark.asyncio
    async def test_archived_backlog_file_means_no_items(self, legacy, tmp_path):
        """BACKLOG.md dışı dosya bitince arşive taşınır — zincir 'madde kalmadı' ile durur."""
        other = legacy.root / "SEC_BACKLOG.md"
        other.write_text("- [ ] SEC-001 Tek iş\n", encoding="utf-8")
        bridge = ScriptedBridge()

        result, rounds = await _run_legacy(legacy, bridge, parallel=1, backlog_path=str(other))

        assert len(rounds) == 1 and result["chain"]["stop"] == "no_items"
        assert (legacy.root / "backlog_dones" / "SEC_BACKLOG.md").exists()

    @pytest.mark.asyncio
    async def test_empty_backlog_is_a_plain_single_run(self, legacy, _no_real_messenger_sends):
        legacy.backlog.write_text("- [x] SEC-001 Bitmiş\n", encoding="utf-8")

        result, rounds = await _run_legacy(legacy, ScriptedBridge(), parallel=1)

        assert len(rounds) == 1 and result["total"] == 0
        assert result["chain"]["stop"] == "no_items" and result["chain"]["auto_continues"] == 0
        assert _sent(_no_real_messenger_sends) == []


# ═════════════════════════════════════════════════════════════════════════════
# Runner bütünleşik — worktree modu (paralel = 2): madde kuyruğundan yeni madde
# ═════════════════════════════════════════════════════════════════════════════

class TestWorktreeChain:
    @pytest.mark.asyncio
    async def test_queued_follow_up_item_runs_in_a_second_worktree_run(self, tmp_path, _no_real_messenger_sends):
        """Madde kuyruğa takip maddesi yazar → koşu sonunda BACKLOG'a girer → ikinci
        koşu aynı paralel ile, temiz ana checkout'ta, yeni worktree'lerde yürür."""
        import os

        projects = Path(os.path.realpath(tmp_path)) / "projects"
        projects.mkdir()
        repo = _make_repo(projects, "- [ ] [A-1] İlk iş\n- [ ] [A-2] İkinci iş\n")
        settings = _settings(projects_dir=str(projects), backlog_worktree_enabled=True)
        lifecycle = MagicMock()
        lifecycle.start_run = AsyncMock(side_effect=["run-1", "run-2", "run-3"])
        lifecycle.mark_running = AsyncMock()
        lifecycle.mark_completed = AsyncMock()
        lifecycle.mark_failed = AsyncMock()
        lifecycle.mark_cancelled = AsyncMock()  # EXEC-RUN-CANCELLED-1
        env = SimpleNamespace(projects=projects, settings=settings)

        bridge = FakeBridge(edit_agent(
            {"A-1": {"a1.txt": "bir\n"}, "A-2": {"a2.txt": "iki\n"}, "A-3": {"a3.txt": "üç\n"}},
            queue={"A-1": {"backlog.md": "## 🟠 Yüksek\n\n- [ ] [A-3] A-1'in açtığı takip maddesi\n"}},
        ))
        project = {"path": str(repo), "id": _PROJECT_ID, "name": _PROJECT_ID}
        with patch(f"{_RUNNER}.project_get", new=AsyncMock(return_value=project)), \
             patch(f"{_RUNNER}.AgentLifecycleManager", return_value=lifecycle), \
             patch(f"{_RUNNER}.get_settings", return_value=settings), \
             patch(f"{_RUNNER}._progress_file_path", return_value=tmp_path / "progress.json"), \
             patch(f"{_RUNNER}.httpx.AsyncClient", side_effect=bridge.client):
            result = await BacklogExecutorAgent().run(_PROJECT_ID, parallel=2)

        assert sorted(bridge.item_calls()) == ["A-1", "A-2", "A-3"]
        assert lifecycle.start_run.await_count == 2
        metas = [c.kwargs["metadata"] for c in lifecycle.start_run.await_args_list]
        assert [m["parallel"] for m in metas] == [2, 2]
        assert [m["worktree_mode"] for m in metas] == [True, True]
        assert [m["chain_run"] for m in metas] == [1, 2]

        text = _backlog(repo)
        for item_id in ("A-1", "A-2", "A-3"):
            assert f"- [x] [{item_id}]" in text
        for name in ("a1.txt", "a2.txt", "a3.txt"):
            assert (repo / name).exists()
        _assert_clean(repo)
        _assert_no_worktrees(env, repo)

        assert (result["total"], result["completed"]) == (3, 3)
        assert result["worktree_mode"] is True and result["unmerged_branches"] == []
        assert result["chain"]["auto_continues"] == 1 and result["chain"]["stop"] == "no_items"
        assert sum("Otomatik devam 1/3" in m for m in _sent(_no_real_messenger_sends)) == 1


# ═════════════════════════════════════════════════════════════════════════════
# Yüzeyler: Telegram komutu, durum satırı, rcc job özeti, istek modelleri
# ═════════════════════════════════════════════════════════════════════════════

class _PostRecorder:
    """`httpx.AsyncClient` yerine: sihirbazın iç uca attığı POST gövdelerini kaydeder."""

    def __init__(self, status_code: int = 200):
        self.bodies: list[dict] = []
        self.status_code = status_code

    def client(self, *_args, **_kwargs):
        recorder = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def post(self, url, json=None):
                recorder.bodies.append({"url": url, **json})
                return MagicMock(status_code=recorder.status_code, text="")

        return _Client()


def _wizard_session(**params) -> dict:
    """Sihirbazın düşünme adımına gelmiş oturumu (paralel/model/efor seçilmiş)."""
    base = {"project_id": "demo", "prefix": "SEC", "max_items": 8, "dry_run": False,
            "parallel": 3, "model": "opus5", "effort": "max"}
    base.update(params)
    return {"lang": "tr", "_pending_parallel": {"cmd": "backlog", "params": base}}


def _menu_settings(max_setting: int = 3):
    return patch("backend.config.get_settings",
                 return_value=SimpleNamespace(backlog_auto_continue_max=max_setting))


class TestWizardStep:
    """Başlatma sihirbazı: … → düşünme → "otomatik devam edilsin mi?" → başlat."""

    @pytest.mark.asyncio
    async def test_thinking_answer_leads_to_the_auto_continue_question(self, _no_real_messenger_sends):
        from backend.features import menu

        session = _wizard_session()
        posts = _PostRecorder()
        with _menu_settings(3), patch("httpx.AsyncClient", side_effect=posts.client):
            await menu._hp_backlog_thinking_select("owner", "on", session)

        assert posts.bodies == []                                   # henüz başlatılmadı
        assert session["_pending_parallel"]["params"]["thinking"] is True
        messenger = _no_real_messenger_sends
        text, sections = messenger.send_list.await_args.args[1:3]
        assert text.startswith("🔁 Koşu bitince açık madde kalırsa otomatik devam edilsin mi?")
        assert sections[0]["title"] == "Otomatik devam"
        assert [(r["id"], r["title"]) for r in sections[0]["rows"]] == [
            ("backlogcont_0", "Hayır"),
            ("backlogcont_1", "Evet, en çok 1 kez"),
            ("backlogcont_2", "Evet, en çok 2 kez"),
            ("backlogcont_3", "Evet, en çok 3 kez ★"),
        ]

    @pytest.mark.asyncio
    async def test_options_stop_at_the_configured_cap(self, _no_real_messenger_sends):
        from backend.features import menu

        with _menu_settings(2):
            await menu._hp_backlog_thinking_select("owner", "off", _wizard_session())

        rows = _no_real_messenger_sends.send_list.await_args.args[2][0]["rows"]
        assert [r["id"] for r in rows] == ["backlogcont_0", "backlogcont_1", "backlogcont_2"]
        assert rows[-1]["title"].endswith("★")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("suffix", "value", "label"), [
        ("0", 0, "🔁 Otomatik devam: kapalı"),
        ("1", 1, "🔁 Otomatik devam: en çok 1 kez"),
        ("2", 2, "🔁 Otomatik devam: en çok 2 kez"),
        ("3", 3, "🔁 Otomatik devam: en çok 3 kez"),
    ])
    async def test_each_option_carries_its_value_into_the_run_settings(
        self, _no_real_messenger_sends, suffix, value, label,
    ):
        """Seçim, koşunun diğer başlangıç ayarlarıyla birlikte iç uca gider ve
        başlangıç mesajında görünür."""
        from backend.features import menu
        from backend.routers.internal_router import BacklogExecuteRequest

        session = _wizard_session(thinking=True)
        posts = _PostRecorder()
        with _menu_settings(3), patch("httpx.AsyncClient", side_effect=posts.client):
            await menu._hp_backlog_auto_continue_select("owner", suffix, session)

        assert len(posts.bodies) == 1
        body = posts.bodies[0]
        assert body.pop("url").endswith("/internal/backlog/execute")
        assert body == {
            "project_id": "demo", "prefix": "SEC", "max_items": 8, "dry_run": False,
            "parallel": 3, "model": "opus5", "effort": "max", "thinking": True,
            "auto_continue": value,
        }
        assert BacklogExecuteRequest(**body).auto_continue == value   # uç bu gövdeyi kabul ediyor
        assert "_pending_parallel" not in session
        launched = _no_real_messenger_sends.send_text.await_args.args[1]
        assert "Backlog başlatıldı" in launched and launched.endswith(label)

    @pytest.mark.asyncio
    async def test_all_files_selection_sends_the_choice_with_every_file(self, _no_real_messenger_sends):
        from backend.features import menu

        session = _wizard_session(thinking=False)
        session["_pending_parallel"]["_all_backlog_files"] = ["/p/A_BACKLOG.md", "/p/B_BACKLOG.md"]
        posts = _PostRecorder()
        with _menu_settings(3), patch("httpx.AsyncClient", side_effect=posts.client):
            await menu._hp_backlog_auto_continue_select("owner", "2", session)

        assert [(b["backlog_path"], b["auto_continue"]) for b in posts.bodies] == [
            ("/p/A_BACKLOG.md", 2), ("/p/B_BACKLOG.md", 2),
        ]

    @pytest.mark.asyncio
    async def test_choice_above_the_cap_is_clamped(self, _no_real_messenger_sends):
        """Bayat bir düğme (ayar sonradan düşürülmüş) tavanı aşamaz."""
        from backend.features import menu

        posts = _PostRecorder()
        with _menu_settings(1), patch("httpx.AsyncClient", side_effect=posts.client):
            await menu._hp_backlog_auto_continue_select("owner", "3", _wizard_session(thinking=True))

        assert posts.bodies[0]["auto_continue"] == 1

    @pytest.mark.asyncio
    async def test_setting_zero_skips_the_question(self, _no_real_messenger_sends):
        """BACKLOG_AUTO_CONTINUE_MAX=0 → hiç sorulmaz, koşu devamsız başlatılır."""
        from backend.features import menu

        posts = _PostRecorder()
        with _menu_settings(0), patch("httpx.AsyncClient", side_effect=posts.client):
            await menu._hp_backlog_thinking_select("owner", "on", _wizard_session())

        _no_real_messenger_sends.send_list.assert_not_called()
        assert posts.bodies[0]["auto_continue"] == 0
        assert _no_real_messenger_sends.send_text.await_args.args[1].endswith("🔁 Otomatik devam: kapalı")

    @pytest.mark.asyncio
    async def test_dry_run_skips_the_question(self, _no_real_messenger_sends):
        """Kuru çalışma zincirlenmez: soru sorulmaz, başlangıç mesajında satır yok."""
        from backend.features import menu

        posts = _PostRecorder()
        with _menu_settings(3), patch("httpx.AsyncClient", side_effect=posts.client):
            await menu._hp_backlog_thinking_select("owner", "off", _wizard_session(dry_run=True))

        _no_real_messenger_sends.send_list.assert_not_called()
        assert posts.bodies[0]["auto_continue"] == 0 and posts.bodies[0]["dry_run"] is True
        assert "Otomatik devam" not in _no_real_messenger_sends.send_text.await_args.args[1]

    @pytest.mark.asyncio
    async def test_answer_without_a_pending_run_is_rejected(self, _no_real_messenger_sends):
        from backend.features import menu

        posts = _PostRecorder()
        with _menu_settings(3), patch("httpx.AsyncClient", side_effect=posts.client):
            await menu._hp_backlog_auto_continue_select("owner", "3", {"lang": "tr"})

        assert posts.bodies == []
        assert "Bekleyen işlem yok" in _no_real_messenger_sends.send_text.await_args.args[1]

    def test_button_prefix_is_routed_before_the_generic_backlog_prefix(self):
        from backend.features import menu

        prefixes = [prefix for prefix, _handler in menu._PREFIX]
        assert prefixes.index("backlogcont_") < prefixes.index("backlog_")
        handler = dict(menu._PREFIX)["backlogcont_"]
        assert handler is menu._hp_backlog_auto_continue_select


class TestSurfaces:
    def test_status_line_shows_chain_only_after_an_auto_continue(self):
        from backend.guards.commands.backlog_cmd import BacklogCommand

        assert BacklogCommand._chain_line("tr", {}) == ""
        assert BacklogCommand._chain_line("tr", {"chain": {"auto_continues": 0}}) == ""
        line = BacklogCommand._chain_line("tr", {"chain": {
            "auto_continues": 2, "max_auto_continues": 3,
            "totals": {"completed": 5, "total": 6, "failed": 1},
        }})
        assert "Otomatik devam 2/3" in line and "5/6 tamamlandı" in line and "1 başarısız" in line

    def test_running_block_counts_items_waiting_to_merge(self):
        from backend.guards.commands.backlog_cmd import BacklogCommand
        lines = BacklogCommand._render_running_block("tr", {
            "project_id": "p", "total_items": 28, "completed": 14, "pending_merge": ["A-1", "A-2"],
        })
        assert "16/28 item (%57)" in "\n".join(lines)

    def test_running_block_includes_chain_line(self):
        from backend.guards.commands.backlog_cmd import BacklogCommand

        lines = BacklogCommand._render_running_block("tr", {
            "project_id": "demo", "total_items": 4, "completed": 1,
            "chain": {"auto_continues": 1, "max_auto_continues": 3, "totals": {"completed": 2, "total": 2}},
        })
        assert any("Otomatik devam 1/3" in line for line in lines)

    def test_request_models_accept_the_count_parameter(self):
        from backend.routers.internal_router import BacklogExecuteRequest
        from backend.routers.remote_cc._tools import BacklogRunParams

        from pydantic import ValidationError

        for model in (BacklogExecuteRequest, BacklogRunParams):
            assert model(project_id="demo").auto_continue is None          # → ayardaki varsayılan
            for n in (0, 1, 2, 3):
                assert model(project_id="demo", auto_continue=n).auto_continue == n
            assert model(project_id="demo", auto_continue=False).auto_continue == 0
            assert model(project_id="demo", auto_continue=True).auto_continue is None
            for bad in (4, -1, "çok", 1.5):
                with pytest.raises(ValidationError):
                    model(project_id="demo", auto_continue=bad)

    @pytest.mark.asyncio
    async def test_rcc_job_forwards_the_parameter_and_reports_chain(self):
        """Parametreli araç çağrısı: `auto_continue` koşuya aynen gider."""
        from backend.routers.remote_cc import _tools

        params = _tools.BacklogRunParams(project_id="demo", auto_continue=3)
        fake_result = {
            "project_id": "demo", "prefix": "", "total": 9, "completed": 8, "failed": 1,
            "skipped": 0, "run_id": "r", "agent_run_id": "agent-run-4",
            "chain": {"auto_continues": 3, "max_auto_continues": 3, "stop": "limit", "open_items": 2},
        }
        fake_agent_cls = MagicMock()
        fake_agent_cls.return_value.run = AsyncMock(return_value=fake_result)
        update = AsyncMock()

        with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update), \
             patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls), \
             patch.object(_tools._JOB_RUNNER, "claim", new=AsyncMock(return_value=True)):
            await _tools._run_backlog_job("job-1", params)

        assert fake_agent_cls.return_value.run.await_args.kwargs["auto_continue"] == 3
        summary = update.await_args.kwargs["result"]
        assert "completed=8 failed=1 total=9" in summary
        assert "auto_continues=3/3 stop=limit open=2" in summary

    @pytest.mark.asyncio
    async def test_rcc_job_summary_unchanged_for_a_single_run(self):
        from backend.routers.remote_cc import _tools

        fake_result = {
            "project_id": "demo", "prefix": "", "total": 2, "completed": 2, "failed": 0,
            "skipped": 0, "run_id": "r", "agent_run_id": "a",
            "chain": {"auto_continues": 0, "max_auto_continues": 3, "stop": "no_items", "open_items": 0},
        }
        fake_agent_cls = MagicMock()
        fake_agent_cls.return_value.run = AsyncMock(return_value=fake_result)
        update = AsyncMock()

        with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update), \
             patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls), \
             patch.object(_tools._JOB_RUNNER, "claim", new=AsyncMock(return_value=True)):
            await _tools._run_backlog_job("job-1", _tools.BacklogRunParams(project_id="demo"))

        # Parametresiz çağrı: karar ayara kalır (None), özet eski biçiminde.
        assert fake_agent_cls.return_value.run.await_args.kwargs["auto_continue"] is None
        assert update.await_args.kwargs["result"] == "completed=2 failed=0 total=2"

    def test_locales_have_the_same_chain_keys(self):
        from backend.i18n import _LOCALES

        tr = {k for k in _LOCALES["tr"]["backlog"] if k.startswith(("chain_", "status_chain"))}
        en = {k for k in _LOCALES["en"]["backlog"] if k.startswith(("chain_", "status_chain"))}
        assert tr == en and len(tr) == 12   # EXEC-UNFINISHED-LEDGER-1: chain_leftover_list
        assert set(_LOCALES["tr"]["auto_continue"]) == set(_LOCALES["en"]["auto_continue"])
