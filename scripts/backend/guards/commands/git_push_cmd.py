"""/git_push komutu — aktif projeyi tek adımda push et (GITOPS-1).

Bridge'e (Claude'a) gitmeden, token harcamadan doğrudan push. Mevcut branch
upstream'e gönderilir; upstream yoksa origin'e -u ile kurulur. Force push yok.

Kullanım:
  /git_push             → aktif projenin mevcut branch'ini push'lar
  /git_push <proje-id>  → belirtilen projeyi push'lar
"""
from __future__ import annotations

import logging

from .registry import registry
from ..permission import Perm
from ._gitops_helpers import resolve_repo

logger = logging.getLogger(__name__)


class GitPushCommand:
    cmd_id      = "/git_push"
    perm        = Perm.OWNER
    label       = "Git Push"
    description = "Aktif projenin mevcut branch'ini remote'a push'lar (force yok). Durum + pull/branch için /worktree."
    usage       = "/git_push [proje-id]"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...features.git_ops import GitOps
        from ...i18n import t

        messenger = get_messenger()
        lang = session.get("lang", "tr")

        resolved = await resolve_repo(arg)
        if resolved is None:
            await messenger.send_text(sender, t("project.not_found", lang, id=arg.strip()))
            return
        name, repo_path = resolved

        ops = GitOps(repo_path)
        if not await ops.is_repo():
            await messenger.send_text(sender, t("worktree.not_repo", lang, path=str(repo_path)))
            return

        branch = await ops.current_branch()
        logger.info("/git_push: %s (%s) branch=%s", name, repo_path, branch)
        res = await ops.push()
        key = "worktree.push_ok" if res.ok else "worktree.push_fail"
        await messenger.send_text(sender, t(key, lang, name=name, branch=branch or "?", output=res.output))


registry.register(GitPushCommand())
