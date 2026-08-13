"""Push kilidi — bir depoya push'u geçici olarak kapatan politika katmanı (PUSHLOCK-1).

SRP: Bu modül YALNIZCA "bu depoya push serbest mi?" sorusunu yanıtlar ve
yasağı açıklayan metni üretir. Git komutu ÇALIŞTIRMAZ (o `features/git_ops.py`),
mesaj göndermez (o komut/router katmanı), kilidi kendisi kurup kaldırmaz
(o `scripts/git-push-lock.sh`).

Tek doğruluk kaynağı — `<git-common-dir>/push-lock` dosyası:
  - Dosya VARSA push yasak; içeriği kullanıcıya gösterilen gerekçedir.
  - Dosya YOKSA push serbest — yani kilidi kaldırmak tek `rm` kadar basit.
  - `.git/` altında yaşadığı için repoya asla commit'lenmez, push'lanmaz,
    `git clean` ile kazara silinmez.

Aynı dosyayı üç bağımsız katman okur (biri bypass edilse diğerleri tutar):
  1. `.git/hooks/pre-push`            → elle `git push`
  2. `features/git_ops.py::GitOps.push()` → `/git_push` komutu + RCC `git_push` tool'u
  3. `routers/remote_cc/_tools.py::GitPushTool` → RCC API'ye net `push_locked` hatası

Kilidi açma (tek adım):
    scripts/git-push-lock.sh unlock
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# `<git-common-dir>/push-lock` — .git/hooks/pre-push ve scripts/git-push-lock.sh
# ile AYNI ad. Değiştirilirse üçü birden güncellenmeli.
LOCK_FILE_NAME = "push-lock"

# Kilit dosyası owner tarafından elle yazılır; mesajlaşma kanallarına gideceği
# için okunan gerekçeyi makul bir üst sınırda tut.
_MAX_REASON_CHARS = 2000

_GENERIC_REASON = "Gerekçe belirtilmemiş (kilit dosyası boş)."

_UNLOCK_HINT = "scripts/git-push-lock.sh unlock"


@dataclass(frozen=True)
class PushLockState:
    """Bir deponun push kilidi durumu."""

    locked: bool
    reason: str = ""
    lock_file: Path | None = None


class GitPushLock:
    """`<git-common-dir>/push-lock` dosyasının varlığını push yasağı olarak yorumlar.

    IO'su tek bir dosya okumasıdır (subprocess YOK) — push yolundaki her çağrıda
    çalışacağı için ucuz olmak zorunda.
    """

    def __init__(self, lock_file_name: str = LOCK_FILE_NAME) -> None:
        self._lock_file_name = lock_file_name

    # ── Git dizini çözümleme ─────────────────────────────────────────────

    @staticmethod
    def _git_common_dir(repo_path: Path) -> Path | None:
        """Deponun ORTAK git dizinini döndürür (worktree'ler dahil), yoksa None.

        `git rev-parse --git-common-dir`'in saf-Python karşılığı; subprocess
        maliyetinden kaçınmak için elle çözülür:
          - normal klon      → `<repo>/.git` (dizin)
          - linked worktree  → `.git` DOSYASI `gitdir: <main>/.git/worktrees/<ad>`
                               işaret eder; ortak dizin `worktrees/`ten öncesidir.
                               (Kilit ana depoda bir kez kurulur, tüm worktree'ler
                               aynı kilidi görür.)
          - submodule        → `.git` dosyası `<üst>/.git/modules/<ad>`a işaret
                               eder; orası zaten o modülün ortak dizinidir.
          - bare depo        → yolun kendisi.
        """
        dot_git = repo_path / ".git"

        if dot_git.is_dir():
            return dot_git

        if dot_git.is_file():
            try:
                content = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            except OSError as exc:
                logger.warning("git_push_lock: .git dosyası okunamadı (%s): %s", dot_git, exc)
                return None
            if not content.startswith("gitdir:"):
                return None
            target = content.split(":", 1)[1].strip()
            if not target:
                return None
            gitdir = Path(target)
            if not gitdir.is_absolute():
                gitdir = (repo_path / gitdir).resolve()
            # .../.git/worktrees/<ad> → .../.git
            if "worktrees" in gitdir.parts:
                idx = gitdir.parts.index("worktrees")
                return Path(*gitdir.parts[:idx])
            return gitdir

        # Bare depo: yolun kendisi git dizinidir.
        if (repo_path / "HEAD").is_file() and (repo_path / "refs").is_dir():
            return repo_path

        return None

    # ── Sorgu ────────────────────────────────────────────────────────────

    def check(self, repo_path: str | Path) -> PushLockState:
        """Depo push-kilitli mi? Kilit dosyası okunamazsa KİLİTLİ sayılır (fail-closed)."""
        common_dir = self._git_common_dir(Path(repo_path))
        if common_dir is None:
            # Git deposu değil — push zaten mümkün değil; kilit kararı bu modülün işi değil.
            return PushLockState(locked=False)

        lock_file = common_dir / self._lock_file_name
        if not lock_file.is_file():
            return PushLockState(locked=False)

        try:
            reason = lock_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError as exc:
            # Dosya VAR ama okunamıyor → yasağı kaldırmak yerine kilitli say.
            logger.warning("git_push_lock: kilit dosyası okunamadı (%s): %s", lock_file, exc)
            reason = _GENERIC_REASON

        return PushLockState(
            locked=True,
            reason=(reason[:_MAX_REASON_CHARS] or _GENERIC_REASON),
            lock_file=lock_file,
        )

    # ── Açıklama metni ───────────────────────────────────────────────────

    @staticmethod
    def describe(state: PushLockState) -> str:
        """Kullanıcıya gösterilecek NET açıklama — neden kilitli + nasıl açılır.

        Sessiz/anlaşılmaz hata bırakmamak bu kilidin açık gereksinimi; bu metin
        hem `/git_push` mesajında hem RCC API hatasında aynen kullanılır.
        """
        if not state.locked:
            return ""
        lines = [
            "🔒 PUSH KİLİTLİ — bu depoya push geçici olarak kapatıldı.",
            "",
            state.reason or _GENERIC_REASON,
            "",
        ]
        if state.lock_file is not None:
            lines.append(f"Kilit dosyası: {state.lock_file}")
        lines.append(f"Açmak için:    {_UNLOCK_HINT}")
        return "\n".join(lines)



_push_lock: GitPushLock | None = None


def get_push_lock() -> GitPushLock:
    """Paylaşılan `GitPushLock` örneği — durumsuz, güvenle yeniden kullanılır."""
    global _push_lock
    if _push_lock is None:
        _push_lock = GitPushLock()
    return _push_lock


__all__ = ["GitPushLock", "PushLockState", "get_push_lock", "LOCK_FILE_NAME"]
