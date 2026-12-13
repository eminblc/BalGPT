"""EXEC-CLOSING-1 — koşu sonu kapanışı: ileri sarma ile push, ayrışmada durma, kardeş depo eşitleme.

Gerçek git: bare "gitea" + iki klon (biri sunucu klonu, biri "Mac'ten push eden" ikinci kopya).
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.features.backlog_executor._closing import (
    ClosingConfig,
    ClosingReport,
    MainRepoCloser,
    RepoReport,
    RepoState,
    RunCloser,
    SiblingSyncer,
    is_clean_finish,
)
from backend.features.backlog_executor._closing_report import ClosingMessenger
from backend.features.backlog_executor._git import GitClient


def _git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


def _identity(path: Path) -> None:
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")
    _git(path, "config", "commit.gpgsign", "false")


def _commit(path: Path, name: str, text: str, message: str) -> None:
    (path / name).write_text(text, encoding="utf-8")
    _git(path, "add", name)
    _git(path, "commit", "-q", "-m", message)


@pytest.fixture
def world(tmp_path: Path) -> SimpleNamespace:
    """projects/{main,docs} + bare gitea/{main,docs}.git; her klonun ikinci kopyası `other_*`."""
    projects = tmp_path / "projects"
    projects.mkdir()
    remotes = tmp_path / "gitea"
    remotes.mkdir()
    out = {}
    for name, branch in (("my-project", "develop"), ("my-project-docs", "main")):
        bare = remotes / f"{name}.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", branch, str(bare)], check=True)
        seed = tmp_path / f"seed-{name}"
        subprocess.run(["git", "init", "-q", "-b", branch, str(seed)], check=True)
        _identity(seed)
        _commit(seed, "BACKLOG.md", "- [ ] [A-001] x\n", "ilk")
        _git(seed, "remote", "add", "gitea", str(bare))
        _git(seed, "push", "-q", "gitea", branch)
        clone = projects / name
        subprocess.run(["git", "clone", "-q", "-o", "gitea", str(bare), str(clone)], check=True)
        _identity(clone)
        other = tmp_path / f"other-{name}"
        subprocess.run(["git", "clone", "-q", "-o", "gitea", str(bare), str(other)], check=True)
        _identity(other)
        out[name] = SimpleNamespace(bare=bare, clone=clone, other=other, branch=branch)
    return SimpleNamespace(projects=projects, main=out["my-project"], docs=out["my-project-docs"])


def _cfg(world, *, remote: str = "gitea", siblings: tuple[str, ...] = ("../my-project-docs",)) -> ClosingConfig:
    meta = {"executor_closing": {"remote": remote, "branch": "develop", "siblings": list(siblings)}}
    project = {"path": str(world.main.clone), "metadata": json.dumps(meta)}
    return ClosingConfig.from_project(project, world.projects)


class _Unlocked:
    def check(self, _repo):
        return SimpleNamespace(locked=False, reason="")


class _Locked:
    def check(self, _repo):
        return SimpleNamespace(locked=True, reason="bakım")


def _closer(lock=None) -> MainRepoCloser:
    return MainRepoCloser(GitClient(), lock or _Unlocked())


# ── Ana klon ────────────────────────────────────────────────────────────


async def test_izlenen_degisiklik_commitlenir_ve_ileri_sarma_ile_gonderilir(world):
    (world.main.clone / "BACKLOG.md").write_text("- [x] [A-001] x\n", encoding="utf-8")
    (world.main.clone / "izlenmeyen.txt").write_text("sır", encoding="utf-8")
    report = await _closer().close(_cfg(world), "abcd1234")
    assert report.state is RepoState.PUSHED and report.committed == 1
    assert _git(world.main.bare, "rev-parse", "develop") == _git(world.main.clone, "rev-parse", "HEAD")
    assert "koşu sonu kapanışı" in _git(world.main.clone, "log", "-1", "--format=%s")
    # izlenmeyen dosya commit'e girmez, yerinde kalır
    assert "izlenmeyen.txt" not in _git(world.main.clone, "show", "--name-only", "--format=", "HEAD")
    assert (world.main.clone / "izlenmeyen.txt").exists()


async def test_uzak_ilerlemisse_durur_hicbir_seyi_ezmez(world):
    _commit(world.main.other, "mac.txt", "mac", "Mac'ten")
    _git(world.main.other, "push", "-q", "gitea", "develop")
    remote_before = _git(world.main.bare, "rev-parse", "develop")
    _commit(world.main.clone, "sunucu.txt", "s", "executor işi")
    report = await _closer().close(_cfg(world), "r")
    assert report.state is RepoState.DIVERGED
    assert _git(world.main.bare, "rev-parse", "develop") == remote_before
    assert _git(world.main.clone, "log", "-1", "--format=%s") == "executor işi"


async def test_esitse_gonderilmez(world):
    report = await _closer().close(_cfg(world), "r")
    assert report.state is RepoState.UP_TO_DATE and report.committed == 0


async def test_push_kilidinde_commit_yerelde_kalir(world):
    (world.main.clone / "BACKLOG.md").write_text("- [x] [A-001] x\n", encoding="utf-8")
    report = await _closer(_Locked()).close(_cfg(world), "r")
    assert report.state is RepoState.LOCKED and report.committed == 1
    assert _git(world.main.bare, "rev-parse", "develop") != _git(world.main.clone, "rev-parse", "HEAD")


async def test_github_remote_reddedilir(world):
    _git(world.main.clone, "remote", "add", "github", str(world.main.bare))
    report = await _closer().close(_cfg(world, remote="github"), "r")
    assert report.state is RepoState.REFUSED


async def test_beklenmeyen_dalda_gonderilmez(world):
    _git(world.main.clone, "checkout", "-q", "-b", "deneme")
    report = await _closer().close(_cfg(world), "r")
    assert report.state is RepoState.WRONG_BRANCH


# ── Kardeş depo ─────────────────────────────────────────────────────────


async def test_kardes_temiz_ve_geride_ise_ileri_sarilir(world):
    _commit(world.docs.other, "DONE.md", "yeni", "Mac'te DONE")
    _git(world.docs.other, "push", "-q", "gitea", "main")
    report = await SiblingSyncer(GitClient()).sync(world.docs.clone)
    assert report.state is RepoState.PULLED
    assert _git(world.docs.clone, "rev-parse", "HEAD") == _git(world.docs.bare, "rev-parse", "main")


async def test_kardes_kirliyse_dokunulmaz(world):
    _commit(world.docs.other, "DONE.md", "yeni", "Mac'te DONE")
    _git(world.docs.other, "push", "-q", "gitea", "main")
    before = _git(world.docs.clone, "rev-parse", "HEAD")
    (world.docs.clone / "BACKLOG.md").write_text("yarım iş", encoding="utf-8")
    report = await SiblingSyncer(GitClient()).sync(world.docs.clone)
    assert report.state is RepoState.DIRTY
    assert _git(world.docs.clone, "rev-parse", "HEAD") == before


async def test_kardes_ondeyse_yalniz_raporlanir(world):
    _commit(world.docs.clone, "yerel.md", "y", "gönderilmemiş")
    report = await SiblingSyncer(GitClient()).sync(world.docs.clone)
    assert report.state is RepoState.AHEAD


def test_proje_dizini_disindaki_kardes_yok_sayilir(world):
    cfg = _cfg(world, siblings=("../my-project-docs", "../../disarida"))
    assert [p.name for p in cfg.siblings] == ["my-project-docs"]


def test_metadata_yoksa_kapanis_yok(world):
    assert ClosingConfig.from_project({"path": str(world.main.clone), "metadata": "{}"}, world.projects) is None


# ── Akış + kural + rapor ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("result", "dry_run", "cancel", "clean"),
    [
        ({"run_id": "r1", "fault": ""}, False, False, True),
        ({"run_id": "r1", "fault": "bridge 500"}, False, False, False),
        ({"run_id": "r1"}, True, False, False),
        ({"run_id": "r1"}, False, True, False),
        ({"run_id": ""}, False, False, False),
        ({"run_id": "r1", "chain": {"stop": "fault"}}, False, False, False),
        ({"run_id": "r1", "chain": {"stop": "cancelled"}}, False, False, False),
        ({"run_id": "r1", "chain": {"stop": "no_items"}}, False, False, True),
    ],
)
def test_temiz_bitis_kurali(result, dry_run, cancel, clean):
    assert is_clean_finish(result, dry_run=dry_run, cancel_requested=cancel) is clean


async def test_akis_ana_klon_sonra_kardesler_tek_rapor(world):
    sent = []

    class _Reporter:
        async def report(self, report: ClosingReport, project_name: str) -> None:
            sent.append((report, project_name))

    (world.main.clone / "BACKLOG.md").write_text("- [x] [A-001] x\n", encoding="utf-8")
    report = await RunCloser(_closer(), SiblingSyncer(GitClient()), _Reporter()).close(_cfg(world), label="r", project_name="my-project")
    assert [r.state for r in [report.main, *report.siblings]] == [RepoState.PUSHED, RepoState.UP_TO_DATE]
    assert len(sent) == 1 and sent[0][1] == "my-project"
    assert report.to_dict()["main"]["state"] == "pushed"


def test_rapor_metni_dikkat_isteyen_durumu_isaretler():
    ok = ClosingReport(RepoReport("my-project", RepoState.PUSHED, "2 commit → gitea/develop", 3))
    bad = ClosingReport(RepoReport("my-project", RepoState.DIVERGED, "gitea/develop ilerlemiş"))
    messenger = ClosingMessenger()
    assert messenger.text(ok, "my-project").startswith("✅") and "3 izlenen dosya" in messenger.text(ok, "my-project")
    assert messenger.text(bad, "my-project").startswith("⚠️")


# ── runner._close_run: koşuyu asla düşürmez, yalnız temiz bitişte çağırır ─────


class _FakeCloser:
    def __init__(self, fail: bool = False) -> None:
        self.calls = []
        self._fail = fail

    async def close(self, cfg, *, label, project_name):
        self.calls.append((cfg.remote, label, project_name))
        if self._fail:
            raise RuntimeError("kapanış patladı")
        return ClosingReport(RepoReport("my-project", RepoState.PUSHED))


def _patch_runner(monkeypatch, world, settings, closer):
    import backend.features.backlog_executor._closing as closing_mod
    import backend.features.backlog_executor.runner as runner_mod

    meta = {"executor_closing": {"remote": "gitea", "branch": "develop"}}

    async def _project_get(_pid):
        return {"name": "my-project", "path": str(world.main.clone), "metadata": json.dumps(meta)}

    monkeypatch.setattr(runner_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(runner_mod, "project_get", _project_get)
    monkeypatch.setattr(closing_mod, "create_run_closer", lambda: closer)
    return runner_mod.BacklogExecutorAgent()


def _settings(world, enabled=True):
    return SimpleNamespace(backlog_closing_enabled=enabled, resolved_projects_dir=world.projects)


async def test_close_run_temiz_bitiste_cagirir_ve_sonuca_yazar(world, monkeypatch):
    closer = _FakeCloser()
    agent = _patch_runner(monkeypatch, world, _settings(world), closer)
    result = {"run_id": "abcd1234ef", "fault": ""}
    await agent._close_run("my-project", result, False, False)
    assert closer.calls == [("gitea", "abcd1234", "my-project")]
    assert result["closing"]["main"]["state"] == "pushed"


async def test_close_run_kuru_calismada_ve_kapaliyken_cagirmaz(world, monkeypatch):
    closer = _FakeCloser()
    agent = _patch_runner(monkeypatch, world, _settings(world), closer)
    await agent._close_run("my-project", {"run_id": "r"}, True, False)
    agent = _patch_runner(monkeypatch, world, _settings(world, enabled=False), closer)
    await agent._close_run("my-project", {"run_id": "r"}, False, False)
    assert closer.calls == []


async def test_close_run_ayari_tasimayan_sahte_ayarda_kosuyu_dusurmez(world, monkeypatch):
    closer = _FakeCloser()
    agent = _patch_runner(monkeypatch, world, SimpleNamespace(), closer)
    result = {"run_id": "r"}
    await agent._close_run("my-project", result, False, False)
    assert closer.calls == [] and "closing" not in result


async def test_close_run_kapanis_patlasa_da_sonuc_bozulmaz(world, monkeypatch):
    agent = _patch_runner(monkeypatch, world, _settings(world), _FakeCloser(fail=True))
    result = {"run_id": "r", "completed": 3}
    await agent._close_run("my-project", result, False, False)
    assert result == {"run_id": "r", "completed": 3}


def test_gercek_ayar_nesnesi_proje_dizinini_ozellik_olarak_verir():
    """Sahte ayar gerçek `Settings` ile aynı biçimde olmalı — `_close_run` onu özellik olarak okur."""
    from backend.config import Settings

    assert isinstance(Settings.__dict__["resolved_projects_dir"], property)
    assert hasattr(Settings(), "backlog_closing_enabled")
