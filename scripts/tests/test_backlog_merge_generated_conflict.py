"""EXEC-MERGE-GENERATED-CONFLICT-1 — üretilmiş dosya elle birleştirilmez; `post-merge` kırmızıysa birleştirme geri alınır.

2026-11-28 olayı: iki madde aynı üretilmiş dosyayı (içerik özeti satırı olan TS sözleşmesi) değiştirdi, birleştirme
ajanı iki tarafın satırını birden tuttu ve derlenmeyen ağaç taban dala girdi; arıza ancak sonraki worktree
kurulumunda görüldü, zincir durdu.

Gerçek geçici git deposu + gerçek üretici betik (`gen.py`) + sahte Bridge.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests import test_backlog_executor_worktree as worktree_tests
from tests.test_backlog_executor_worktree import (
    _PROJECT_ID,
    _RUNNER,
    FakeBridge,
    _assert_clean,
    _assert_no_worktrees,
    _backlog,
    _commit_all,
    _exec_branches,
    _git,
    _hook_script,
    _make_repo,
    _ok,
    _write,
)
from tests.test_backlog_merge_worker import _BRANCH_RE, _is_merge, _item_id, _until_done

env = worktree_tests.env
_reset_runtime_state = worktree_tests._reset_runtime_state

_CONTRACT = "contract.gen.ts"
_GENERATOR = (
    "import hashlib, pathlib\n"
    "body = ''.join(p.read_text() for p in sorted(pathlib.Path('src').glob('*.txt')))\n"
    "digest = hashlib.sha256(body.encode()).hexdigest()[:12]\n"
    f"pathlib.Path('{_CONTRACT}').write_text('// generated - do not edit\\n' + body + '// hash: ' + digest + '\\n')\n"
)
_ITEMS = "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n"


def _generate(root: Path) -> None:
    subprocess.run([sys.executable, "gen.py"], cwd=root, check=True)


def _expected_contract(*sources: str) -> str:
    """`gen.py`'nin `src/<ad>.txt` (içerik `<ad>\\n`) dosyaları için üreteceği içerik."""
    import hashlib

    body = "".join(f"{name}\n" for name in sorted(sources))
    return f"// generated - do not edit\n{body}// hash: {hashlib.sha256(body.encode()).hexdigest()[:12]}\n"


def _make_generated_repo(env, extra_files: dict[str, str] | None = None) -> Path:
    repo = _make_repo(env.projects, _ITEMS, {"gen.py": _GENERATOR, "src/base.txt": "base\n", **(extra_files or {})})
    _generate(repo)
    _commit_all(repo, "chore: sözleşme üretildi")
    return repo


def _meta(command: list[str] | None = None) -> str:
    return json.dumps({"generated_files": [
        {"pattern": _CONTRACT, "command": command or [sys.executable, "gen.py"]},
    ]})


async def _run(env, repo: Path, bridge: FakeBridge, metadata: str = "", **kw):
    from backend.features.backlog_executor.runner import BacklogExecutorAgent

    project = {"path": str(repo), "id": _PROJECT_ID, "name": _PROJECT_ID, "metadata": metadata}
    with patch(f"{_RUNNER}.project_get", new=AsyncMock(return_value=project)), \
         patch(f"{_RUNNER}.AgentLifecycleManager", return_value=env.lifecycle), \
         patch(f"{_RUNNER}.get_settings", return_value=env.settings), \
         patch(f"{_RUNNER}._progress_file_path", return_value=env.progress_file), \
         patch(f"{_RUNNER}.httpx.AsyncClient", side_effect=bridge.client):
        return await BacklogExecutorAgent().run(_PROJECT_ID, parallel=2, **kw)


class ContractAgents:
    """A-1 önce birleşir; B-2 A-1 `[x]` olunca commit'ler (ikisi de taban dalın eski ucundan çatallı).

    Her madde `src/<ad>.txt` ekleyip sözleşmeyi üretir → iki dal `contract.gen.ts`'te çakışır.
    `app_conflict`: ikisi `app.txt`'in aynı satırını da değiştirir (elle yazılmış dosyada da çakışma).
    """

    def __init__(self, repo: Path, *, app_conflict: bool = False, merge_agent=None) -> None:
        self._repo = repo
        self._app_conflict = app_conflict
        self._merge_agent = merge_agent

    async def __call__(self, body: dict) -> str:
        if _is_merge(body):
            if self._merge_agent is None:
                return "Birleştirme ajanı çağrılmamalıydı.\nSTATUS: failed"
            return self._merge_agent(body)
        item_id = _item_id(body)
        name = item_id[0].lower()
        wt = Path(body["project_path"])
        if item_id == "B-2":
            await _until_done(self._repo, "A-1")
        _write(wt / "src" / f"{name}.txt", f"{name}\n")
        _generate(wt)
        if self._app_conflict:
            _write(wt / "app.txt", f"satır-1\n{item_id} satırı\nsatır-3\n")
        _commit_all(wt, f"feat: {item_id}")
        return _ok(item_id)


def _hand_merging_agent(body: dict) -> str:
    """Olaydaki ajan: üretilmiş dosyada iki tarafın satırını birden tutar (+ app.txt'i çözer)."""
    root = Path(body["project_path"])
    branch = _BRANCH_RE.search(body["message"]).group(1)
    _git(root, "merge", "--no-ff", branch, check=False)
    _write(root / _CONTRACT, "// generated - do not edit\nbase\na\nb\n// hash: aaaa\n// hash: bbbb\n")
    _write(root / "app.txt", "satır-1\nA-1 satırı\nB-2 satırı\nsatır-3\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--no-edit")
    return f"{branch} iki taraf korunarak birleştirildi.\nSTATUS: ok"


def _subjects(repo: Path, ref: str = "develop") -> list[str]:
    return _git(repo, "log", "--format=%s", ref).splitlines()


def _in_tree(repo: Path, rel: str, ref: str = "develop") -> bool:
    return subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-e", f"{ref}:{rel}"], capture_output=True, check=False,
    ).returncode == 0


def _line(repo: Path, item_id: str) -> str:
    return next(ln for ln in _backlog(repo).splitlines() if f"[{item_id}]" in ln)


def _sent_texts(messenger) -> list[str]:
    return [c.args[1] for c in messenger.send_text.call_args_list]


# ─────────────────────────────────────────────────────────────────────────────
# (1) Üretilmiş dosya çakışması
# ─────────────────────────────────────────────────────────────────────────────

class TestGeneratedConflict:

    async def test_conflict_only_in_generated_file_resolves_without_agent(self, env):
        repo = _make_generated_repo(env)
        bridge = FakeBridge(ContractAgents(repo))

        result = await _run(env, repo, bridge, metadata=_meta())

        assert (result["completed"], result["unmerged_branches"]) == (2, [])
        assert bridge.merge_calls() == []                   # token harcanmadı
        # Sonuç: tek üretilmiş içerik — iki tarafın satırları yan yana değil, üreticinin çıktısı.
        assert (repo / _CONTRACT).read_text() == _expected_contract("base", "a", "b")
        assert "chore(executor): B-2 üretilmiş dosyalar yeniden üretildi" in _subjects(repo)
        assert "- [x] [A-1]" in _backlog(repo) and "- [x] [B-2]" in _backlog(repo)
        assert _exec_branches(repo) == []
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)

    async def test_hand_merged_generated_file_is_regenerated_after_agent(self, env):
        repo = _make_generated_repo(env)
        bridge = FakeBridge(ContractAgents(repo, app_conflict=True, merge_agent=_hand_merging_agent))

        result = await _run(env, repo, bridge, metadata=_meta())

        assert (result["completed"], result["unmerged_branches"]) == (2, [])
        assert len(bridge.merge_calls()) == 1               # elle yazılmış dosya da çakıştı → ajan
        prompt = bridge.merge_calls()[0]["message"]
        assert "ELLE BİRLEŞTİRME" in prompt and f"`{_CONTRACT}`" in prompt and "gen.py" in prompt
        # Ajanın iki hash satırlı elle birleştirmesi taban dala girmedi; üretici yeniden üretti.
        assert (repo / _CONTRACT).read_text() == _expected_contract("base", "a", "b")
        assert "B-2 satırı" in (repo / "app.txt").read_text()
        assert "chore(executor): B-2 üretilmiş dosyalar yeniden üretildi" in _subjects(repo)
        assert _exec_branches(repo) == []
        _assert_clean(repo)

    async def test_failing_generator_keeps_branch_unmerged(self, env, _no_real_messenger_sends):
        repo = _make_generated_repo(env)
        bridge = FakeBridge(ContractAgents(repo, app_conflict=True, merge_agent=_hand_merging_agent))

        result = await _run(env, repo, bridge, metadata=_meta([sys.executable, "-c", "raise SystemExit(3)"]))

        branch = next(b for b in result["unmerged_branches"] if b.endswith("/B-2"))
        assert result["completed"] == 1
        assert _exec_branches(repo) == [branch]              # dal korunur
        assert "birleştirilemedi" in _line(repo, "B-2")
        # Elle birleştirilmiş sözleşme taban dala girmedi.
        assert "// hash: bbbb" not in _git(repo, "show", f"develop:{_CONTRACT}")
        assert not _in_tree(repo, "src/b.txt") and _in_tree(repo, "src/a.txt")
        assert subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", branch, "develop"], check=False,
        ).returncode != 0
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)

    async def test_without_rules_merge_agent_decides_as_before(self, env):
        repo = _make_generated_repo(env)
        bridge = FakeBridge(ContractAgents(repo, merge_agent=_hand_merging_agent))

        result = await _run(env, repo, bridge)

        assert result["completed"] == 2
        assert len(bridge.merge_calls()) == 1
        # Kural yokken de istem genel kuralı taşır; proje komutu anılmaz.
        prompt = bridge.merge_calls()[0]["message"]
        assert "ELLE BİRLEŞTİRME" in prompt and "gen.py" not in prompt


# ─────────────────────────────────────────────────────────────────────────────
# (2) `post-merge` kapısı
# ─────────────────────────────────────────────────────────────────────────────

class TestPostMergeGate:

    async def test_red_post_merge_rolls_back_clean_merge(self, env, tmp_path, _no_real_messenger_sends):
        log = tmp_path / "hook.log"
        repo = _make_repo(env.projects, _ITEMS, {".executor/worktree-hook": _hook_script(log, "post-merge", "B-2")})

        async def agent(body: dict) -> str:
            item_id = _item_id(body)
            wt = Path(body["project_path"])
            _write(wt / f"{item_id}.txt", f"{item_id}\n")
            _write(wt / ".executor/queue" / item_id / "comments.md", f"- [{item_id}] kuyruk notu\n")
            _commit_all(wt, f"feat: {item_id}")
            return _ok(item_id)

        bridge = FakeBridge(agent)
        result = await _run(env, repo, bridge)

        branch = next(b for b in _exec_branches(repo))
        assert branch.endswith("/B-2")
        assert result["completed"] == 1
        assert result["unmerged_branches"] == [branch]
        assert bridge.merge_calls() == []                   # kırık ağaç ajana verilmez
        # Taban dal B-2 ile ilerlemedi: kodu, commit'i ve kuyruğu yok.
        assert not _in_tree(repo, "B-2.txt") and not (repo / "B-2.txt").exists()
        assert "feat: B-2" not in _subjects(repo)
        assert not _in_tree(repo, ".executor/queue/B-2/comments.md")
        assert "B-2] kuyruk notu" not in (repo / "EXECUTORS_COMMENTS.md").read_text()
        # A-1 normal birleşti.
        assert _in_tree(repo, "A-1.txt") and "- [x] [A-1]" in _backlog(repo)
        line = _line(repo, "B-2")
        assert line.startswith("- [~]") and "birleştirilemedi" in line and "post-merge kancası kırmızı" in line
        assert "kanca bilerek başarısız" in line
        assert any("B-2" in t and "kanca bilerek başarısız" in t for t in _sent_texts(_no_real_messenger_sends))
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)

    async def test_red_post_merge_after_agent_resolution_fails_once(self, env, tmp_path, _no_real_messenger_sends):
        log = tmp_path / "hook.log"
        repo = _make_repo(env.projects, _ITEMS, {".executor/worktree-hook": _hook_script(log, "post-merge", "B-2")})

        async def agent(body: dict) -> str:
            if _is_merge(body):
                root = Path(body["project_path"])
                branch = _BRANCH_RE.search(body["message"]).group(1)
                _git(root, "merge", "--no-ff", branch, check=False)
                _write(root / "app.txt", "satır-1\nA-1 satırı\nB-2 satırı\nsatır-3\n")
                _git(root, "add", "-A")
                _git(root, "commit", "-q", "--no-edit")
                return f"{branch} birleştirildi.\nSTATUS: ok"
            item_id = _item_id(body)
            wt = Path(body["project_path"])
            if item_id == "B-2":
                await _until_done(repo, "A-1")
            _write(wt / "app.txt", f"satır-1\n{item_id} satırı\nsatır-3\n")
            _commit_all(wt, f"feat: {item_id}")
            return _ok(item_id)

        bridge = FakeBridge(agent)
        result = await _run(env, repo, bridge)

        assert result["completed"] == 1
        assert len(bridge.merge_calls()) == 1               # kırık ağaç için yeniden çözdürülmez
        assert [b.rsplit("/", 1)[-1] for b in result["unmerged_branches"]] == ["B-2"]
        assert _git(repo, "show", "develop:app.txt") == "satır-1\nA-1 satırı\nsatır-3\n"
        assert "birleştirilemedi" in _line(repo, "B-2")
        assert [b.rsplit("/", 1)[-1] for b in _exec_branches(repo)] == ["B-2"]
        _assert_no_worktrees(env, repo)
        _assert_clean(repo)


# ─────────────────────────────────────────────────────────────────────────────
# Birimler
# ─────────────────────────────────────────────────────────────────────────────

class TestUnits:

    def test_rules_from_metadata(self):
        from backend.features.backlog_executor._generated_files import generated_file_rules

        meta = json.dumps({"generated_files": [
            {"pattern": "./packages/api/src/*.gen.ts", "command": "pnpm --filter api gen"},
            {"pattern": "schema.json", "command": ["python3", "tools/gen.py"]},
            {"pattern": "/etc/passwd", "command": "x"},          # mutlak yol
            {"pattern": "../dış.ts", "command": "x"},            # depo dışı
            {"pattern": "a.ts"},                                  # komut yok
            {"pattern": "b.ts", "command": "'kapanmamış"},       # bozuk tırnak
            "metin",
        ]})
        rules = generated_file_rules({"metadata": meta})
        assert [(r.pattern, r.command) for r in rules] == [
            ("packages/api/src/*.gen.ts", ("pnpm", "--filter", "api", "gen")),
            ("schema.json", ("python3", "tools/gen.py")),
        ]
        assert rules[0].matches("packages/api/src/contract.gen.ts")
        assert not rules[0].matches("packages/api/src/contract.ts")
        assert generated_file_rules({"metadata": "{bozuk"}) == ()
        assert generated_file_rules({"metadata": None}) == ()
        assert generated_file_rules(None) == ()

    def test_prompt_rule_lists_project_generators(self):
        from backend.features.backlog_executor._generated_files import GeneratedFileRule
        from backend.features.backlog_executor._merge import PendingMerge, build_merge_agent_prompt

        args = (
            Path("/p/merge"), Path("/p/main"), "develop", "abcd1234",
            PendingMerge("A-1", "- [ ] [A-1] iş", "exec/abcd1234/A-1", 1), "exec/abcd1234/_merge/A-1",
        )
        plain = build_merge_agent_prompt(*args)
        assert "ELLE BİRLEŞTİRME" in plain and "checkout --theirs" not in plain
        rule = GeneratedFileRule("src/*.gen.ts", ("pnpm", "gen"))
        prompt = build_merge_agent_prompt(*args, (rule,))
        assert "`src/*.gen.ts` → `pnpm gen`" in prompt
        assert 'git -C "/p/merge" checkout --theirs' in prompt
