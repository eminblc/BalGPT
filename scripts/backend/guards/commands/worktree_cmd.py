"""/worktree komutu — aktif projenin git durum özeti + pull/push/branch butonları (GITOPS-1).

Amaç: git push/pull gibi rutin işlemler için Bridge'e (Claude'a) gitmeden,
token harcamadan doğrudan buton/komutla işlem yapmak.

Akış:
  /worktree [proje-id]  → fetch + durum özeti + [Pull] [Push] [Branch] butonları
  gitops_pull / gitops_push / gitops_branch / gitops_sw_<branch> butonları
  handle_gitops_button() üzerinden işlenir (menu.py'de ince delegasyon).

Depo bağlamı session[_gitops_repo] içinde tutulur; butonlar bu bağlam üzerinde çalışır.
Varsayılan çalışma branch'i: develop (git_ops.DEFAULT_BRANCH).
"""
from __future__ import annotations

import logging

from .registry import registry
from ..permission import Perm
from ._gitops_helpers import SESSION_REPO_KEY, resolve_repo

logger = logging.getLogger(__name__)


def _status_text(name: str, st, lang: str) -> str:
    """GitStatus → kullanıcı mesajı satırları."""
    from ...i18n import t

    lines = [t("worktree.header", lang, name=name, branch=st.branch or "?")]

    if not st.has_remote:
        lines.append(t("worktree.no_remote", lang))
    elif not st.fetch_ok:
        lines.append(t("worktree.fetch_failed", lang))

    if st.synced:
        lines.append(t("worktree.synced", lang))
    else:
        if st.ahead:
            lines.append(t("worktree.ahead", lang, n=st.ahead))
        if st.behind:
            lines.append(t("worktree.behind", lang, n=st.behind))
        if st.has_remote and st.has_upstream and not st.ahead and not st.behind:
            lines.append(t("worktree.remote_synced", lang))
        elif st.has_remote and not st.has_upstream:
            lines.append(t("worktree.no_upstream", lang))

    if st.clean:
        lines.append(t("worktree.clean", lang))
    else:
        if st.staged:
            lines.append(t("worktree.staged", lang, n=st.staged))
        if st.unstaged:
            lines.append(t("worktree.unstaged", lang, n=st.unstaged))
        if st.untracked:
            lines.append(t("worktree.untracked", lang, n=st.untracked))
        if st.conflicted:
            lines.append(t("worktree.conflicted", lang, n=st.conflicted))

    return "\n".join(lines)


async def send_worktree_status(sender: str, name: str, repo_path, session: dict) -> None:
    """Durumu hesapla, mesaj + işlem butonlarını gönder.

    /worktree dışında /project seçiminden de çağrılır (GITOPS-2) — proje
    seçilince git durumu + pull/push/branch butonları otomatik gösterilir.
    """
    from ...adapters.messenger import get_messenger
    from ...features.git_ops import GitOps
    from ...i18n import t

    messenger = get_messenger()
    lang = session.get("lang", "tr")
    ops = GitOps(repo_path)

    if not await ops.is_repo():
        await messenger.send_text(sender, t("worktree.not_repo", lang, path=str(repo_path)))
        return

    st = await ops.status(fetch=True)
    session[SESSION_REPO_KEY] = {"name": name, "path": str(repo_path)}

    await messenger.send_buttons(
        sender,
        _status_text(name, st, lang),
        [
            {"id": "gitops_pull",   "title": t("worktree.btn_pull", lang)},
            {"id": "gitops_push",   "title": t("worktree.btn_push", lang)},
            {"id": "gitops_branch", "title": t("worktree.btn_branch", lang)},
        ],
    )


class WorktreeCommand:
    cmd_id      = "/worktree"
    perm        = Perm.OWNER
    label       = "Git Çalışma Ağacı"
    description = "Aktif projenin git durumunu gösterir (senkron/staged/unstaged/ahead-behind) ve pull/push/branch butonları sunar."
    usage       = "/worktree [proje-id]"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...i18n import t

        lang = session.get("lang", "tr")
        resolved = await resolve_repo(arg)
        if resolved is None:
            await get_messenger().send_text(sender, t("project.not_found", lang, id=arg.strip()))
            return
        name, repo_path = resolved
        await send_worktree_status(sender, name, repo_path, session)


# ── Buton handler'ları (menu.py'den ince delegasyonla çağrılır) ──────────

async def handle_gitops_button(sender: str, suffix: str, session: dict) -> None:
    """gitops_* butonlarını işler: pull | push | branch | sw_<branch>."""
    from ...adapters.messenger import get_messenger
    from ...features.git_ops import DEFAULT_BRANCH, GitOps
    from ...i18n import t

    messenger = get_messenger()
    lang = session.get("lang", "tr")

    repo_ctx = session.get(SESSION_REPO_KEY)
    if not repo_ctx or not repo_ctx.get("path"):
        await messenger.send_text(sender, t("worktree.no_repo_ctx", lang))
        return

    name = repo_ctx.get("name", "?")
    ops = GitOps(repo_ctx["path"])

    if suffix == "pull":
        res = await ops.pull()
        key = "worktree.pull_ok" if res.ok else "worktree.pull_fail"
        await messenger.send_text(sender, t(key, lang, name=name, output=res.output))
        if res.ok:
            await send_worktree_status(sender, name, repo_ctx["path"], session)
        return

    if suffix == "push":
        branch = await ops.current_branch()
        res = await ops.push()
        key = "worktree.push_ok" if res.ok else "worktree.push_fail"
        await messenger.send_text(sender, t(key, lang, name=name, branch=branch or "?", output=res.output))
        return

    if suffix == "branch":
        branches = await ops.local_branches()
        current = await ops.current_branch()
        # develop varsayılan — listenin başına al; yoksa da seçenek olarak sun (remote'tan DWIM checkout)
        ordered = sorted(branches, key=lambda b: (b != DEFAULT_BRANCH, b))
        if DEFAULT_BRANCH not in ordered:
            ordered.insert(0, DEFAULT_BRANCH)
        rows = [
            {
                "id": f"gitops_sw_{b}",
                "title": (("✅ " if b == current else "") + b)[:24],
                "description": t("worktree.branch_current", lang) if b == current else "",
            }
            for b in ordered[:10]
        ]
        await messenger.send_list(
            sender,
            t("worktree.branch_pick", lang, default=DEFAULT_BRANCH),
            [{"title": t("worktree.branch_section", lang), "rows": rows}],
        )
        return

    if suffix.startswith("sw_"):
        branch = suffix[len("sw_"):]
        res = await ops.switch(branch)
        if res.ok:
            await messenger.send_text(sender, t("worktree.switched", lang, branch=branch))
            await send_worktree_status(sender, name, repo_ctx["path"], session)
        else:
            await messenger.send_text(sender, t("worktree.switch_fail", lang, branch=branch, output=res.output))
        return

    await messenger.send_text(sender, t("menu.unknown_reply", lang, id=f"gitops_{suffix}"))


registry.register(WorktreeCommand())
