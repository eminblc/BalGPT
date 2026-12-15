"""PUSHLOCK-1 — push kilidi testleri.

Kapsam: `GitPushLock` yol çözümleme (normal klon / worktree / submodule / bare /
depo-değil), kilit okuma ve fail-closed davranışı, `describe()` metninin
açıklayıcılığı, `GitOps.push()`'un kilitliyken git'e HİÇ gitmemesi, RCC
`git_push` tool'unun `push_locked` hatası ve `scripts/git-push-lock.sh`'ın
lock/unlock döngüsünün (izole bir kopya depoda) hâlâ çalıştığı.

"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.git_push_lock import GitPushLock, PushLockState, get_push_lock


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


# ── Yardımcılar ───────────────────────────────────────────────────

def _make_repo(root: Path) -> Path:
    """Normal klon iskeleti: <root>/.git/ dizini."""
    (root / ".git").mkdir(parents=True)
    return root


def _make_worktree(main_repo: Path, wt: Path, name: str = "wt1") -> Path:
    """Linked worktree iskeleti: .git DOSYASI ana deponun worktrees/ dizinine bakar."""
    (main_repo / ".git" / "worktrees" / name).mkdir(parents=True)
    wt.mkdir(parents=True)
    (wt / ".git").write_text(f"gitdir: {main_repo}/.git/worktrees/{name}\n", encoding="utf-8")
    return wt


# ══════════════════════════════════════════════════════════════════
# GitPushLock — yol çözümleme
# ══════════════════════════════════════════════════════════════════

def test_unlocked_when_no_lock_file(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    assert GitPushLock().check(repo) == PushLockState(locked=False)


def test_locked_when_lock_file_present(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    (repo / ".git" / "push-lock").write_text("repo public, push kapalı", encoding="utf-8")

    state = GitPushLock().check(repo)
    assert state.locked is True
    assert state.reason == "repo public, push kapalı"
    assert state.lock_file == repo / ".git" / "push-lock"


def test_not_a_git_repo_is_not_locked(tmp_path):
    """Git deposu olmayan yol için kilit kararı verilmez — push zaten mümkün değil."""
    plain = tmp_path / "plain"
    plain.mkdir()
    assert GitPushLock().check(plain).locked is False


def test_worktree_sees_main_repo_lock(tmp_path):
    """Kilit ana depoda bir kez kurulur; linked worktree'ler de aynı kilidi görür."""
    main = _make_repo(tmp_path / "main")
    wt = _make_worktree(main, tmp_path / "wt")
    (main / ".git" / "push-lock").write_text("kilitli", encoding="utf-8")

    assert GitPushLock().check(wt).locked is True


def test_worktree_unlocked_when_main_repo_unlocked(tmp_path):
    main = _make_repo(tmp_path / "main")
    wt = _make_worktree(main, tmp_path / "wt")
    assert GitPushLock().check(wt).locked is False


def test_submodule_gitdir_file_resolved(tmp_path):
    """Submodule'ün .git dosyası doğrudan kendi ortak dizinine işaret eder."""
    parent = _make_repo(tmp_path / "parent")
    modules = parent / ".git" / "modules" / "sub"
    modules.mkdir(parents=True)
    sub = tmp_path / "parent" / "sub"
    sub.mkdir(parents=True)
    (sub / ".git").write_text(f"gitdir: {modules}\n", encoding="utf-8")
    (modules / "push-lock").write_text("alt modül kilitli", encoding="utf-8")

    assert GitPushLock().check(sub).locked is True


def test_bare_repo_lock(tmp_path):
    bare = tmp_path / "bare.git"
    (bare / "refs").mkdir(parents=True)
    (bare / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (bare / "push-lock").write_text("bare kilitli", encoding="utf-8")

    assert GitPushLock().check(bare).locked is True


def test_malformed_gitdir_file_is_not_locked(tmp_path):
    """`.git` dosyası bozuksa çözümleme başarısız → depo sayılmaz, çökmez."""
    repo = tmp_path / "broken"
    repo.mkdir()
    (repo / ".git").write_text("çöp içerik", encoding="utf-8")
    assert GitPushLock().check(repo).locked is False


def test_empty_lock_file_still_locks(tmp_path):
    """Boş kilit dosyası da kilittir — gerekçe yoksa genel metin kullanılır."""
    repo = _make_repo(tmp_path / "repo")
    (repo / ".git" / "push-lock").write_text("", encoding="utf-8")

    state = GitPushLock().check(repo)
    assert state.locked is True
    assert state.reason  # boş bırakılmaz


def test_directory_named_push_lock_is_ignored(tmp_path):
    """Kilit bir DOSYA olmalı; aynı adlı dizin yanlışlıkla kilit sayılmamalı."""
    repo = _make_repo(tmp_path / "repo")
    (repo / ".git" / "push-lock").mkdir()
    assert GitPushLock().check(repo).locked is False


def test_unreadable_lock_file_fails_closed(tmp_path):
    """Kilit dosyası okunamazsa yasak KALKMAZ (fail-closed)."""
    repo = _make_repo(tmp_path / "repo")
    (repo / ".git" / "push-lock").write_text("gizli", encoding="utf-8")

    with patch.object(Path, "read_text", side_effect=OSError("izin yok")):
        state = GitPushLock().check(repo)
    assert state.locked is True


# ══════════════════════════════════════════════════════════════════
# describe() — mesaj açıklayıcı olmak ZORUNDA
# ══════════════════════════════════════════════════════════════════

def test_describe_contains_reason_and_unlock_command(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    (repo / ".git" / "push-lock").write_text("repo public olduğu için", encoding="utf-8")

    text = GitPushLock.describe(GitPushLock().check(repo))
    assert "repo public olduğu için" in text          # NEDEN kilitli
    assert "git-push-lock.sh unlock" in text          # NASIL açılır
    assert "push-lock" in text                        # kilit dosyasının yeri


def test_describe_empty_when_unlocked():
    assert GitPushLock.describe(PushLockState(locked=False)) == ""


def test_get_push_lock_is_singleton():
    assert get_push_lock() is get_push_lock()


# ══════════════════════════════════════════════════════════════════
# GitOps.push() — kilitliyken git'e HİÇ gidilmez
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_gitops_push_blocked_and_never_runs_git(tmp_path):
    from backend.features.git_ops import PUSH_LOCKED_RC, GitOps

    repo = _make_repo(tmp_path / "repo")
    (repo / ".git" / "push-lock").write_text("kilitli — test", encoding="utf-8")

    ops = GitOps(repo)
    run_mock = AsyncMock()
    with patch.object(ops, "_run", run_mock):
        result = await ops.push()

    assert result.ok is False
    assert result.returncode == PUSH_LOCKED_RC
    assert "kilitli — test" in result.output
    assert "git-push-lock.sh unlock" in result.output
    run_mock.assert_not_called()   # tek bir git komutu bile çalışmadı


@pytest.mark.asyncio
async def test_gitops_push_proceeds_when_unlocked(tmp_path):
    """Kilit yokken push yolu değişmez — kilit mevcut davranışı bozmamalı."""
    from backend.features.git_ops import GitCmdResult, GitOps

    repo = _make_repo(tmp_path / "repo")
    ops = GitOps(repo)

    async def _fake_run(*args, **kwargs):
        return GitCmdResult(ok=True, output="Everything up-to-date", returncode=0)

    with patch.object(ops, "current_branch", AsyncMock(return_value="main")), \
         patch.object(ops, "_run", side_effect=_fake_run):
        result = await ops.push()

    assert result.ok is True


@pytest.mark.asyncio
async def test_gitops_accepts_injected_lock(tmp_path):
    """DIP: kilit politikası dışarıdan verilebilir."""
    from backend.features.git_ops import PUSH_LOCKED_RC, GitOps

    repo = _make_repo(tmp_path / "repo")
    fake_lock = MagicMock()
    fake_lock.check.return_value = PushLockState(locked=True, reason="enjekte")
    fake_lock.describe.return_value = "enjekte edilmiş kilit"

    result = await GitOps(repo, push_lock=fake_lock).push()
    assert result.returncode == PUSH_LOCKED_RC
    assert result.output == "enjekte edilmiş kilit"


# ══════════════════════════════════════════════════════════════════
# RCC git_push tool — push_locked hatası
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_rcc_git_push_raises_push_locked(tmp_path):
    """Uzak istemci `{"ok": false}` gövdesini gözden kaçırmasın diye HATA fırlatılır."""
    from backend.routers.remote_cc import _tools

    repo = _make_repo(tmp_path / "repo")
    (repo / ".git" / "push-lock").write_text("repo public — push kapalı", encoding="utf-8")

    fake_settings = SimpleNamespace(remote_cc_git_push_allowed_projects_set={"demo"})
    fake_project = {"id": "demo", "path": str(repo)}
    fake_ops_cls = MagicMock()
    fake_ops_cls.return_value.is_repo = AsyncMock(return_value=True)
    fake_ops_cls.return_value.push = AsyncMock()

    with patch("backend.config.settings", fake_settings), \
         patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=fake_project)), \
         patch("backend.features.git_ops.GitOps", fake_ops_cls), \
         patch.object(_tools, "_append_root_action_log", MagicMock()):
        with pytest.raises(_tools.RemoteCcToolError) as exc_info:
            await _tools.GitPushTool().execute(_tools.GitPushParams(project_id="demo"))

    assert exc_info.value.code == "push_locked"
    assert "repo public — push kapalı" in exc_info.value.message
    assert "git-push-lock.sh unlock" in exc_info.value.message
    fake_ops_cls.return_value.push.assert_not_called()


@pytest.mark.asyncio
async def test_rcc_git_push_denial_is_audited(tmp_path):
    """Reddedilen push da denetim izine yazılır — sessizce yutulmaz."""
    from backend.routers.remote_cc import _tools

    repo = _make_repo(tmp_path / "repo")
    (repo / ".git" / "push-lock").write_text("kilitli", encoding="utf-8")

    fake_settings = SimpleNamespace(remote_cc_git_push_allowed_projects_set={"demo"})
    fake_ops_cls = MagicMock()
    fake_ops_cls.return_value.is_repo = AsyncMock(return_value=True)
    log_mock = MagicMock()

    with patch("backend.config.settings", fake_settings), \
         patch("backend.store.repositories.project_repo.project_get",
               AsyncMock(return_value={"id": "demo", "path": str(repo)})), \
         patch("backend.features.git_ops.GitOps", fake_ops_cls), \
         patch.object(_tools, "_append_root_action_log", log_mock):
        with pytest.raises(_tools.RemoteCcToolError):
            await _tools.GitPushTool().execute(_tools.GitPushParams(project_id="demo"))

    log_mock.assert_called_once_with("remote_cc", "git_push_denied", "project=demo", "push_locked")


# ══════════════════════════════════════════════════════════════════
# 99-root'un kendisi — kilidin DAYANDIĞI varsayım hâlâ doğru mu?
# ══════════════════════════════════════════════════════════════════
#
def test_99root_origin_is_not_github():
    """Yapılandırılmış origin hedefini denetler."""
    remotes = subprocess.run(
        ["git", "remote"], cwd=_repo_root(), capture_output=True, text=True, check=True,
    ).stdout.split()
    if not remotes:
        # Uzak bağlantısız yerel bir kopyanın yayın hedefi yoktur.
        target = subprocess.run(
            ["git", "config", "--local", "--get", "remote.pushDefault"],
            cwd=_repo_root(), capture_output=True, text=True,
        )
        assert target.returncode == 1 and not target.stdout.strip()
        return
    url = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=_repo_root(), capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert "github.com" not in url.lower(), (
        "Yayın hedefi varsayılan seçilmiş — push kilidinin dayandığı "
        "varsayım artık geçersiz, kilit yeniden değerlendirilmeli."
    )


def test_99root_github_remote_not_default_push_target():
    """İsteğe bağlı yayın hedefi varsayılan olamaz."""
    remotes = subprocess.run(
        ["git", "remote"], cwd=_repo_root(), capture_output=True, text=True, check=True,
    ).stdout.split()
    if "github" not in remotes:
        pytest.skip("'github' remote'u tanımlı değil")

    branch = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=_repo_root(), capture_output=True, text=True, check=True,
    ).stdout.strip()
    tracked = subprocess.run(
        ["git", "config", "--get", f"branch.{branch}.remote"],
        cwd=_repo_root(), capture_output=True, text=True,
    ).stdout.strip()
    assert tracked != "github", (
        f"'{branch}' dalının varsayılan push hedefi 'github' — düz `git push` "
        "public repoya gidebilir."
    )


# ══════════════════════════════════════════════════════════════════
# scripts/git-push-lock.sh — mekanizmanın KENDİSİ hâlâ çalışıyor mu?
# ══════════════════════════════════════════════════════════════════
#
# GERÇEK 99-root deposuna dokunmadan (kilidi açıp kapatmak riskli olur):
# script + pre-push şablonu izole, tek kullanımlık bir depoya kopyalanıp
# orada lock/unlock döngüsü uçtan uca sınanır.

def _make_lock_script_repo(tmp_path: Path) -> Path:
    """`scripts/git-push-lock.sh` + `scripts/git-hooks/pre-push`i izole bir
    depoya kopyalar. Script kendi konumundan REPO_ROOT çıkardığı için
    (`dirname "${BASH_SOURCE[0]}"/..`), gerçek depoyu değil bu kopyayı
    yönetir — testin GERÇEK 99-root kilidine dokunmaması bu sayede garanti.
    """
    repo = tmp_path / "scratch_repo"
    (repo / "scripts" / "git-hooks").mkdir(parents=True)

    src_dir = _repo_root() / "scripts"
    script = repo / "scripts" / "git-push-lock.sh"
    script.write_text((src_dir / "git-push-lock.sh").read_text(encoding="utf-8"), encoding="utf-8")
    script.chmod(0o755)
    (repo / "scripts" / "git-hooks" / "pre-push").write_text(
        (src_dir / "git-hooks" / "pre-push").read_text(encoding="utf-8"), encoding="utf-8"
    )

    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://example.invalid/scratch.git"],
        cwd=repo, check=True,
    )
    return repo


def test_push_lock_script_lock_unlock_roundtrip(tmp_path):
    """`git-push-lock.sh lock`/`unlock` izole bir depoda hâlâ doğru çalışıyor.

    Bu, önceden yalnızca "elle" doğrulanan kabuk katmanını otomatik teste
    taşır — GERÇEK 99-root deposunun şu an kilitli/açık olmasından bağımsız.
    """
    repo = _make_lock_script_repo(tmp_path)
    script = repo / "scripts" / "git-push-lock.sh"
    lock_file = repo / ".git" / "push-lock"
    hook_file = repo / ".git" / "hooks" / "pre-push"

    assert not lock_file.exists()

    r = subprocess.run([str(script), "lock", "test kilidi"], cwd=repo, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr

    assert lock_file.is_file()
    assert lock_file.read_text(encoding="utf-8").strip() == "test kilidi"
    assert hook_file.is_file() and os.access(hook_file, os.X_OK)

    pushurl = subprocess.run(
        ["git", "remote", "get-url", "--push", "origin"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert "PUSH KILITLI" in pushurl

    r = subprocess.run([str(script), "unlock"], cwd=repo, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr

    assert not lock_file.exists()
    pushurl_after = subprocess.run(
        ["git", "remote", "get-url", "--push", "origin"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert pushurl_after == "https://example.invalid/scratch.git"
