"""EXEC-MERGE-WORKER-1 — birleştirme kuyruğu işçilerden bağımsız, slot sayısına ek olarak arka planda sürer.

Tasarım notu: "birleştirme sırası da 8 paralele ek çalışsın, bir yandan da merge yapmaya devam etsin."
Eskiden birleştirme ajanı ancak bütün işçiler bitince, ana checkout'ta ve birleştirme kilidini tutarak
koşuyordu: bir uzun madde sürerken çakışan dallar ve onlara bağlı maddeler bekliyor, slotlar boş dönüyordu.

Gerçek geçici git deposu + sahte Bridge. Ajan `project_path`'te (birleştirme çalışma ağacı) çalışır.
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from tests import test_backlog_executor_worktree as worktree_tests
from tests.test_backlog_executor_worktree import (
    _RUNNER,
    _PROJECT_ID,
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
)

env = worktree_tests.env
_reset_runtime_state = worktree_tests._reset_runtime_state

_WAIT_S = 15.0
_BRANCH_RE = re.compile(r"`(exec/[0-9a-f]{8}/[A-Z0-9-]+)`")


def _lines(*items: str) -> str:
    return "".join(f"- [ ] [{item}\n" for item in items)


def _is_merge(body: dict) -> bool:
    return body["session_id"].startswith("executor_merge_")


def _item_id(body: dict) -> str:
    return body["session_id"].removeprefix("executor_")


def _progress(env) -> dict:
    return json.loads(env.progress_file.read_text(encoding="utf-8"))


async def _until(predicate, what: str = "") -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(poll(), _WAIT_S)
    except asyncio.TimeoutError as exc:
        raise AssertionError(f"beklenen olmadı: {what}") from exc


async def _until_done(repo: Path, *item_ids: str) -> None:
    await _until(lambda: all(f"- [x] [{i}]" in _backlog(repo) for i in item_ids), f"{item_ids} birleşmedi")


def _resolve_conflict(body: dict, content: str = "iki taraf\n") -> str:
    """Sahte birleştirme ajanı: dalı birleştirme çalışma ağacında birleştirip çakışmayı çözer."""
    root = Path(body["project_path"])
    branch = _BRANCH_RE.search(body["message"]).group(1)
    _git(root, "merge", "--no-ff", branch, check=False)
    _write(root / "ortak.txt", content)
    _git(root, "add", "ortak.txt")
    _git(root, "commit", "-q", "--no-edit")
    return f"{branch} birleştirildi, iki tarafın niyeti korundu.\nSTATUS: ok"


class ConflictPair:
    """P-1 önce birleşir, A-1 (+ varsa diğerleri) aynı dosyayı değiştirdiği için çakışır."""

    def __init__(self, repo: Path, losers: tuple[str, ...] = ("A-1",)) -> None:
        self._repo = repo
        self._losers = losers
        self._barrier = asyncio.Barrier(1 + len(losers))

    def owns(self, item_id: str) -> bool:
        return item_id == "P-1" or item_id in self._losers

    async def work(self, body: dict) -> str:
        item_id = _item_id(body)
        wt = Path(body["project_path"])
        await self._barrier.wait()
        if item_id != "P-1":
            await _until_done(self._repo, "P-1")
        _write(wt / "ortak.txt", f"{item_id}\n")
        _commit_all(wt, f"feat: {item_id}")
        return _ok(item_id)


def _own_file(body: dict) -> str:
    item_id = _item_id(body)
    wt = Path(body["project_path"])
    _write(wt / f"{item_id}.txt", f"{item_id}\n")
    _commit_all(wt, f"feat: {item_id}")
    return _ok(item_id)


# ─────────────────────────────────────────────────────────────────────────────
# (1) (2) İşçilerden bağımsız birleştirme
# ─────────────────────────────────────────────────────────────────────────────

class TestRunsAlongsideWorkers:

    async def test_parked_branch_merges_while_long_item_runs(self, env):
        """(1) Uzun madde bitmeden çakışan dal birleşir; ajan ana checkout'a dokunmaz."""
        repo = _make_repo(env.projects, _lines("P-1] kazanan", "A-1] çakışan", "L-1] uzun"))
        pair = ConflictPair(repo)
        seen: dict = {}

        async def handle(body):
            if _is_merge(body):
                root = Path(body["project_path"])
                seen.update(
                    root=root,
                    temp=_git(root, "branch", "--show-current").strip(),
                    main_branch=_git(repo, "branch", "--show-current").strip(),
                )
                answer = _resolve_conflict(body)
                seen["main_merge_head"] = (repo / ".git" / "MERGE_HEAD").exists()
                return answer
            item_id = _item_id(body)
            if pair.owns(item_id):
                return await pair.work(body)
            await _until_done(repo, "A-1")         # uzun madde: A-1 birleşmeden bitmez
            seen["l1_saw_merge"] = True
            return _own_file(body)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=3)

        assert seen.get("l1_saw_merge") is True
        assert (result["completed"], result["failed"], result["skipped"]) == (3, 0, 0)
        assert result["unmerged_branches"] == []
        assert len(bridge.merge_calls()) == 1
        assert seen["root"].name == "merge" and seen["root"] != repo
        assert "/_merge/A-1" in seen["temp"]
        assert seen["main_branch"] == "develop" and seen["main_merge_head"] is False
        text = _backlog(repo)
        assert all(f"- [x] [{i}]" in text for i in ("P-1", "A-1", "L-1"))
        assert "birleştirme bekliyor" not in text
        assert (repo / "ortak.txt").read_text() == "iki taraf\n"
        assert _exec_branches(repo) == []
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)
        progress = _progress(env)
        assert sorted(progress["merged"]) == ["A-1", "L-1", "P-1"]
        assert progress["pending_merge"] == [] and progress["merging"] is None

    async def test_agent_blocks_neither_clean_merges_nor_new_items(self, env):
        """(2) Ajan sürerken temiz birleşme ve yeni madde başlangıcı beklemez; ilerleme doğru görünür."""
        repo = _make_repo(env.projects, _lines("P-1] kazanan", "A-1] çakışan", "C-1] temiz", "D-1] temiz"))
        pair = ConflictPair(repo)
        during: dict = {}

        async def handle(body):
            if _is_merge(body):
                await _until_done(repo, "C-1", "D-1")      # ajan, onlar birleşmeden bitmez
                progress = _progress(env)
                during.update(
                    phase=progress["phase"], merging=progress["merging"], pending=list(progress["pending_merge"]),
                )
                return _resolve_conflict(body)
            return await pair.work(body) if pair.owns(_item_id(body)) else _own_file(body)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert during == {"phase": "running", "merging": "A-1", "pending": ["A-1"]}
        assert result["completed"] == 4 and result["unmerged_branches"] == []
        assert (repo / "C-1.txt").exists() and (repo / "D-1.txt").exists()
        assert (repo / "ortak.txt").read_text() == "iki taraf\n"
        assert len(bridge.merge_calls()) == 1
        assert _exec_branches(repo) == []
        _assert_clean(repo)

    async def test_two_parked_branches_never_run_two_agents(self, env):
        """Koşu başına tek ajan: kuyruktaki dallar sırayla işlenir, aynı anda iki ajan yok."""
        repo = _make_repo(env.projects, _lines("P-1] kazanan", "A-1] çakışan", "B-2] çakışan"))
        pair = ConflictPair(repo, losers=("A-1", "B-2"))
        active = peak = 0

        async def handle(body):
            nonlocal active, peak
            if not _is_merge(body):
                return await pair.work(body)
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            answer = _resolve_conflict(body)
            active -= 1
            return answer

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=3)

        assert peak == 1 and len(bridge.merge_calls()) == 2
        assert result["completed"] == 3 and result["unmerged_branches"] == []
        assert _exec_branches(repo) == []
        _assert_clean(repo)


# ─────────────────────────────────────────────────────────────────────────────
# (3) (4) Bağımlılar
# ─────────────────────────────────────────────────────────────────────────────

class TestDependents:

    async def test_dependent_of_merged_branch_runs_in_same_pass(self, env):
        """(3) Birleşen dala bağlı madde, uzun madde sürerken hemen slot alır (ikinci geçiş yok)."""
        repo = _make_repo(env.projects, _lines(
            "P-1] kazanan", "A-1] çakışan", "L-1] uzun", "B-2] [after:A-1] bağımlı",
        ))
        pair = ConflictPair(repo)

        async def handle(body):
            if _is_merge(body):
                return _resolve_conflict(body)
            item_id = _item_id(body)
            if pair.owns(item_id):
                return await pair.work(body)
            if item_id == "L-1":
                await _until_done(repo, "B-2")     # B-2 biterken L-1 hâlâ koşuyor
            else:
                assert (Path(body["project_path"]) / "ortak.txt").read_text() == "iki taraf\n"
            return _own_file(body)

        result = await _run(env, repo, FakeBridge(handle), parallel=3)

        assert result["completed"] == 4 and "dependency_blocked" not in result
        assert result["dependency_waited"] == 1
        assert _progress(env)["waiting_on"] == {}
        assert "- [x] [B-2]" in _backlog(repo)
        _assert_no_worktrees(env, repo)

    async def test_workers_do_not_quit_while_merge_can_release_a_dependent(self, env):
        """Kalan tek madde bağımlıyken işçi çıkmaz; birleşince aynı slot onu alır."""
        repo = _make_repo(env.projects, _lines("P-1] kazanan", "A-1] çakışan", "B-2] [after:A-1] bağımlı"))
        pair = ConflictPair(repo)
        order: list[str] = []

        async def handle(body):
            if _is_merge(body):
                order.append("MERGE")
                await asyncio.sleep(0.05)
                return _resolve_conflict(body)
            order.append(_item_id(body))
            return await pair.work(body) if pair.owns(_item_id(body)) else _own_file(body)

        result = await asyncio.wait_for(_run(env, repo, FakeBridge(handle), parallel=2), 60)

        assert order[-2:] == ["MERGE", "B-2"]
        assert result["completed"] == 3

    async def test_failed_merge_keeps_branch_blocks_dependents_no_deadlock(self, env, _no_real_messenger_sends):
        """(4) Ajan başaramadı: dal korunur, geçici dal kalmaz, bağımlılar engellenir, koşu kilitlenmez."""
        repo = _make_repo(env.projects, _lines(
            "P-1] kazanan", "A-1] çakışan", "B-2] [after:A-1] bağımlı", "C-3] [after:B-2] zincir", "F-1] serbest",
        ))
        pair = ConflictPair(repo)

        async def handle(body):
            if _is_merge(body):
                return "Çakışma güvenle çözülemedi, dokunulmadı.\nSTATUS: failed"
            return await pair.work(body) if pair.owns(_item_id(body)) else _own_file(body)

        bridge = FakeBridge(handle)
        result = await asyncio.wait_for(_run(env, repo, bridge, parallel=3), 60)

        assert "B-2" not in bridge.item_calls() and "C-3" not in bridge.item_calls()
        assert "F-1" in bridge.item_calls()
        assert set(result["dependency_blocked"]) == {"B-2", "C-3"}
        branch = result["unmerged_branches"][0]
        assert branch.endswith("/A-1")
        assert _exec_branches(repo) == [branch]
        text = _backlog(repo)
        assert f"⚠️ birleştirilemedi: {branch}" in text and "- [~] [A-1]" in text
        assert _progress(env)["merge_failed"] == [branch]
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)

    async def test_merge_workspace_setup_failure_keeps_branch(self, env, tmp_path):
        """Birleştirme ağacı kurulamazsa: dal korunur, işçiler sürer, koşu kilitlenmez."""
        from backend.features.backlog_executor._worktrees import MERGE_HOOK_SLOT

        hook = (
            "#!/bin/sh\n"
            f'if [ "$1" = "setup" ] && [ "$3" = "{MERGE_HOOK_SLOT}" ]; then echo bozuk >&2; exit 1; fi\n'
            "exit 0\n"
        )
        repo = _make_repo(
            env.projects, _lines("P-1] kazanan", "A-1] çakışan", "F-1] serbest"),
            extra_files={".executor/worktree-hook": hook},
        )
        pair = ConflictPair(repo)

        async def handle(body):
            assert not _is_merge(body), "ağaç kurulamadıysa ajan çağrılmaz"
            return await pair.work(body) if pair.owns(_item_id(body)) else _own_file(body)

        result = await asyncio.wait_for(_run(env, repo, FakeBridge(handle), parallel=3), 60)

        assert result["completed"] == 2 and len(result["unmerged_branches"]) == 1
        assert _exec_branches(repo) == result["unmerged_branches"]
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)


# ─────────────────────────────────────────────────────────────────────────────
# (5) Taban dal ilerledi
# ─────────────────────────────────────────────────────────────────────────────

class TestBaseMoved:

    async def test_base_moved_without_conflict_needs_no_second_agent(self, env):
        repo = _make_repo(env.projects, _lines("P-1] kazanan", "A-1] çakışan", "C-1] temiz"))
        pair = ConflictPair(repo)

        async def handle(body):
            if _is_merge(body):
                answer = _resolve_conflict(body)
                await _until_done(repo, "C-1")      # çözüm dalı hazırken taban ilerledi
                return answer
            return await pair.work(body) if pair.owns(_item_id(body)) else _own_file(body)

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert len(bridge.merge_calls()) == 1 and result["completed"] == 3
        assert (repo / "ortak.txt").read_text() == "iki taraf\n" and (repo / "C-1.txt").exists()
        assert _exec_branches(repo) == []
        _assert_clean(repo)

    async def test_base_moved_with_conflict_reruns_agent_on_fresh_tip(self, env):
        repo = _make_repo(env.projects, _lines("P-1] kazanan", "A-1] çakışan", "C-1] aynı dosya"))
        pair = ConflictPair(repo)
        tips: list[str] = []
        calls = 0

        async def handle(body):
            nonlocal calls
            if _is_merge(body):
                calls += 1
                tips.append(_git(Path(body["project_path"]), "rev-parse", "HEAD").strip())
                if calls == 1:
                    answer = _resolve_conflict(body, "ilk çözüm\n")
                    await _until_done(repo, "C-1")
                    return answer
                assert "C-1\n" in _git(Path(body["project_path"]), "show", "HEAD:ortak.txt")
                return _resolve_conflict(body, "son çözüm\n")
            item_id = _item_id(body)
            if pair.owns(item_id):
                return await pair.work(body)
            await _until(lambda: calls == 1, "ajan başlamadı")
            wt = Path(body["project_path"])
            _write(wt / "ortak.txt", "C-1\n")
            _commit_all(wt, "feat: C-1")
            return _ok(item_id)

        bridge = FakeBridge(handle)
        # C-1 dalı P-1'den sonra kesilir → temiz birleşir, ajanın çözüm dalıyla çakışır.
        result = await _run(env, repo, bridge, parallel=2)

        assert len(bridge.merge_calls()) == 2 and tips[0] != tips[1]
        assert result["completed"] == 3 and result["unmerged_branches"] == []
        assert (repo / "ortak.txt").read_text() == "son çözüm\n"
        assert "- [x] [A-1]" in _backlog(repo)
        assert _exec_branches(repo) == []
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)

    async def test_attempts_are_bounded_then_branch_is_kept(self, env):
        from backend.features.backlog_executor._merge_worker import MAX_MERGE_ATTEMPTS

        repo = _make_repo(env.projects, _lines("P-1] kazanan", "A-1] çakışan"))
        pair = ConflictPair(repo)
        calls = 0

        async def handle(body):
            nonlocal calls
            if not _is_merge(body):
                return await pair.work(body)
            calls += 1
            answer = _resolve_conflict(body, f"çözüm {calls}\n")
            _write(repo / "ortak.txt", f"taban {calls}\n")     # taban dal her seferinde çakışarak ilerler
            _commit_all(repo, f"chore: taban {calls}")
            return answer

        bridge = FakeBridge(handle)
        result = await asyncio.wait_for(_run(env, repo, bridge, parallel=2), 60)

        assert calls == MAX_MERGE_ATTEMPTS
        branch = result["unmerged_branches"][0]
        assert _exec_branches(repo) == [branch]
        assert f"⚠️ birleştirilemedi: {branch}" in _backlog(repo)
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)


class TestDirtyLedger:
    """Dal, ana checkout'ta commit'lenmemiş defter dosyasını değiştiriyorsa git birleştirmeyi hiç başlatmaz."""

    _NOTES = "# Notlar\n" + "".join(f"satır {i}\n" for i in range(12))

    def _dirty_main(self, repo: Path) -> None:
        path = repo / "EXECUTORS_COMMENTS.md"
        path.write_text(path.read_text(encoding="utf-8") + "- [X-1] işaretlenmemiş not\n", encoding="utf-8")

    async def test_parked_by_dirty_ledger_merges_without_agent(self, env):
        repo = _make_repo(env.projects, _lines("A-1] defter"), extra_files={"EXECUTORS_COMMENTS.md": self._NOTES})

        async def handle(body):
            assert not _is_merge(body), "defter commit'lenince temiz birleşir, ajan gerekmez"
            wt = Path(body["project_path"])
            notes = wt / "EXECUTORS_COMMENTS.md"
            notes.write_text("# Değişti\n" + notes.read_text(encoding="utf-8").split("\n", 1)[1], encoding="utf-8")
            _commit_all(wt, "feat: A-1")
            self._dirty_main(repo)
            return _ok("A-1")

        result = await _run(env, repo, FakeBridge(handle), parallel=2)

        assert result["completed"] == 1 and result["unmerged_branches"] == []
        notes = (repo / "EXECUTORS_COMMENTS.md").read_text(encoding="utf-8")
        assert notes.startswith("# Değişti\n") and "işaretlenmemiş not" in notes
        _assert_clean(repo)

    async def test_temp_touching_dirty_ledger_lands_after_commit(self, env):
        repo = _make_repo(
            env.projects, _lines("P-1] kazanan", "A-1] çakışan"), extra_files={"EXECUTORS_COMMENTS.md": self._NOTES},
        )
        pair = ConflictPair(repo)

        async def handle(body):
            if not _is_merge(body):
                return await pair.work(body)
            answer = _resolve_conflict(body)
            root = Path(body["project_path"])
            notes = root / "EXECUTORS_COMMENTS.md"
            notes.write_text("# Ajan\n" + notes.read_text(encoding="utf-8").split("\n", 1)[1], encoding="utf-8")
            _commit_all(root, "fix: ajanın düzeltmesi")
            self._dirty_main(repo)                      # işçi defteri yazdı, commit'lenmedi
            return answer

        bridge = FakeBridge(handle)
        result = await _run(env, repo, bridge, parallel=2)

        assert result["completed"] == 2 and len(bridge.merge_calls()) == 1
        notes = (repo / "EXECUTORS_COMMENTS.md").read_text(encoding="utf-8")
        assert notes.startswith("# Ajan\n") and "işaretlenmemiş not" in notes
        assert _exec_branches(repo) == []
        _assert_clean(repo)


# ─────────────────────────────────────────────────────────────────────────────
# (6) İptal / altyapı iptali / zorla iptal
# ─────────────────────────────────────────────────────────────────────────────

class TestStopping:

    async def test_abort_finishes_running_agent_and_queued_branch_stays(self, env):
        """Altyapı iptali: süren ajanın işi girer, kuyruktaki dala ajan başlatılmaz, yarım ağaç kalmaz."""
        repo = _make_repo(env.projects, _lines("P-1] kazanan", "A-1] çakışan", "B-2] çakışan", "X-1] düşen"))
        pair = ConflictPair(repo, losers=("A-1", "B-2"))
        agent_in = asyncio.Event()
        aborted = asyncio.Event()

        async def handle(body):
            if _is_merge(body):
                agent_in.set()
                await _until(lambda: len(_progress(env)["pending_merge"]) == 2, "iki dal parka düşmedi")
                await asyncio.wait_for(aborted.wait(), _WAIT_S)
                await asyncio.sleep(0.05)
                return _resolve_conflict(body)
            if _item_id(body) == "X-1":
                await asyncio.wait_for(agent_in.wait(), _WAIT_S)
                aborted.set()
                raise httpx.ConnectError("Bridge düştü")
            return await pair.work(body)

        bridge = FakeBridge(handle)
        result = await asyncio.wait_for(_run(env, repo, bridge, parallel=3), 60)

        assert len(bridge.merge_calls()) == 1
        assert result["fault"]
        assert len(result["unmerged_branches"]) == 1
        branch = result["unmerged_branches"][0]
        assert _exec_branches(repo) == [branch]
        assert f"⚠️ birleştirilemedi: {branch}" in _backlog(repo)
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)

    async def test_abort_before_agent_starts_no_agent(self, env):
        """Dal parka düştüğünde koşu çoktan iptalse ajan hiç başlatılmaz."""
        repo = _make_repo(env.projects, _lines("X-1] düşen", "P-1] kazanan", "A-1] çakışan"))
        pair = ConflictPair(repo)
        fell = asyncio.Event()

        async def handle(body):
            assert not _is_merge(body), "iptal sonrası ajan çağrılmaz"
            if _item_id(body) == "X-1":
                fell.set()
                raise httpx.ConnectError("Bridge düştü")
            await asyncio.wait_for(fell.wait(), _WAIT_S)
            await asyncio.sleep(0.05)
            return await pair.work(body)

        result = await asyncio.wait_for(_run(env, repo, FakeBridge(handle), parallel=3), 60)

        assert result["fault"] and len(result["unmerged_branches"]) == 1
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)

    async def test_user_cancel_lets_agent_finish_and_cleans_up(self, env):
        from backend.guards.runtime_state import request_backlog_cancel

        repo = _make_repo(env.projects, _lines("P-1] kazanan", "A-1] çakışan", "Z-1] dağıtılmaz", "Z-2] dağıtılmaz"))
        pair = ConflictPair(repo)

        async def handle(body):
            if _is_merge(body):
                await asyncio.sleep(0.05)
                return _resolve_conflict(body)
            answer = await pair.work(body)
            if _item_id(body) == "P-1":
                request_backlog_cancel(_PROJECT_ID)    # işçiler durur, parka düşecek dal yine birleşir
            return answer

        bridge = FakeBridge(handle)
        result = await asyncio.wait_for(_run(env, repo, bridge, parallel=2), 60)

        assert result["completed"] == 2 and result["unmerged_branches"] == []
        assert len(bridge.merge_calls()) == 1
        assert "Z-1" not in bridge.item_calls()
        assert "- [ ] [Z-1]" in _backlog(repo)
        env.lifecycle.mark_cancelled.assert_awaited_once()
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)

    async def test_force_cancel_preserves_merge_tree_and_leaves_no_task(self, env):
        from backend.features.backlog_executor._worktrees import PRESERVE_MARKER
        from backend.guards.runtime_state import clear_backlog_cancel, request_backlog_force_cancel

        repo = _make_repo(env.projects, _lines("P-1] kazanan", "A-1] çakışan"))
        pair = ConflictPair(repo)
        agent_in = asyncio.Event()
        merge_path: dict = {}

        async def handle(body):
            if _is_merge(body):
                merge_path["root"] = Path(body["project_path"])
                root = merge_path["root"]
                branch = _BRANCH_RE.search(body["message"]).group(1)
                _git(root, "merge", "--no-ff", branch, check=False)     # yarım merge
                agent_in.set()
                await asyncio.sleep(3600)
            return await pair.work(body)

        before = asyncio.all_tasks()
        task = asyncio.create_task(_run(env, repo, FakeBridge(handle), parallel=2))
        await asyncio.wait_for(agent_in.wait(), _WAIT_S)
        request_backlog_force_cancel(_PROJECT_ID)
        task.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await task
            leftovers = asyncio.all_tasks() - before - {asyncio.current_task()}
            assert [t for t in leftovers if not t.done()] == []
            root = merge_path["root"]
            assert root.exists()                                # yarım iş silinmedi
            marker = json.loads((root.parent / PRESERVE_MARKER).read_text(encoding="utf-8"))
            assert str(root) in marker["slots"]
            branches = _exec_branches(repo)
            assert any(b.endswith("/_merge/A-1") for b in branches)
            assert any(b.endswith("/A-1") and "_merge" not in b for b in branches)
            assert "⏸ birleştirme bekliyor" in _backlog(repo)   # satıra dokunulmadı
        finally:
            clear_backlog_cancel(_PROJECT_ID)

    async def test_exception_during_drain_cancels_worker_and_tears_down(self, env):
        from backend.features.backlog_executor._merge_worker import MergeWorker
        from backend.features.backlog_executor._worktrees import WorktreeModeError

        repo = _make_repo(env.projects, _lines("A-1] birinci"))

        async def handle(body):
            return _own_file(body)

        with patch.object(MergeWorker, "drain", side_effect=RuntimeError("bum")):
            with pytest.raises(WorktreeModeError, match="beklenmedik hata"):
                await _run(env, repo, FakeBridge(handle), parallel=2)
        _assert_no_worktrees(env, repo)


# ─────────────────────────────────────────────────────────────────────────────
# (7) Bridge kapasitesi
# ─────────────────────────────────────────────────────────────────────────────

class TestBridgeCapacity:

    async def test_ninth_call_runs_alongside_eight_slots(self, env):
        """(7) 8 slot doluyken birleştirme ajanı dokuzuncu çağrı olarak beklemeden girer."""
        longs = [f"L-{i}" for i in range(1, 9)]
        repo = _make_repo(env.projects, _lines("P-1] kazanan", "A-1] çakışan", *(f"{i}] uzun" for i in longs)))
        pair = ConflictPair(repo)
        active = peak = 0
        merge_done = asyncio.Event()

        async def handle(body):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                if _is_merge(body):
                    await _until(lambda: active == 9, "8 slot + ajan aynı anda çalışmadı")
                    answer = _resolve_conflict(body)
                    merge_done.set()
                    return answer
                if pair.owns(_item_id(body)):
                    return await pair.work(body)
                await asyncio.wait_for(merge_done.wait(), 30)
                return _own_file(body)
            finally:
                active -= 1

        bridge = FakeBridge(handle)
        env.settings.backlog_worktree_max_slots = 8
        with patch(f"{_RUNNER}.clamp_backlog_parallel", side_effect=lambda n: n):
            result = await asyncio.wait_for(_run(env, repo, bridge, parallel=8), 120)

        assert peak == 9
        assert result["completed"] == 10 and result["unmerged_branches"] == []
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)


# ─────────────────────────────────────────────────────────────────────────────
# (8) Sahipsiz kurtarma + artıklar
# ─────────────────────────────────────────────────────────────────────────────

def _orphan_conflict(repo: Path, item_id: str = "A-1") -> tuple[str, str]:
    branch = f"exec/deadbeef/{item_id}"
    _git(repo, "branch", branch, "develop")
    side = repo.parent / "yan-agac"
    _git(repo, "worktree", "add", "-q", str(side), branch)
    _write(side / "ortak.txt", "eski dal\n")
    _commit_all(side, f"feat: {item_id} eski")
    sha = _git(side, "rev-parse", "HEAD").strip()
    _git(repo, "worktree", "remove", "--force", str(side))
    _write(repo / "ortak.txt", "taban\n")
    _commit_all(repo, "taban ilerledi")
    return branch, sha


class TestOrphanRecovery:

    @pytest.fixture(autouse=True)
    def _recover_mode(self, env):
        env.settings.backlog_orphan_recovery = "recover"

    async def test_recovered_conflict_merges_in_background_and_releases_dependent(self, env):
        """(8) Sahiplenilen çakışan dal arka planda çözülür; ona bağlı madde hemen slot alır."""
        repo = _make_repo(env.projects, "- [~] [A-1] eski iş\n" + _lines("B-2] [after:A-1] bağımlı", "L-1] uzun"))
        branch, _ = _orphan_conflict(repo)
        order: list[str] = []

        async def handle(body):
            if _is_merge(body):
                order.append("MERGE")
                assert f"`{branch}`" in body["message"]
                return _resolve_conflict(body)
            item_id = _item_id(body)
            order.append(item_id)
            if item_id == "L-1":
                await _until_done(repo, "B-2")
            return _own_file(body)

        result = await asyncio.wait_for(_run(env, repo, FakeBridge(handle), parallel=2), 60)

        assert order.index("MERGE") < order.index("B-2")
        assert result["completed"] == 2 and "dependency_blocked" not in result
        text = _backlog(repo)
        assert "- [x] [A-1]" in text and "- [x] [B-2]" in text
        assert _progress(env)["recovered"] == ["A-1"]
        assert _exec_branches(repo) == []
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)

    async def test_unmergeable_recovered_branch_handed_back_blocks_dependent(self, env):
        repo = _make_repo(env.projects, "- [~] [A-1] eski iş\n" + _lines("B-2] [after:A-1] bağımlı", "F-1] serbest"))
        branch, sha = _orphan_conflict(repo)

        async def handle(body):
            if _is_merge(body):
                return "Güvenle çözülemedi, dokunulmadı.\nSTATUS: failed"
            return _own_file(body)

        bridge = FakeBridge(handle)
        result = await asyncio.wait_for(_run(env, repo, bridge, parallel=2), 60)

        assert "B-2" not in bridge.item_calls() and "F-1" in bridge.item_calls()
        assert result["dependency_blocked"] == ["B-2"]
        assert f"- [ ] [A-1] eski iş (önceki deneme {branch} dalında, commit {sha[:12]})" in _backlog(repo)
        assert _exec_branches(repo) == [branch]
        assert _progress(env)["handed_back"] == [branch]
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)

    async def test_stale_merge_leftovers_removed_at_start(self, env, tmp_path):
        from backend.features.backlog_executor._worktrees import MERGE_HOOK_SLOT, PRESERVE_MARKER

        env.settings.backlog_orphan_recovery = "report"
        log = tmp_path / "hook.log"
        repo = _make_repo(
            env.projects, _lines("A-1] birinci"),
            extra_files={".executor/worktree-hook": worktree_tests._hook_script(log)},
        )
        stale = env.projects / ".exec-worktrees" / _PROJECT_ID / "deadbeef" / "merge"
        stale.parent.mkdir(parents=True)
        _git(repo, "worktree", "add", "-q", "-b", "exec/deadbeef/_merge/OLD-1", str(stale), "develop")
        # Birleşmemiş madde dalı (EXEC-STALE-CLEANUP-1: commit'i tabanda olsaydı silinirdi).
        _git(repo, "switch", "-q", "-c", "exec/deadbeef/OLD-1")
        _write(repo / "old.txt", "birleşmemiş iş\n")
        _commit_all(repo, "wip: eski deneme")
        _git(repo, "switch", "-q", "develop")
        kept = env.projects / ".exec-worktrees" / _PROJECT_ID / "cafebabe" / "merge"
        kept.parent.mkdir(parents=True)
        _git(repo, "worktree", "add", "-q", "-b", "exec/cafebabe/_merge/KEPT-1", str(kept), "develop")
        (kept.parent / PRESERVE_MARKER).write_text("{}", encoding="utf-8")
        # Zorla iptalin ağacı commit'lenmemiş iş taşıyor → korunur (temiz olsaydı tam temizlik silerdi).
        _write(kept / "app.txt", "yarım çözüm\n")

        async def handle(body):
            return _own_file(body)

        result = await _run(env, repo, FakeBridge(handle), parallel=2)

        assert result["completed"] == 1
        assert not stale.parent.exists() and kept.exists()
        branches = _exec_branches(repo)
        assert "exec/deadbeef/_merge/OLD-1" not in branches     # çözüm dalı artığı atılır
        assert "exec/deadbeef/OLD-1" in branches                # madde dalına dokunulmaz
        assert "exec/cafebabe/_merge/KEPT-1" in branches        # zorla iptalin koruması (kirli ağaç)
        teardowns = [c for c in log.read_text().splitlines() if c.startswith("teardown")]
        assert any(c.split()[1] == str(MERGE_HOOK_SLOT) for c in teardowns)
        # geçici (_merge) dal sahipsiz sayılmaz; tek sahipsiz birleşmemiş madde dalı OLD-1
        assert [b["branch"] for b in result["orphans"]["branches"]] == ["exec/deadbeef/OLD-1"]


# ─────────────────────────────────────────────────────────────────────────────
# Prompt + kuyruk birimi
# ─────────────────────────────────────────────────────────────────────────────

class TestUnits:

    def test_prompt_targets_merge_worktree_and_temp_branch(self):
        from backend.features.backlog_executor._merge import PendingMerge, build_merge_agent_prompt

        prompt = build_merge_agent_prompt(
            Path("/p/.exec-worktrees/x/abcd1234/merge"), Path("/p/main"), "develop", "abcd1234",
            PendingMerge("A-1", "- [ ] [A-1] iş", "exec/abcd1234/A-1", 1),
            "exec/abcd1234/_merge/A-1",
        )
        assert 'git -C "/p/.exec-worktrees/x/abcd1234/merge"' in prompt
        assert "`exec/abcd1234/_merge/A-1`" in prompt and "`exec/abcd1234/A-1`" in prompt
        assert 'git -C "/p/main"' not in prompt and "`/p/main`" in prompt  # yalnız "dokunma" diye anılır
        assert ".executor/queue" in prompt and "BACKLOG.md" in prompt
        assert "STATUS: ok" in prompt

    async def test_held_work_keeps_waiting_slots_until_finished(self):
        from backend.features.backlog_executor._work_queue import WorkQueue

        ready = {"B-2": False}
        queue = WorkQueue(
            [{"item_id": "B-2", "text": "", "line_no": 0, "prefix": "B"}],
            is_ready=lambda item: ready[item["item_id"]],
        )
        queue.hold()
        waiter = asyncio.create_task(queue.claim())
        await asyncio.sleep(0.01)
        assert not waiter.done()     # tutulan iş var: slot bekler, madde atlanmaz
        ready["B-2"] = True
        await queue.finished("A-1")
        claim = await asyncio.wait_for(waiter, 1)
        assert claim.item["item_id"] == "B-2" and claim.skipped == []

    def test_merge_branch_invisible_to_orphan_regex(self):
        from backend.features.backlog_executor._orphans import ITEM_BRANCH_RE as orphan_re
        from backend.features.backlog_executor._worktrees import WorktreeLayout

        layout = WorktreeLayout(Path("/p"), "develop", "x", "abcd1234ff", 2)
        assert layout.merge_path == Path("/.exec-worktrees/x/abcd1234/merge")
        assert layout.merge_branch_for("A-1") == "exec/abcd1234/_merge/A-1"
        assert orphan_re.match(layout.branch_for("A-1"))
        assert not orphan_re.match(layout.merge_branch_for("A-1"))
