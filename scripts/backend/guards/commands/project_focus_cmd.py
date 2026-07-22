"""/project komutu — aktif projeyi seç / göster / temizle.

CMD-PROJ-MERGE-1: Eskiden /project (yalnızca context, bridge cwd değişmezdi) ve
/root-project (context + bridge cwd) iki paralel state ile çalışıyordu. Artık tek
komut, tek state alanı (active_context.json.active_project):
  /project <id>        → hem context'i hem bridge cwd'yi ayarlar, bridge session sıfırlanır
  /project none|exit   → context'i temizler, 99-root'a döner (eski /root-exit)
  /project             → mevcut aktif projeyi ve seçenekleri gösterir (eski /root-project durumu)
/root-project ve /root-exit, geçiş süresince deprecated alias olarak bu komuta delege eder.
"""
from .registry import registry
from ..permission import Perm


class ProjectFocusCommand:
    cmd_id      = "/project"
    perm        = Perm.OWNER
    label       = "Proje Odağı"
    description = "Aktif projeyi değiştirir (context + bridge cwd). ID vermezsen mevcut projeyi ve seçenekleri gösterir. 'none'/'exit' aktif projeyi temizler."
    usage       = "/project [id|none]"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...store import sqlite_store as db
        from ...adapters.messenger import get_messenger
        from ...features.project_crud import activate_project, clear_active_project
        from ...guards import get_session_mgr
        from ._root_project_helpers import get_active_root_project

        from ...i18n import t
        lang       = session.get("lang", "tr")
        project_id = arg.strip()

        if project_id.lower() in ("none", "exit"):
            get_session_mgr().set_active_project(sender, None)
            await clear_active_project()
            await get_messenger().send_text(sender, t("project.cleared", lang))
            return

        if not project_id:
            # Mevcut aktif projeyi göster — active_context.json tek doğruluk kaynağı
            current = get_active_root_project()
            if current:
                name = current.get("name") or current.get("id")
                await get_messenger().send_text(sender, t("project.active", lang, name=name))
            else:
                projects = await db.project_list()
                lines = [t("project.none_active", lang)]
                for p in projects[:8]:
                    lines.append(f"  /project {p['id']}  → {p['name']}")
                await get_messenger().send_text(sender, "\n".join(lines))
            return

        project = await db.project_get(project_id)
        if not project:
            await get_messenger().send_text(sender, t("project.not_found", lang, id=project_id))
            return

        get_session_mgr().set_active_project(sender, project_id)
        await activate_project(project)
        await get_messenger().send_text(sender, t("project.set_ok", lang, name=project["name"]))

        # GITOPS-2: proje git deposuysa durumu + pull/push/branch butonlarını
        # otomatik göster — ayrıca /worktree yazmaya gerek kalmasın.
        path = project.get("path")
        if path:
            from pathlib import Path
            from ...features.git_ops import GitOps
            from .worktree_cmd import send_worktree_status

            if await GitOps(path).is_repo():
                await send_worktree_status(sender, project["name"], Path(path), session)


registry.register(ProjectFocusCommand())
