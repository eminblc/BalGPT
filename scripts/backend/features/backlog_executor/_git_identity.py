"""EXEC-PREFLIGHT-GIT-IDENTITY-1 — ana klonda git commit kimliği yoksa koşu başlamaz.

Olay (2026-11-29): yeni kaydedilen bir projenin ana klonunda `user.name`/`user.email` yoktu (global de
boş). Maddeler birleşti ama `CheckoutCommitter`'ın kuyruk commit'leri "Author identity unknown" ile
düştü; otomatik devamın ikinci turu "ana checkout temiz değil" diye arızayla durdu. Kimlik eksikliği
koşunun ortasında değil başında, açık bir nedenle yakalanır.

`git var GIT_AUTHOR_IDENT` / `GIT_COMMITTER_IDENT`, `git commit`'in kullandığı çözümlemeyle (config,
ortam, `useConfigOnly`) aynı sonucu verir; ikisi de başarılıysa commit kimlik yüzünden düşmez.
Worktree'ler ana klonun config'ini paylaştığı için ana klon denetimi her iki kipi de kapsar.
"""
from __future__ import annotations

from pathlib import Path

from ._git import GitClient

# `git var` sorgu adları — commit'te kullanılan iki kimlik.
_IDENT_VARS = ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT")


def _last_line(text: str) -> str:
    """git'in çok satırlı açıklamasından asıl hata satırı (`fatal: …`) — bildirim tek satır kalsın."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


class GitIdentityMissingError(RuntimeError):
    """EXEC-PREFLIGHT-GIT-IDENTITY-1: ana klonda commit kimliği yok — koşu başlatılmadı."""


class GitIdentityGate:
    """Koşu başı ön denetimi: ana klon commit atabilecek bir kimliğe sahip mi?"""

    def __init__(self, git: GitClient) -> None:
        self._git = git

    async def refusal(self, project_root: str | Path) -> str:
        """Kimlik tamsa (ya da proje bir git deposu değilse) "", değilse ret nedeni."""
        if await self._git.toplevel(project_root) is None:
            return ""   # depo yok → executor commit atmaz, denetlenecek kimlik de yok
        missing: list[str] = []
        detail = ""
        for var in _IDENT_VARS:
            res = await self._git.run(project_root, "var", var)
            if not res.ok:
                missing.append(var)
                detail = detail or _last_line(res.tail(400))
        if not missing:
            return ""
        return (
            f"ana klonda git commit kimliği yok ({', '.join(missing)}): {project_root}"
            + (f" — git: {detail}" if detail else "")
            + ". `git -C <proje> config user.name \"…\"` ve `user.email \"…\"` ile tanımlayın"
        )
