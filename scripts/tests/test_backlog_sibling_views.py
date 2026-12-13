"""EXEC-SIBLING-VIEW-1 — worktree koşusunda kardeş depoların salt-okunur görünümü."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

from backend.features.backlog_executor._git import GitClient
from backend.features.backlog_executor._sibling_views import SiblingViews, sibling_view_sources
from backend.features.backlog_executor._worktree_run import WorktreePromptContext, WorktreeRun
from backend.features.backlog_executor.runner import BacklogExecutorAgent


def _git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo(path: Path, files: dict[str, str]) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")
    _git(path, "config", "commit.gpgsign", "false")
    for name, text in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "ilk")
    return path


def _layout(tmp_path: Path) -> SimpleNamespace:
    projects = tmp_path / "projects"
    docs = _repo(projects / "my-project-docs", {"reports/done/rapor.md": "rapor içeriği\n"})
    run_dir = projects / ".exec-worktrees" / "my-project" / "abcd1234"
    (run_dir / "w1").mkdir(parents=True)
    return SimpleNamespace(projects=projects, docs=docs, run_dir=run_dir)


async def test_gorunum_acilir_slottan_goreli_cozulur_ve_kapaninca_kalmaz(tmp_path):
    w = _layout(tmp_path)
    views = SiblingViews(GitClient(), w.run_dir, (w.docs,))
    await views.open()
    assert views.names == ("../my-project-docs",)
    from_slot = (w.run_dir / "w1" / "../my-project-docs/reports/done/rapor.md").resolve()
    assert from_slot.read_text(encoding="utf-8") == "rapor içeriği\n"
    await views.close()
    assert not (w.run_dir / "my-project-docs").exists()
    assert len(_git(w.docs, "worktree", "list").splitlines()) == 1  # yalnız canlı klon


async def test_gorunume_yazmak_canli_kardesi_etkilemez(tmp_path):
    w = _layout(tmp_path)
    views = SiblingViews(GitClient(), w.run_dir, (w.docs,))
    await views.open()
    (w.run_dir / "my-project-docs" / "reports/done/rapor.md").write_text("ajan yanlışlıkla yazdı\n", encoding="utf-8")
    await views.close()
    assert (w.docs / "reports/done/rapor.md").read_text(encoding="utf-8") == "rapor içeriği\n"
    assert _git(w.docs, "status", "--porcelain") == ""


async def test_onceki_kosudan_kalan_olu_kayit_temizlenip_yeniden_acilir(tmp_path):
    w = _layout(tmp_path)
    first = SiblingViews(GitClient(), w.run_dir, (w.docs,))
    await first.open()
    shutil.rmtree(w.run_dir / "my-project-docs")  # havuzun koşu dizinini topluca silmesi gibi
    second = SiblingViews(GitClient(), w.run_dir, (w.docs,))
    await second.open()
    assert second.names == ("../my-project-docs",)
    await second.close()


async def test_acilamayan_gorunum_kosuyu_durdurmaz(tmp_path):
    w = _layout(tmp_path)
    not_a_repo = w.projects / "bos"
    not_a_repo.mkdir()
    views = SiblingViews(GitClient(), w.run_dir, (not_a_repo,))
    await views.open()
    assert views.names == ()
    await views.close()


def test_kaynaklar_metadata_dan_ve_proje_dizini_icinden(tmp_path):
    projects = tmp_path / "projects"
    (projects / "my-project").mkdir(parents=True)
    meta = {"executor_sibling_views": ["../my-project-docs", "../../disarida"]}
    project = {"path": str(projects / "my-project"), "metadata": json.dumps(meta)}
    assert [p.name for p in sibling_view_sources(project, projects)] == ["my-project-docs"]
    assert sibling_view_sources({"path": str(projects / "my-project"), "metadata": "{}"}, projects) == ()


def test_istem_kurali_yalniz_gorunum_varken():
    with_views = WorktreePromptContext(item_id="A-1", branch="exec/x/A-1", main_root="/k", sibling_views=("../my-project-docs",))
    without = WorktreePromptContext(item_id="A-1", branch="exec/x/A-1", main_root="/k")
    item = {"item_id": "A-1", "text": "t"}
    assert "`../my-project-docs`" in BacklogExecutorAgent._worktree_prompt_rules(item, with_views)
    assert "salt-okunur görünüm" not in BacklogExecutorAgent._worktree_prompt_rules(item, without)


def test_sahte_ayarda_kardes_kaynagi_yok(monkeypatch):
    import backend.features.backlog_executor.runner as runner_mod

    monkeypatch.setattr(runner_mod, "get_settings", lambda: SimpleNamespace())
    assert BacklogExecutorAgent._sibling_sources({"path": "/x", "metadata": "{}"}) == ()


class _Recorder:
    def __init__(self, log: list[str], name: str) -> None:
        self._log, self._name = log, name

    async def open(self) -> None:
        self._log.append(f"{self._name}.open")

    async def close(self) -> None:
        self._log.append(f"{self._name}.close")

    async def setup(self) -> None:
        self._log.append(f"{self._name}.setup")

    async def teardown(self) -> None:
        self._log.append(f"{self._name}.teardown")

    names = ("../my-project-docs",)
    slots: list = []


class _Progress:
    async def update(self, **_kw) -> None:
        return None


async def test_worktree_run_gorunumleri_havuzdan_sonra_acar_sokumden_once_kapatir():
    log: list[str] = []
    run = WorktreeRun(
        layout=SimpleNamespace(base_branch="develop", run_dir=Path("/yok")), pool=_Recorder(log, "pool"),
        merger=None, committer=None, landing=None, merges=None, merge_workspace=None, services=None, backlog_path=Path("/yok/BACKLOG.md"),
        file_lock=None, progress=_Progress(), abort=None, views=_Recorder(log, "views"),
    )
    await run.setup()
    await run.teardown()
    assert log == ["pool.setup", "views.open", "views.close", "pool.teardown"]
