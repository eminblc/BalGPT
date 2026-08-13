"""PUSHLOCK-1 — push kilidi testleri.

Kapsam: `GitPushLock` yol çözümleme (normal klon / worktree / submodule / bare /
depo-değil), kilit okuma ve fail-closed davranışı, `describe()` metninin
açıklayıcılığı, `GitOps.push()`'un kilitliyken git'e HİÇ gitmemesi ve RCC
`git_push` tool'unun `push_locked` hatası.

Kabuk tarafı (pre-push hook + scripts/git-push-lock.sh) burada test EDİLMEZ —
o katman gerçek bir `git push` denemesiyle elle doğrulandı; buradaki testler
üç katmanın ortak doğruluk kaynağı olan kilit dosyası mantığını korur.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.git_push_lock import GitPushLock, PushLockState, get_push_lock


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
# 99-root'un kendisi — kilit gerçekten kurulu mu?
# ══════════════════════════════════════════════════════════════════

def test_99root_repo_is_currently_locked():
    """Bu depo private repo bağlanana kadar kilitli KALMALI.

    Kilidi bilerek kaldıran (owner) bu testi de birlikte kaldırır/günceller —
    kasıt olmadan kilidin düşmesi burada yakalanır.
    """
    repo_root = Path(__file__).resolve().parents[2]
    state = get_push_lock().check(repo_root)
    assert state.locked is True, (
        "99-root push kilidi kalkmış görünüyor. Bilerek yapıldıysa "
        "GUARDRAILS.md KATEGORİ 8b ile birlikte bu testi de güncelle."
    )
