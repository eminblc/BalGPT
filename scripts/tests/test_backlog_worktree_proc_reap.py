"""EXEC-WORKTREE-PROC-REAP-001 — madde/koşu kapanışı worktree'nin süreçlerini öldürür.

Olay: silinmiş bir executor worktree'sinden kalan bir geliştirme sunucusu günlerce bütün
arayüzlerde dinledi — madde ajanı arka planda süreç başlatmış, koşu worktree'yi silmiş ama
süreci bırakmıştı. Kapanış artık worktree dizininde cwd'si ya da açık dosyası olan süreçlere
önce SIGTERM, süre sonunda SIGKILL gönderir, sonra worktree'yi siler; öldürülenler günlüğe yazılır.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

# Worktree koşusu düzeneği (sahte Bridge, depo kurulumu, runner çağrısı) ortak test modülünden.
from tests.test_backlog_executor_worktree import (  # noqa: F401 — fikstürler bu modülde kullanılır
    FakeBridge,
    _make_repo,
    _ok,
    _reset_runtime_state,
    _run,
    env,
)

_SLEEP = [sys.executable, "-c", "import time; time.sleep(300)"]
_IGNORE_TERM = [
    sys.executable, "-c",
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('hazır', flush=True); time.sleep(300)",
]


def _spawn(cmd: list[str], cwd: Path) -> subprocess.Popen:
    # Ayrı oturum: ajanın `nohup … &` ile bıraktığı, süreç grubu öldürmesinden kaçan süreç gibi.
    return subprocess.Popen(cmd, cwd=str(cwd), start_new_session=True,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def _wait_dead(proc: subprocess.Popen, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def procs():
    started: list[subprocess.Popen] = []
    yield started
    for proc in started:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def _reaper(grace: float = 5.0):
    from backend.features.backlog_executor._process_reaper import default_process_reaper

    return default_process_reaper(grace_seconds=grace)


def _dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return Path(os.path.realpath(path))


class TestProcessReaper:

    async def test_process_with_cwd_in_tree_is_terminated_and_logged(self, tmp_path, procs, caplog):
        wt = _dir(tmp_path / "wt")
        proc = _spawn(_SLEEP, wt)
        procs.append(proc)

        with caplog.at_level(logging.WARNING):
            report = await _reaper().reap(wt)

        assert _wait_dead(proc)
        assert proc.pid in report.terminated
        assert str(proc.pid) in caplog.text

    async def test_process_with_open_file_in_tree_is_terminated(self, tmp_path, procs):
        wt = _dir(tmp_path / "wt")
        (wt / "server.log").write_text("", encoding="utf-8")
        elsewhere = _dir(tmp_path / "elsewhere")
        holder = [sys.executable, "-c",
                  f"import time; f = open({str(wt / 'server.log')!r}); time.sleep(300)"]
        proc = _spawn(holder, elsewhere)
        procs.append(proc)
        time.sleep(0.5)   # dosya açılsın

        await _reaper().reap(wt)

        assert _wait_dead(proc)

    async def test_term_ignoring_process_is_killed_after_grace(self, tmp_path, procs):
        wt = _dir(tmp_path / "wt")
        proc = _spawn(_IGNORE_TERM, wt)
        procs.append(proc)
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "hazır".encode()  # SIGTERM artık yok sayılıyor

        report = await _reaper(grace=0.5).reap(wt)

        assert _wait_dead(proc)
        assert proc.pid in report.killed

    async def test_processes_outside_tree_and_excluded_paths_survive(self, tmp_path, procs):
        run = _dir(tmp_path / "run")
        w1, w10, keep = _dir(run / "w1"), _dir(tmp_path / "run-w10" / "w10"), _dir(run / "kept")
        sibling = _spawn(_SLEEP, w10)
        kept = _spawn(_SLEEP, keep)
        victim = _spawn(_SLEEP, w1)
        procs.extend([sibling, kept, victim])

        await _reaper().reap(run, exclude=(keep,))

        assert _wait_dead(victim)
        assert sibling.poll() is None and kept.poll() is None

    async def test_reaper_never_kills_itself(self, tmp_path):
        wt = _dir(tmp_path / "wt")
        log = open(wt / "own.log", "w", encoding="utf-8")   # bu süreç de ağaçta dosya tutuyor
        try:
            report = await _reaper().reap(wt)
        finally:
            log.close()
        assert os.getpid() not in report.terminated and os.getpid() not in report.killed


class TestFinders:
    """Sunucu Linux'ta `/proc`, Mac'te `lsof` koşar — ikisi de platformdan bağımsız sınanır."""

    def _fake_proc(self, tmp_path: Path, pid: int, cwd: str, fds: tuple[str, ...] = (), comm: str = "node") -> Path:
        proc = tmp_path / "proc"
        entry = proc / str(pid)
        (entry / "fd").mkdir(parents=True)
        os.symlink(cwd, entry / "cwd")
        for n, target in enumerate(fds, start=3):
            os.symlink(target, entry / "fd" / str(n))
        (entry / "comm").write_text(comm + "\n", encoding="utf-8")
        return proc

    def test_procfs_matches_cwd_open_file_and_deleted_tree(self, tmp_path):
        from backend.features.backlog_executor._process_reaper import ProcfsProcessFinder

        proc = self._fake_proc(tmp_path, 101, "/srv/wt/run/w1/apps/admin", comm="next-server")
        self._fake_proc(tmp_path, 102, "/home/u", fds=("/dev/null", "/srv/wt/run/w1/server.log"))
        self._fake_proc(tmp_path, 103, "/srv/wt/run/w1 (deleted)")
        self._fake_proc(tmp_path, 104, "/srv/wt/run/w10")
        (proc / "self").mkdir()   # sayı olmayan girdiler atlanır

        hits = ProcfsProcessFinder(proc).find(Path("/srv/wt/run/w1"))

        assert set(hits) == {101, 102, 103}
        assert hits[101].name == "next-server"
        assert hits[102].path == "/srv/wt/run/w1/server.log"
        assert set(ProcfsProcessFinder(proc).find(Path("/srv/wt/run/w1"), pids=[102, 104])) == {102}

    def test_lsof_output_is_parsed_per_process(self):
        from backend.features.backlog_executor._process_reaper import LsofProcessFinder

        out = "p10\ncnode\nn/\nn/srv/wt/w1/x.log\np11\ncbash\nn/srv/wt/w10\np12\ncsleep\nn/srv/wt/w1\n"
        hits = LsofProcessFinder._parse(out, "/srv/wt/w1")
        assert set(hits) == {10, 12}
        assert hits[10].name == "node" and hits[10].path == "/srv/wt/w1/x.log"


class TestWorktreeRunReapsItemProcesses:

    async def test_background_process_left_by_item_is_gone_after_run(self, env, procs):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n- [ ] [B-2] ikinci\n")

        async def handle(body: dict) -> str:
            item_id = body["session_id"].removeprefix("executor_")
            procs.append(_spawn(_SLEEP, Path(body["project_path"])))
            await asyncio.sleep(0)
            return _ok(item_id)

        result = await _run(env, repo, FakeBridge(handle), parallel=2)

        assert result["completed"] == 2
        assert len(procs) == 2
        assert all(_wait_dead(proc, timeout=10) for proc in procs), [p.pid for p in procs if p.poll() is None]
