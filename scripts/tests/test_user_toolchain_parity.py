"""EXEC-AGENT-USER-TOOLCHAIN-PATH-1 — Python `UserToolchainPath` ≡ Bridge `UserToolchainPath`.

Ortak tablo `tests/fixtures/user_toolchain_parity.json`; Bridge tarafı aynı tabloyu
`claude-code-bridge/test/user_toolchain_parity.test.js`'te koşar. nvm ağacı gerçek dosya
sisteminde (geçici ev dizini) kurulur. Sonda executor'ın git'i ve `.executor/worktree-hook`'u
çıplak systemd PATH'iyle doğduğunda kullanıcı araçlarını gördüğü uçtan uca doğrulanır.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

from backend.features.backlog_executor import _subprocess_env
from backend.features.backlog_executor._git import GitClient
from backend.features.backlog_executor._hooks import HookPhase, WorktreeHook
from backend.features.backlog_executor._user_toolchain import (
    SYSTEM_DEFAULT_PATH,
    NodeVersionResolver,
    UserToolchainPath,
    parse_nvmrc,
)

_FIXTURE = Path(__file__).parent / "fixtures" / "user_toolchain_parity.json"
_TABLE = json.loads(_FIXTURE.read_text(encoding="utf-8"))
_BARE_SYSTEMD_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/snap/bin"


def _make_home(base: Path, default_alias: str | None = None, pnpm: bool = False, local_bin: bool = False) -> Path:
    home = Path(os.path.realpath(base))
    nvm = home / ".nvm"
    for v in _TABLE["installed"]:
        (nvm / "versions" / "node" / v / "bin").mkdir(parents=True, exist_ok=True)
    for v in _TABLE["broken_installs"]:
        (nvm / "versions" / "node" / v).mkdir(parents=True, exist_ok=True)
    for name, target in _TABLE["aliases"].items():
        (nvm / "alias" / name).parent.mkdir(parents=True, exist_ok=True)
        (nvm / "alias" / name).write_text(f"{target}\n", encoding="utf-8")
    if default_alias:
        (nvm / "alias" / "default").write_text(f"{default_alias}\n", encoding="utf-8")
    if pnpm:
        (home / ".local" / "share" / "pnpm").mkdir(parents=True, exist_ok=True)
    if local_bin:
        (home / ".local" / "bin").mkdir(parents=True, exist_ok=True)
    (home / "proj").mkdir(exist_ok=True)
    return home


@pytest.fixture(scope="module")
def resolver(tmp_path_factory) -> NodeVersionResolver:
    return NodeVersionResolver(_make_home(tmp_path_factory.mktemp("tc")) / ".nvm")


@pytest.mark.parametrize("case", _TABLE["resolve_cases"], ids=[c["name"] for c in _TABLE["resolve_cases"]])
def test_resolve_matches_bridge_table(resolver, case):
    assert resolver.resolve(case["spec"]) == case["expect"]


@pytest.mark.parametrize("case", _TABLE["select_cases"], ids=[c["name"] for c in _TABLE["select_cases"]])
def test_node_version_for_matches_bridge_table(tmp_path, case):
    home = _make_home(tmp_path, default_alias=case["default"])
    for rel, text in case["nvmrc"].items():
        (home / rel).mkdir(parents=True, exist_ok=True)
        (home / rel / ".nvmrc").write_text(text, encoding="utf-8")
    cwd = home / case["cwd"] if case["cwd"] else None
    if cwd:
        cwd.mkdir(parents=True, exist_ok=True)
    assert UserToolchainPath(home).node_version_for(cwd) == case["expect"]


@pytest.mark.parametrize("case", _TABLE["path_cases"], ids=[c["name"] for c in _TABLE["path_cases"]])
def test_apply_path_order_matches_bridge_table(tmp_path, case):
    home = _make_home(
        tmp_path,
        default_alias="26" if "node" in case["dirs"] else None,
        pnpm="pnpm" in case["dirs"],
        local_bin="local_bin" in case["dirs"],
    )
    real = {
        "node": str(home / ".nvm" / "versions" / "node" / "v26.13.1" / "bin"),
        "pnpm": str(home / ".local" / "share" / "pnpm"),
        "local_bin": str(home / ".local" / "bin"),
    }
    path = case["path"]
    for key, value in real.items():
        path = path.replace(f"@{key}", value)
    env = UserToolchainPath(home).apply({"PATH": path}, home / "proj")
    assert env["PATH"].split(":") == [real.get(p, p) for p in case["expect"]]


def test_apply_sets_nvm_bin_and_pnpm_home_without_mutating_source(tmp_path):
    home = _make_home(tmp_path, default_alias="26", pnpm=True)
    src = {"PATH": "/usr/bin", "HOME": str(home)}
    env = UserToolchainPath(home).apply(src, home / "proj")
    assert env["NVM_BIN"] == str(home / ".nvm" / "versions" / "node" / "v26.13.1" / "bin")
    assert env["PNPM_HOME"] == str(home / ".local" / "share" / "pnpm")
    assert src == {"PATH": "/usr/bin", "HOME": str(home)}


def test_apply_is_noop_without_toolchain_dirs(tmp_path):
    """Docker: ev dizininde nvm/pnpm/~/.local/bin yok → ortam aynen kalır."""
    env = UserToolchainPath(tmp_path).apply({"PATH": "/usr/bin:/bin"}, tmp_path)
    assert env == {"PATH": "/usr/bin:/bin"}


def test_from_env_reads_nvm_dir(tmp_path):
    home = _make_home(tmp_path, default_alias="20")
    tc = UserToolchainPath.from_env({"HOME": "/nonexistent", "NVM_DIR": str(home / ".nvm")})
    assert tc.node_version_for(None) == "v20.20.2"


def test_parse_nvmrc_first_meaningful_line():
    assert parse_nvmrc("\n\n  v26 \n") == "v26"
    assert parse_nvmrc("# yalnız yorum\n") == ""
    assert "/usr/bin" in SYSTEM_DEFAULT_PATH.split(":")


# ── Uçtan uca: çıplak systemd PATH'i → executor alt süreçleri ────────────────


def _fake_tool(directory: Path, name: str, output: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    tool = directory / name
    tool.write_text(f"#!/bin/sh\necho {output}\n", encoding="utf-8")
    tool.chmod(0o755)


@pytest.fixture()
def bare_systemd_home(tmp_path, monkeypatch) -> Path:
    home = _make_home(tmp_path, default_alias="26", pnpm=True, local_bin=True)
    _fake_tool(home / ".nvm" / "versions" / "node" / "v20.20.2" / "bin", "node", "v20.20.2")
    _fake_tool(home / ".nvm" / "versions" / "node" / "v26.13.1" / "bin", "node", "v26.13.1")
    _fake_tool(home / ".local" / "share" / "pnpm", "pnpm", "10.0.0")
    _fake_tool(home / ".local" / "bin", "uv", "uv-0.9.0")
    (home / "proj" / ".nvmrc").write_text("20\n", encoding="utf-8")
    monkeypatch.setenv("PATH", _BARE_SYSTEMD_PATH)
    monkeypatch.setenv("HOME", str(home))
    for name in ("NVM_DIR", "NVM_BIN", "PNPM_HOME"):
        monkeypatch.delenv(name, raising=False)
    return home


def test_scrubbed_env_sees_user_toolchain_under_bare_systemd_path(bare_systemd_home):
    cwd = bare_systemd_home / "proj"
    env = _subprocess_env.scrubbed_env(cwd=cwd)

    def run(cmd: str) -> str:
        return subprocess.run(["/bin/sh", "-c", cmd], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout.strip()

    assert run("node -v") == "v20.20.2"
    assert run("pnpm -v") == "10.0.0"
    assert run("uv --version") == "uv-0.9.0"
    assert _BARE_SYSTEMD_PATH in env["PATH"]


def test_worktree_hook_runs_with_project_node(bare_systemd_home):
    root = bare_systemd_home / "proj"
    hook = root / ".executor" / "worktree-hook"
    hook.parent.mkdir()
    hook.write_text('#!/bin/sh\nnode -v; pnpm -v; uv --version\n', encoding="utf-8")
    hook.chmod(0o755)
    res = asyncio.run(WorktreeHook(root, "run1", 1).run(HookPhase.SETUP, root, 0))
    assert res.ok, res.output
    assert res.output.split() == ["v20.20.2", "10.0.0", "uv-0.9.0"]


def test_git_hooks_run_with_project_node(bare_systemd_home):
    """CheckoutCommitter → GitClient: husky benzeri pre-commit kancası proje Node'unu bulur."""
    repo = bare_systemd_home / "proj"
    git = GitClient()
    for args in (("init", "-q"), ("config", "user.email", "t@example.com"), ("config", "user.name", "t")):
        assert asyncio.run(git.run(repo, *args)).ok
    pre_commit = repo / ".git" / "hooks" / "pre-commit"
    pre_commit.write_text('#!/bin/sh\nnode -v > "$(git rev-parse --show-toplevel)/../node-seen.txt"\n', encoding="utf-8")
    pre_commit.chmod(0o755)
    (repo / "a.txt").write_text("a", encoding="utf-8")
    assert asyncio.run(git.run(repo, "add", "a.txt")).ok
    res = asyncio.run(git.run(repo, "commit", "-q", "-m", "x"))
    assert res.ok, res.tail()
    assert (bare_systemd_home / "node-seen.txt").read_text(encoding="utf-8").strip() == "v20.20.2"
