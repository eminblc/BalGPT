"""EXEC-ITEM-DEPS-1 — bağımlı maddelerin sıraya konması.

Birim: etiket + kalıp ayrıştırma, döngü, çözüm tablosu, adet sınırı, kuyruk, zincir muhasebesi.
Akış: gerçek geçici git deposu + sahte Bridge ile worktree ve seri yol (bkz. `test_backlog_executor_worktree`).
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Collection
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from backend.features.backlog_executor._after_tag import AfterTag, split_after_tag
from backend.features.backlog_executor._auto_continue import (
    ROUND_REPORT_KEY,
    AutoContinuePolicy,
    ChainLedger,
    ChainRound,
    ChainStop,
    RoundOutcome,
)
from backend.features.backlog_executor._dependencies import (
    DependencyResolver,
    declared_dependencies,
    find_cycles,
    limit_items,
    order_by_predecessors,
    prerequisite_ids,
)
from backend.features.backlog_executor._dependency_run import DependencyRun, pump_items
from backend.features.backlog_executor._formats import CheckboxFormat, TableFormat
from backend.features.backlog_executor._progress import ProgressStore
from backend.features.backlog_executor._work_queue import BacklogMergeState
from backend.features.backlog_executor.parser import BacklogParser
from backend.features.backlog_executor.routing import trigger_hint
from backend.features.backlog_executor.runner import BacklogExecutorAgent

# Worktree testlerinin depo / sahte Bridge düzeni; fikstürler de buradan gelir.
from tests import test_backlog_executor_worktree as worktree_tests
from tests.test_backlog_executor_worktree import (
    _RUNNER,
    FakeBridge,
    _assert_clean,
    _assert_no_worktrees,
    _backlog,
    _commit_all,
    _exec_branches,
    _git,
    _make_repo,
    _ok,
    _run,
    _write,
    edit_agent,
)

env = worktree_tests.env
_reset_runtime_state = worktree_tests._reset_runtime_state

_BLOCKED_ANSWER = "Kod bulunamadı, ön koşul sağlanmamış.\nSTATUS: blocked — bağımlılık kodu yok"
_FAILED_ANSWER = "Görev uygulanamadı: beklenen dosya yok, durum raporlandı.\nSTATUS: failed"


def _item(item_id: str, text: str = "", **extra) -> Any:
    return {"item_id": item_id, "text": f"- [ ] [{item_id}] {text}".rstrip(), "line_no": 0,
            "prefix": item_id.split("-")[0], **extra}


def _pending_file(tmp_path: Path, body: str, name: str = "BACKLOG.md") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _resolver(items, merged: Collection[str] = (), **kw) -> DependencyResolver:
    return DependencyResolver(items, lambda dep: dep in merged, **kw)


def _progress(env) -> dict:
    return json.loads(env.progress_file.read_text(encoding="utf-8"))


def _comments(repo: Path) -> str:
    return (repo / "EXECUTORS_COMMENTS.md").read_text(encoding="utf-8")


# ─────────────────────────────────────────────────────────────────────────────
# Etiket
# ─────────────────────────────────────────────────────────────────────────────

class TestAfterTag:

    def test_checkbox_with_model_tag(self, tmp_path):
        path = _pending_file(tmp_path, "## 🟠 Yüksek\n- [ ] [A-002] [@opus/high] [after:A-001,B-003] **Başlık** — iş\n")
        item = CheckboxFormat().get_pending_items(path)[0]
        assert item["item_id"] == "A-002"
        assert item["after"] == ["A-001", "B-003"]
        assert (item["model_tag"], item["effort_tag"]) == ("opus", "high")
        assert item["text"] == "- [ ] [A-002] **Başlık** — iş"
        assert "after" not in item["text"]

    def test_tag_before_model_tag_and_without_model_tag(self, tmp_path):
        path = _pending_file(
            tmp_path,
            "- [ ] [A-002] [after:A-001] [@sonnet/low] iş\n- [ ] B-002 [after:A-001] düz kimlik\n",
        )
        first, second = CheckboxFormat().get_pending_items(path)
        assert first["after"] == ["A-001"] and first["model_tag"] == "sonnet"
        assert first["text"] == "- [ ] [A-002] iş"
        assert second["after"] == ["A-001"]
        assert second["text"] == "- [ ] B-002 düz kimlik"

    def test_table_format(self, tmp_path):
        path = _pending_file(
            tmp_path,
            "| ID | Başlık |\n|---|---|\n"
            "| A-002 | [@opus/high] [after:A-001, B-003] Başlık | dosya |\n"
            "| C-001 | [after:A-002] Başka | dosya |\n"
            "| D-001 | Etiketsiz | dosya |\n",
        )
        items = TableFormat().get_pending_items(path)
        assert [i["item_id"] for i in items] == ["A-002", "C-001", "D-001"]
        assert items[0]["after"] == ["A-001", "B-003"] and items[0]["model_tag"] == "opus"
        assert "after" not in items[0]["text"] and "Başlık" in items[0]["text"]
        assert items[1]["after"] == ["A-002"]
        assert "after" not in items[2]

    def test_tag_only_at_head_of_item(self):
        """Metnin ortasındaki `[after:…]` başka maddeyi anlatan açıklama olabilir — etiket değil."""
        text = "- [ ] [A-2] **Belge** — `[after:B-1]` etiketini anlat"
        assert split_after_tag(text, "A-2") == (text, None)

    def test_invalid_tokens_are_kept_apart(self):
        text, tag = split_after_tag("- [ ] [A-2] [after:B-1,b-2,NODIGIT-X] iş", "A-2")
        assert text == "- [ ] [A-2] iş"
        assert tag == AfterTag(ids=("B-1",), invalid=("b-2", "NODIGIT-X"))

    def test_item_id_regex_and_marking_unaffected(self, tmp_path):
        """Etiket dosyada kalır; işaretleme ve ilk-kimlik kuralı bozulmaz."""
        path = _pending_file(tmp_path, "- [ ] [B-2] [after:A-1] iş\n- [ ] [A-1] öncül\n")
        parser = BacklogParser()
        assert [i["item_id"] for i in parser.get_pending_items(path)] == ["B-2", "A-1"]
        assert parser.mark_done(path, "A-1")
        body = path.read_text(encoding="utf-8")
        assert "- [ ] [B-2] [after:A-1] iş\n" in body and "- [x] [A-1] öncül\n" in body


# ─────────────────────────────────────────────────────────────────────────────
# Kalıp
# ─────────────────────────────────────────────────────────────────────────────

class TestPrerequisitePhrase:

    @pytest.mark.parametrize("text,expected", [
        ("Ön koşul: `A-1` kapandı", ["A-1"]),
        ("**Ön koşul:** `A-1` kapandı", ["A-1"]),
        ("**Ön koşul**: `A-1`", ["A-1"]),
        ("ön koşul: `A-1`", ["A-1"]),
        ("Önkoşul: `A-1`", ["A-1"]),
        ("Ön koşullar: `A-1` ve `B-2`, `C-3`", ["A-1", "B-2", "C-3"]),
        ("Depends on: `A-1`", ["A-1"]),
        ("depends-on: `A-1` and `B-2`", ["A-1", "B-2"]),
    ])
    def test_recognised(self, text, expected):
        assert prerequisite_ids(text) == expected

    @pytest.mark.parametrize("text", [
        "Ön koşul: A-1 kapandı",                # ters tırnaksız
        "Ön koşul: `pnpm build` yeşil",         # kimlik değil
        "Ön koşul: `X-PORT` kapandı",           # rakamsız: gerçek kimlik değil
        "Ön koşul: owner'in onayı",              # serbest metin
        "Ön koşul: Stitch onayı, sonra `A-1`",  # kalıp iki noktanın hemen ardında olmalı
        "`A-1` kapanınca başla",                # anahtar yok
        "Ön koşul: `a-1`",                      # küçük harf
    ])
    def test_free_text_never_counts(self, text):
        assert prerequisite_ids(text) == []

    def test_declared_merges_all_sources_in_order(self):
        item = _item("Z-9", "⛔ Önce C-3 birleşmeli. Ön koşul: `B-2`. Bağımlılık: D-4", after=["A-1", "B-2"])
        assert declared_dependencies(item) == ["A-1", "B-2", "C-3", "D-4"]

    def test_trigger_hint_is_independent(self):
        """Tetikleyici metni bağımlılık üretmez; madde ajana yine sorulur (eski davranış)."""
        text = "- [ ] [Z-9] **Tetikleyici:** kullanıcı kararı bekliyor"
        assert trigger_hint(text) != ""
        assert declared_dependencies(_item("Z-9", "**Tetikleyici:** kullanıcı kararı bekliyor")) == []


# ─────────────────────────────────────────────────────────────────────────────
# Çözüm tablosu
# ─────────────────────────────────────────────────────────────────────────────

class TestResolver:

    def test_merged_or_absent_is_no_obstacle(self):
        items = [_item("B-2", after=["A-1"])]
        assert _resolver(items, merged={"A-1"}).verdict("B-2").ready

    def test_selected_dependency_waits(self):
        items = [_item("A-1"), _item("B-2", after=["A-1"])]
        resolver = _resolver(items)
        verdict = resolver.verdict("B-2")
        assert verdict.waiting_on == ("A-1",) and not verdict.ready and not verdict.blocked
        assert resolver.verdict("A-1").ready
        assert resolver.waited == {"B-2"}

    def test_open_but_unselected_is_blocked(self):
        verdict = _resolver([_item("B-2", after=["A-1"])]).verdict("B-2")
        assert "A-1" in verdict.blocked and "seçilmedi" in verdict.blocked

    def test_failed_in_run_blocks_transitively(self):
        items = [_item("A-1"), _item("B-2", after=["A-1"]), _item("C-3", after=["B-2"])]
        resolver = _resolver(items)
        assert resolver.verdict("C-3").waiting_on == ("B-2",)
        resolver.mark_unmerged("A-1")
        assert resolver.verdict("B-2").blocked == "A-1 birleşmedi"
        assert resolver.verdict("C-3").blocked == "B-2 birleşmedi ← A-1 birleşmedi"

    def test_unmerged_from_chain_blocks_with_same_note(self):
        verdict = _resolver([_item("B-2", after=["A-1"])], unmerged={"A-1"}).verdict("B-2")
        assert verdict.blocked == "A-1 birleşmedi"

    def test_cycle_blocks_members_and_dependents_only(self):
        items = [
            _item("A-1", after=["B-2"]), _item("B-2", after=["A-1"]),
            _item("C-3", after=["A-1"]), _item("D-4"),
        ]
        resolver = _resolver(items)
        assert "döngüsü" in resolver.verdict("A-1").blocked
        assert "döngüsü" in resolver.verdict("B-2").blocked
        assert resolver.verdict("C-3").blocked.startswith("A-1 birleşmedi")
        assert resolver.verdict("D-4").ready

    def test_self_dependency_is_a_cycle(self):
        for item in (_item("A-1", after=["A-1"]), _item("A-1", "Ön koşul: `A-1`"), _item("A-1", "Depends on: `A-1`")):
            assert "A-1 → A-1" in _resolver([item]).verdict("A-1").blocked

    def test_old_phrase_self_reference_is_not_a_cycle(self):
        assert _resolver([_item("X-9", "⛔ Önce X-9 birleşmeli")]).verdict("X-9").ready

    def test_cycle_through_merged_item_is_no_cycle(self):
        """Yalnız koşuda seçilenlerin grafiği döngüye bakar; `[x]` öğe döngü kurmaz."""
        assert _resolver([_item("B-2", after=["A-1"])], merged={"A-1"}).verdict("B-2").ready

    def test_invalid_tag_token_blocks(self):
        item = _item("B-2", after=[], after_invalid=["b-1"])
        assert "b-1" in _resolver([item]).verdict("B-2").blocked

    def test_find_cycles_long_path(self):
        cycles = find_cycles({"A": ["B"], "B": ["C"], "C": ["A"], "D": ["A"], "E": []})
        assert set(cycles) == {"A", "B", "C"}
        path = cycles["A"]
        assert path[0] == path[-1] and set(path) == {"A", "B", "C"}

    def test_in_run_recovered_branch_waits(self):
        resolver = _resolver([_item("B-2", after=["R-1"])], in_run=["R-1"])
        assert resolver.verdict("B-2").waiting_on == ("R-1",)

    def test_order_uses_tag(self):
        items = [_item("B-2", after=["A-1"]), _item("Z-9"), _item("A-1")]
        assert [i["item_id"] for i in order_by_predecessors(items)] == ["A-1", "B-2", "Z-9"]


class TestLimit:

    def test_blocked_item_does_not_eat_the_limit(self):
        items = [_item("B-2", after=["Q-7"]), _item("C-3"), _item("D-4")]
        limited = limit_items(items, 1, lambda _d: False)
        assert [i["item_id"] for i in limited] == ["B-2", "C-3"]

    def test_plain_backlog_is_a_simple_cut(self):
        items = [_item(f"A-{n}") for n in range(1, 5)]
        assert [i["item_id"] for i in limit_items(items, 2, lambda _d: False)] == ["A-1", "A-2"]

    def test_predecessor_is_never_cut_from_its_dependent(self):
        items = order_by_predecessors([_item("B-2", after=["A-1"]), _item("A-1")])
        assert [i["item_id"] for i in limit_items(items, 1, lambda _d: False)] == ["A-1"]


class TestMergeState:

    def test_states(self, tmp_path):
        path = _pending_file(tmp_path, (
            "## Yüksek\n- [x] [A-1] bitti\n- [ ] [B-2] açık\n- [~] [C-3] sürüyor\n- [!] [D-4] kilitli\n"
            "- [~] [E-5] iş ⏸ birleştirme bekliyor: exec/x/E-5\n"
            "- [x] [F-6] iş ⚠️ birleştirilemedi: exec/x/F-6\n"
        ))
        state = BacklogMergeState(path)
        assert state.is_merged("A-1") and state.is_merged("YOK-1")
        for open_id in ("B-2", "C-3", "D-4", "E-5", "F-6"):
            assert not state.is_merged(open_id), open_id

    def test_table_rows(self, tmp_path):
        path = _pending_file(tmp_path, (
            "## Yüksek\n| A-1 | iş |\n| 🔄B-2 | iş |\n## ✅ Tamamlandı\n| C-3 | bitti |\n"
        ))
        state = BacklogMergeState(path)
        assert not state.is_merged("A-1") and not state.is_merged("B-2")
        assert state.is_merged("C-3") and state.is_merged("YOK-1")

    def test_rereads_when_file_changes(self, tmp_path):
        path = _pending_file(tmp_path, "- [ ] [A-1] iş\n")
        state = BacklogMergeState(path)
        assert not state.is_merged("A-1")
        BacklogParser().mark_done(path, "A-1")
        assert state.is_merged("A-1")

    def test_missing_file_is_not_merged(self, tmp_path):
        assert not BacklogMergeState(tmp_path / "yok.md").is_merged("A-1")


# ─────────────────────────────────────────────────────────────────────────────
# Kuyruk + DependencyRun
# ─────────────────────────────────────────────────────────────────────────────

async def _next_id(queue) -> str:
    claim = await queue.claim()
    assert claim.item is not None
    return claim.item["item_id"]


def _dep_run(tmp_path, items, merged: set[str]) -> DependencyRun:
    return DependencyRun(
        DependencyResolver(items, lambda dep: dep in merged),
        file_lock=asyncio.Lock(), progress=ProgressStore(tmp_path / "p.json", {}), comments_path=None,
    )


class TestQueueWithPolicy:

    async def test_released_item_moves_ahead_of_plain_ones(self, tmp_path):
        items = [_item("X-1"), _item("P-1"), _item("P-2"), _item("D-1", after=["X-1"])]
        merged: set[str] = set()
        deps = _dep_run(tmp_path, items, merged)
        await deps.open(items)
        queue = deps.queue(items)
        assert await _next_id(queue) == "X-1"
        merged.add("X-1")
        await queue.finished("X-1")
        assert await _next_id(queue) == "D-1"
        assert await _next_id(queue) == "P-1"

    async def test_slots_do_not_idle_behind_waiting_item(self, tmp_path):
        items = [_item("X-1"), _item("D-1", after=["X-1"]), _item("D-2", after=["X-1"]), _item("P-1")]
        merged: set[str] = set()
        deps = _dep_run(tmp_path, items, merged)
        queue = deps.queue(items)
        assert await _next_id(queue) == "X-1"
        assert await asyncio.wait_for(_next_id(queue), 1) == "P-1"
        waiter = asyncio.create_task(_next_id(queue))
        await asyncio.sleep(0.01)
        assert not waiter.done()     # yalnız bekleyen kaldı: slot bekler, ajan başlamaz

        merged.add("X-1")
        await deps.finished(queue, "X-1", merged=True)
        assert await asyncio.wait_for(waiter, 1) == "D-1"

    async def test_blocked_leaves_queue_without_skipped(self, tmp_path):
        items = [_item("X-1"), _item("D-1", after=["X-1"]), _item("D-2", after=["D-1"])]
        deps = _dep_run(tmp_path, items, set())
        queue = deps.queue(items)
        assert await _next_id(queue) == "X-1"
        await deps.finished(queue, "X-1", merged=False)
        claim = await queue.claim()
        assert claim.item is None and claim.skipped == []
        assert set(deps.blocked_ids) == {"D-1", "D-2"}
        assert deps.dispatched_ids(items) == []

    async def test_parked_dependency_waits_for_the_merge_decision(self, tmp_path):
        """EXEC-MERGE-WORKER-1: dal birleştirme çalışanındayken madde "koşuyor" sayılır; karar gelince sürer."""
        items = [_item("X-1"), _item("D-1", after=["X-1"])]
        merged: set[str] = set()
        deps = _dep_run(tmp_path, items, merged)
        queue = deps.queue(items)
        await queue.claim()
        waiter = asyncio.create_task(_next_id(queue))
        await asyncio.sleep(0.01)
        assert not waiter.done() and deps.blocked_ids == ()   # atlanmadı, engellenmedi: bekliyor

        merged.add("X-1")
        await deps.finished(queue, "X-1", merged=True)
        assert await asyncio.wait_for(waiter, 1) == "D-1"

    async def test_pump_counts_and_blocks_serially(self, tmp_path):
        items = [_item("X-1"), _item("D-1", after=["X-1"]), _item("P-1")]
        deps = _dep_run(tmp_path, items, set())
        seen: list[str] = []

        async def execute(item):
            seen.append(item["item_id"])
            return item["item_id"] != "X-1"

        results = await pump_items(deps, items, 1, execute, stop=lambda: False)
        assert seen == ["X-1", "P-1"]
        assert results == {"X-1": False, "P-1": True}
        assert deps.blocked_ids == ("D-1",)

    async def test_pump_survives_item_exception(self, tmp_path):
        items = [_item("X-1"), _item("P-1")]
        deps = _dep_run(tmp_path, items, set())

        async def execute(item):
            if item["item_id"] == "X-1":
                raise RuntimeError("patladı")
            return True

        results = await pump_items(deps, items, 1, execute, stop=lambda: False)
        assert isinstance(results["X-1"], RuntimeError) and results["P-1"] is True

    def test_no_dependencies_means_no_progress_fields(self, tmp_path):
        items = [_item("A-1"), _item("A-2")]
        store = ProgressStore(tmp_path / "p.json", {})
        deps = DependencyRun(
            DependencyResolver(items, lambda _d: True), file_lock=asyncio.Lock(), progress=store, comments_path=None,
        )

        async def go():
            assert await deps.open(items) == items
            await deps.publish(["A-1"])
            await deps.close()

        asyncio.run(go())
        assert store.snapshot() == {}
        assert deps.summary_lines(lambda *a, **k: "x", "tr", dry_run=True) == []


# ─────────────────────────────────────────────────────────────────────────────
# Zincir muhasebesi
# ─────────────────────────────────────────────────────────────────────────────

def _report(item_ids, agent_blocked=None) -> dict:
    report: dict = {"item_ids": item_ids, "fault": ""}
    if agent_blocked:
        report["agent_blocked"] = agent_blocked
    return {"total": len(item_ids), "completed": 1, "failed": 0, "skipped": 0, ROUND_REPORT_KEY: report}


class TestChainLedger:

    def test_stamp_carries_agent_blocked_only_when_present(self):
        chain_round = ChainRound(chain_id="abc", tracked=True)
        plain: dict = {}
        chain_round.stamp(plain, ["A-1"])
        assert plain[ROUND_REPORT_KEY] == {"item_ids": ["A-1"], "fault": ""}
        marked: dict = {}
        chain_round.stamp(marked, ["A-1"], agent_blocked={"A-1": ["X-1"]})
        assert marked[ROUND_REPORT_KEY]["agent_blocked"] == {"A-1": ["X-1"]}

    def test_undispatched_item_is_not_unfinished(self):
        ledger = ChainLedger(3)
        ledger.next_round()
        ledger.record(_report(["X-1"]))
        ledger.settle(["D-1"])   # D-1 açık ama ajan almadı
        assert ledger.unfinished == frozenset()

    def test_agent_blocked_released_when_dependency_merged_in_chain(self):
        ledger = ChainLedger(3)
        ledger.next_round()
        ledger.record(_report(["X-1", "D-1"], agent_blocked={"D-1": ["X-1"]}))
        ledger.settle(["D-1"])
        assert ledger.unfinished == {"D-1"}
        assert ledger.blocked_dependencies() == {"X-1"}
        assert ledger.release_blocked({"X-1"}) == ["D-1"]
        assert ledger.unfinished == frozenset()
        assert ledger.next_round().exclude == frozenset()

    def test_not_released_until_dependency_merged(self):
        ledger = ChainLedger(3)
        ledger.next_round()
        ledger.record(_report(["X-1", "D-1"], agent_blocked={"D-1": ["X-1"]}))
        ledger.settle(["D-1", "X-1"])
        assert ledger.release_blocked(set()) == []
        assert ledger.unfinished == {"D-1", "X-1"}

    def test_dependency_merged_before_chain_does_not_release(self):
        """Bağımlılık zincirden önce birleşmişse engelin nedeni o değildir."""
        ledger = ChainLedger(3)
        ledger.next_round()
        ledger.record(_report(["D-1"], agent_blocked={"D-1": ["OLD-1"]}))
        ledger.settle(["D-1"])
        assert ledger.release_blocked({"OLD-1"}) == []
        assert ledger.unfinished == {"D-1"}

    def test_released_at_most_once_per_chain(self):
        ledger = ChainLedger(3)
        ledger.next_round()
        ledger.record(_report(["X-1", "D-1"], agent_blocked={"D-1": ["X-1"]}))
        ledger.settle(["D-1"])
        ledger.release_blocked({"X-1"})
        ledger.next_round()
        ledger.record(_report(["D-1"], agent_blocked={"D-1": ["X-1"]}))
        ledger.settle(["D-1"])
        assert ledger.blocked_dependencies() == set()
        assert ledger.release_blocked({"X-1"}) == []
        assert ledger.unfinished == {"D-1"}

    def test_policy_stuck_items_are_no_reason_to_continue(self):
        policy = AutoContinuePolicy(3)
        done = policy.decide(RoundOutcome(completed=1), pending=["D-1"], unfinished=(), continues_done=0, stuck=["D-1"])
        assert done.stop is ChainStop.ONLY_UNFINISHED and done.leftover == 1
        go = policy.decide(RoundOutcome(completed=1), pending=["D-1", "P-1"], unfinished=(), continues_done=0, stuck=["D-1"])
        assert go.proceed and go.open_items == 1 and go.leftover == 1


# ─────────────────────────────────────────────────────────────────────────────
# Akış — worktree modu
# ─────────────────────────────────────────────────────────────────────────────

def _lines(*ids_with_tail: str) -> str:
    return "".join(f"- [ ] [{entry}\n" for entry in ids_with_tail)


async def _until_merged(repo: Path, item_id: str) -> None:
    """Sahte ajan: başka maddenin dalı taban dala girene dek bekle (çakışmayı belirlenimli kılar)."""
    async def poll() -> None:
        while f"- [x] [{item_id}]" not in _backlog(repo):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 20)


class TestWorktreeFlow:

    async def test_last_run_scenario_x_and_ten_dependents_on_eight_slots(self, env):
        """Son koşunun senaryosu: önce X, birleşince 10 bağımlı — boşa ajan yok, slotlar dolu."""
        dependents = [f"D-{n}" for n in range(1, 11)]
        repo = _make_repo(env.projects, _lines(
            *(f"{d}] [@opus/high] Ön koşul: `X-1` kapandı — iş" for d in dependents), "X-1] kök iş",
        ))
        env.settings.backlog_worktree_max_slots = 8
        running = 0
        peak_after_x = 0
        order: list[str] = []
        release = asyncio.Event()

        async def handle(body):
            nonlocal running, peak_after_x
            item_id = body["session_id"].removeprefix("executor_")
            wt = Path(body["project_path"])
            order.append(item_id)
            if item_id == "X-1":
                _write(wt / "kok.txt", "X\n")
                _commit_all(wt, "feat: X-1")
                return _ok(item_id)
            # Bağımlı başladığında X'in kodu kendi dalında olmalı.
            assert (wt / "kok.txt").exists(), f"{item_id}: bağımlılığın kodu yok"
            running += 1
            peak_after_x = max(peak_after_x, running)
            if peak_after_x >= 8:
                release.set()
            await asyncio.wait_for(release.wait(), 20)
            _write(wt / f"{item_id}.txt", "D\n")
            _commit_all(wt, f"feat: {item_id}")
            running -= 1
            return _ok(item_id)

        bridge = FakeBridge(handle)
        with patch(f"{_RUNNER}.clamp_backlog_parallel", side_effect=lambda n: n):
            result = await _run(env, repo, bridge, parallel=8)

        assert order[0] == "X-1"
        assert sorted(order[1:]) == sorted(dependents)
        assert len(order) == 11                     # hiç boşa ajan yok
        assert peak_after_x == 8                    # birleşince 8 slot birden doldu
        assert (result["completed"], result["failed"], result["skipped"]) == (11, 0, 0)
        assert "blocked" not in result
        assert result["dependency_waited"] == 10
        assert "ENGELLİ" not in _comments(repo)
        text = _backlog(repo)
        assert "- [x] [X-1]" in text and all(f"- [x] [{d}]" in text for d in dependents)
        progress = _progress(env)
        assert progress["dependency_waited"] == 10 and progress["waiting_on"] == {}
        assert progress["dependency_plan"]["order"][0] == "X-1"
        _assert_no_worktrees(env, repo)

    async def test_waiting_on_is_visible_while_dependency_runs(self, env):
        repo = _make_repo(env.projects, _lines("B-2] [after:A-1] iş", "A-1] kök"))
        snapshots: list[tuple] = []

        async def handle(body):
            item_id = body["session_id"].removeprefix("executor_")
            snapshots.append((item_id, _progress(env).get("waiting_on")))
            return _ok(item_id)

        await _run(env, repo, FakeBridge(handle), parallel=2)
        assert snapshots[0] == ("A-1", {"B-2": ["A-1"]})
        assert snapshots[1] == ("B-2", {})

    async def test_free_slot_runs_unrelated_item_while_dependent_waits(self, env):
        repo = _make_repo(env.projects, _lines("A-1] kök", "B-2] [after:A-1] bağımlı", "C-3] serbest"))
        free_started = asyncio.Event()
        order: list[str] = []

        async def handle(body):
            item_id = body["session_id"].removeprefix("executor_")
            order.append(item_id)
            if item_id == "A-1":
                await asyncio.wait_for(free_started.wait(), 10)   # C-3 başlamadan A-1 bitmez
            if item_id == "C-3":
                free_started.set()
            return _ok(item_id)

        result = await _run(env, repo, FakeBridge(handle), parallel=2)
        assert order == ["A-1", "C-3", "B-2"]
        assert result["completed"] == 3

    async def test_failed_dependency_blocks_chain_without_agents_or_counter(self, env):
        repo = _make_repo(env.projects, _lines(
            "A-1] kök", "B-2] [after:A-1] orta", "C-3] Ön koşul: `B-2` son", "E-5] serbest",
        ))

        async def handle(body):
            item_id = body["session_id"].removeprefix("executor_")
            return _FAILED_ANSWER if item_id == "A-1" else _ok(item_id)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert sorted(bridge.item_calls()) == ["A-1", "E-5"]
        assert (result["completed"], result["failed"], result["skipped"], result["blocked"]) == (1, 1, 2, 2)
        assert result["dependency_blocked"] == ["B-2", "C-3"]
        text = _backlog(repo)
        assert "- [ ] [A-1] kök (1/3 başarısız)" in text
        assert "- [ ] [B-2] [after:A-1] orta\n" in text          # sayaç yok, satır aynen
        assert "- [ ] [C-3] Ön koşul: `B-2` son\n" in text
        comments = _comments(repo)
        assert "- [B-2] ENGELLİ: A-1 birleşmedi" in comments
        assert "- [C-3] ENGELLİ: B-2 birleşmedi ← A-1 birleşmedi" in comments
        progress = _progress(env)
        assert {e["item"] for e in progress["dependency_blocked"]} == {"B-2", "C-3"}
        _assert_clean(repo)

    async def test_unselected_dependency_blocks_without_agent(self, env):
        repo = _make_repo(env.projects, _lines("FE-1] [after:BE-1] ön yüz", "BE-1] arka yüz", "FE-2] serbest"))
        bridge = FakeBridge(edit_agent({}))

        result = await _run(env, repo, bridge, parallel=2, prefix="FE")

        assert bridge.item_calls() == ["FE-2"]
        assert result["dependency_blocked"] == ["FE-1"]
        assert "- [FE-1] ENGELLİ: BE-1 açık ama bu koşuda seçilmedi" in _comments(repo)
        assert "- [ ] [FE-1] [after:BE-1] ön yüz\n" in _backlog(repo)

    async def test_dependency_in_deferred_section_blocks(self, env):
        repo = _make_repo(env.projects, _lines("B-2] [after:USER-1] iş"))
        bridge = FakeBridge(edit_agent({}))

        result = await _run(env, repo, bridge, parallel=2)

        assert bridge.item_calls() == []
        assert result["dependency_blocked"] == ["B-2"]
        assert (result["completed"], result["skipped"]) == (0, 1)
        _assert_no_worktrees(env, repo)      # ajan alacak madde yok: kurulum da yok
        _assert_clean(repo)

    async def test_archived_or_done_dependency_is_no_obstacle(self, env):
        repo = _make_repo(env.projects, _lines("B-2] [after:YOK-9,D-1] iş") + "- [x] [D-1] bitti\n")
        bridge = FakeBridge(edit_agent({}))
        result = await _run(env, repo, bridge, parallel=2)
        assert bridge.item_calls() == ["B-2"] and result["completed"] == 1
        assert "dependency_waited" not in result

    async def test_cycle_detected_at_start_and_run_continues(self, env):
        repo = _make_repo(env.projects, _lines(
            "A-1] [after:B-2] bir", "B-2] [after:A-1] iki", "S-1] [after:S-1] kendine", "C-3] serbest",
        ))
        bridge = FakeBridge(edit_agent({}))

        result = await _run(env, repo, bridge, parallel=2)

        assert bridge.item_calls() == ["C-3"]
        assert result["completed"] == 1
        assert set(result["dependency_blocked"]) == {"A-1", "B-2", "S-1"}
        comments = _comments(repo)
        assert "- [A-1] ENGELLİ: bağımlılık döngüsü:" in comments
        assert "- [S-1] ENGELLİ: bağımlılık döngüsü: S-1 → S-1" in comments

    async def test_conflicting_dependency_runs_after_merge_agent_in_same_run(self, env):
        """Birleştirme ajanını bekleyen bağımlılık: "bitti" yetmez; birleşince aynı koşuda koşar."""
        repo = _make_repo(env.projects, _lines("A-1] kök", "P-1] çakışan", "B-2] [after:A-1] bağımlı"))
        order: list[str] = []
        both_running = asyncio.Barrier(2)

        async def handle(body):
            session = body["session_id"]
            if session.startswith("executor_merge_"):
                order.append("MERGE")
                root = Path(body["project_path"])
                branches = _exec_branches(root)
                branch = next(b for b in branches if b.endswith("/A-1"))
                _git(root, "merge", "--no-ff", "-q", "-X", "theirs", "-m", "merge", branch)
                return "Birleştirme tamamlandı, çakışma çözüldü.\nSTATUS: ok"
            item_id = session.removeprefix("executor_")
            order.append(item_id)
            wt = Path(body["project_path"])
            if item_id in ("A-1", "P-1"):
                await both_running.wait()
                if item_id == "A-1":
                    await _until_merged(repo, "P-1")    # P-1 önce birleşsin, A-1 çakışsın
                _write(wt / "ortak.txt", f"{item_id}\n")
            else:
                assert (wt / "ortak.txt").read_text() == "A-1\n"   # bağımlılığın kodu dalda
                _write(wt / "b.txt", "B\n")
            _commit_all(wt, f"feat: {item_id}")
            return _ok(item_id)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert order[-2:] == ["MERGE", "B-2"]
        assert result["completed"] == 3 and "blocked" not in result
        assert "- [x] [B-2]" in _backlog(repo) and "ENGELLİ" not in _comments(repo)
        _assert_no_worktrees(env, repo)

    async def test_merge_failure_blocks_dependent(self, env):
        repo = _make_repo(env.projects, _lines("A-1] kök", "P-1] çakışan", "B-2] [after:A-1] bağımlı"))
        both_running = asyncio.Barrier(2)

        async def handle(body):
            session = body["session_id"]
            if session.startswith("executor_merge_"):
                return "Çakışma çözülemedi, dal olduğu gibi bırakıldı.\nSTATUS: failed"
            item_id = session.removeprefix("executor_")
            wt = Path(body["project_path"])
            await both_running.wait()
            if item_id == "A-1":
                await _until_merged(repo, "P-1")
            _write(wt / "ortak.txt", f"{item_id}\n")
            _commit_all(wt, f"feat: {item_id}")
            return _ok(item_id)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert "B-2" not in bridge.item_calls()
        assert result["dependency_blocked"] == ["B-2"]
        assert "- [B-2] ENGELLİ: A-1 birleşmedi" in _comments(repo)

    async def test_prompt_tells_dependency_is_merged(self, env):
        repo = _make_repo(env.projects, _lines("B-2] [after:A-1] iş") + "- [x] [A-1] bitti\n")
        bridge = FakeBridge(edit_agent({}))
        await _run(env, repo, bridge, parallel=2)
        prompt = bridge.calls[0]["message"] if "message" in bridge.calls[0] else json.dumps(bridge.calls[0], ensure_ascii=False)
        assert "`A-1`" in prompt and "birleşti" in prompt
        assert "[after" not in prompt

    async def test_backlog_without_dependencies_is_unchanged(self, env):
        repo = _make_repo(env.projects, _lines("A-1] bir", "A-2] iki", "A-3] üç"))
        bridge = FakeBridge(edit_agent({"A-1": {"a.txt": "A\n"}, "A-2": {"b.txt": "B\n"}, "A-3": {"c.txt": "C\n"}}))

        result = await _run(env, repo, bridge, parallel=2)

        assert (result["completed"], result["failed"], result["skipped"]) == (3, 0, 0)
        assert sorted(bridge.item_calls()) == ["A-1", "A-2", "A-3"]
        assert not {"dependency_waited", "dependency_blocked", "blocked"} & set(result)
        assert not {"waiting_on", "dependency_plan", "dependency_waited", "dependency_blocked"} & set(_progress(env))


# ─────────────────────────────────────────────────────────────────────────────
# Akış — zincir
# ─────────────────────────────────────────────────────────────────────────────

class TestChainFlow:

    @pytest.fixture(autouse=True)
    def _chain_on(self, env):
        env.settings.backlog_auto_continue_max = 3

    async def test_agent_blocked_is_reselected_after_dependency_merged(self, env):
        repo = _make_repo(env.projects, _lines("A-1] kök", "B-2] [after:A-1] bağımlı"))
        answers = {"B-2": [_BLOCKED_ANSWER]}

        async def handle(body):
            item_id = body["session_id"].removeprefix("executor_")
            queued = answers.get(item_id) or []
            return queued.pop(0) if queued else _ok(item_id)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2, auto_continue=3)

        assert bridge.item_calls() == ["A-1", "B-2", "B-2"]
        assert result["chain"]["stop"] == "no_items"
        assert result["completed"] == 2
        assert "- [x] [B-2]" in _backlog(repo)

    async def test_agent_blocked_again_is_not_retried_forever(self, env):
        repo = _make_repo(env.projects, _lines("A-1] kök", "B-2] [after:A-1] bağımlı"))

        async def handle(body):
            item_id = body["session_id"].removeprefix("executor_")
            return _BLOCKED_ANSWER if item_id == "B-2" else _ok(item_id)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2, auto_continue=3)

        assert bridge.item_calls() == ["A-1", "B-2", "B-2"]   # en çok bir kez yeniden seçilir
        assert result["chain"]["stop"] in ("only_unfinished", "no_progress")

    async def test_agent_blocked_without_declared_dependency_keeps_old_rule(self, env):
        repo = _make_repo(env.projects, _lines("A-1] kök", "B-2] beyansız"))

        async def handle(body):
            item_id = body["session_id"].removeprefix("executor_")
            return _BLOCKED_ANSWER if item_id == "B-2" else _ok(item_id)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2, auto_continue=3)

        assert sorted(bridge.item_calls()) == ["A-1", "B-2"]
        assert result["chain"]["stop"] == "only_unfinished"

    async def test_dependent_of_failed_item_does_not_start_another_round(self, env):
        """Takılı madde devam sebebi değildir: boşuna worktree kurulup ajansız koşu dönmez."""
        repo = _make_repo(env.projects, _lines("A-1] kök", "B-2] [after:A-1] bağımlı", "C-3] serbest"))

        async def handle(body):
            item_id = body["session_id"].removeprefix("executor_")
            return _FAILED_ANSWER if item_id == "A-1" else _ok(item_id)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2, auto_continue=3)

        assert sorted(bridge.item_calls()) == ["A-1", "C-3"]
        assert result["chain"]["run"] == 1
        assert result["chain"]["stop"] == "only_unfinished"
        assert _comments(repo).count("- [B-2] ENGELLİ: A-1 birleşmedi") == 1

    async def test_held_item_runs_in_next_round_when_dependency_arrives(self, env):
        """Ajan almadan engellenen madde "bitmeyen" değil: bağımlılık kapanınca zincirde seçilir."""
        repo = _make_repo(env.projects, _lines("B-2] [after:Q-1] bağımlı", "C-3] serbest"))
        # Q-1 henüz açık değil: dosyada `[ ]` ama seçilmiyor (Kullanıcı Eylemi bölümünde).
        backlog = repo / "BACKLOG.md"
        backlog.write_text(_backlog(repo).replace("- [ ] [USER-1] owner'in işi", "- [ ] [Q-1] elle iş"), encoding="utf-8")
        _commit_all(repo, "q")

        async def handle(body):
            item_id = body["session_id"].removeprefix("executor_")
            if item_id == "C-3":
                BacklogParser().mark_done(backlog, "Q-1")   # koşu sürerken öncül kapandı
            return _ok(item_id)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2, auto_continue=3)

        assert bridge.item_calls() == ["C-3", "B-2"]
        assert result["completed"] == 2
        assert result["chain"]["stop"] == "no_items"

    async def test_blocked_only_round_does_not_loop(self, env):
        repo = _make_repo(env.projects, _lines("A-1] [after:B-2] bir", "B-2] [after:A-1] iki"))
        bridge = FakeBridge(edit_agent({}))
        result = await _run(env, repo, bridge, parallel=2, auto_continue=3)
        assert bridge.item_calls() == []
        assert result["chain"]["run"] == 1
        assert "- [ ] [A-1] [after:B-2] bir\n" in _backlog(repo)


# ─────────────────────────────────────────────────────────────────────────────
# Akış — seri yol
# ─────────────────────────────────────────────────────────────────────────────

class TestSerialFlow:

    async def test_serial_runs_dependency_first_and_moves_released_ahead(self, env):
        repo = _make_repo(env.projects, _lines("B-2] [after:A-1] bağımlı", "P-1] serbest", "A-1] kök"))
        bridge = FakeBridge(edit_agent({}))
        result = await _run(env, repo, bridge, parallel=1)
        assert bridge.item_calls() == ["A-1", "B-2", "P-1"]
        assert result["completed"] == 3 and result["dependency_waited"] == 1

    async def test_serial_failed_dependency_blocks_and_keeps_counter(self, env):
        repo = _make_repo(env.projects, _lines("A-1] kök", "B-2] Depends on: `A-1` bağımlı", "C-3] serbest"))

        async def handle(body):
            item_id = body["session_id"].removeprefix("executor_")
            return _FAILED_ANSWER if item_id == "A-1" else _ok(item_id)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=1)

        assert bridge.item_calls() == ["A-1", "C-3"]
        assert (result["completed"], result["failed"], result["skipped"], result["blocked"]) == (1, 1, 1, 1)
        assert "- [ ] [B-2] Depends on: `A-1` bağımlı\n" in _backlog(repo)
        assert "- [B-2] ENGELLİ: A-1 birleşmedi" in _comments(repo)

    async def test_serial_cycle_does_not_stop_run(self, env):
        repo = _make_repo(env.projects, _lines("A-1] [after:A-1] kendine", "C-3] serbest"))
        bridge = FakeBridge(edit_agent({}))
        result = await _run(env, repo, bridge, parallel=1)
        assert bridge.item_calls() == ["C-3"] and result["dependency_blocked"] == ["A-1"]

    async def test_serial_without_dependencies_keeps_file_order(self, env):
        repo = _make_repo(env.projects, _lines("A-1] bir", "A-2] iki", "A-3] üç"))
        bridge = FakeBridge(edit_agent({}))
        result = await _run(env, repo, bridge, parallel=1)
        assert bridge.item_calls() == ["A-1", "A-2", "A-3"]
        assert (result["completed"], result["skipped"]) == (3, 0)

    async def test_dry_run_shows_order_in_progress_and_report(self, env):
        repo = _make_repo(env.projects, _lines("B-2] [after:A-1] bağımlı", "A-1] kök", "S-1] [after:S-1] kendine"))
        bridge = FakeBridge(edit_agent({}))
        messenger = MagicMock(send_text=AsyncMock())

        with patch("backend.adapters.messenger.get_messenger", return_value=messenger):
            result = await _run(env, repo, bridge, parallel=4, dry_run=True)

        assert bridge.calls == []
        assert result["dependency_blocked"] == ["S-1"]
        plan = _progress(env)["dependency_plan"]
        assert plan["order"] == ["A-1", "B-2", "S-1"]
        assert plan["dependencies"] == {"B-2": ["A-1"], "S-1": ["S-1"]}
        text = "\n".join(c.args[1] for c in messenger.send_text.await_args_list)
        assert "A-1 → B-2 → S-1" in text
        assert "⛓" in text and ": 1" in text
        assert "ENGELLİ" not in _comments(repo)        # kuru çalışma nota yazmaz

    async def test_report_has_separate_waited_line(self, env):
        repo = _make_repo(env.projects, _lines("B-2] [after:A-1] bağımlı", "A-1] kök"))
        messenger = MagicMock(send_text=AsyncMock())
        with patch("backend.adapters.messenger.get_messenger", return_value=messenger):
            await _run(env, repo, FakeBridge(edit_agent({})), parallel=2)
        text = "\n".join(c.args[1] for c in messenger.send_text.await_args_list)
        assert "Bağımlılık bekledi: 1" in text


# ─────────────────────────────────────────────────────────────────────────────
# Limit + yüzeyler
# ─────────────────────────────────────────────────────────────────────────────

class TestSurfaces:

    async def test_item_limit_counts_only_agent_items(self, env):
        repo = _make_repo(env.projects, _lines("B-2] [after:USER-1] takılı", "C-3] serbest", "D-4] sonra"))
        bridge = FakeBridge(edit_agent({}))
        result = await _run(env, repo, bridge, parallel=2, max_items=1)
        assert bridge.item_calls() == ["C-3"]
        assert result["dependency_blocked"] == ["B-2"]

    def test_status_line(self):
        from backend.guards.commands.backlog_cmd import BacklogCommand

        assert BacklogCommand._waiting_line("tr", {}) == ""
        line = BacklogCommand._waiting_line("tr", {"waiting_on": {"D-1": ["X-1"], "D-2": ["X-1", "Y-1"]}})
        assert "2" in line and "D-1 ← X-1" in line and "D-2 ← X-1+Y-1" in line

    def test_select_items_uses_tag_order(self, tmp_path):
        path = _pending_file(tmp_path, "## Yüksek\n- [ ] [B-2] [after:A-1] iş\n- [ ] [A-1] kök\n")
        items = BacklogExecutorAgent._select_items(BacklogParser(), path, "", 1)
        assert [i["item_id"] for i in items] == ["A-1", "B-2"]
