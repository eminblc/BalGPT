"""/worktree ve /git_push için paylaşılan depo çözümleme yardımcıları (SRP).

Depo seçim önceliği:
  1. Komut argümanı (proje ID — DB'den path)
  2. Aktif proje (active_context.json)
  3. 99-root proje kökü (fallback)
"""
from __future__ import annotations

from pathlib import Path

from ._root_project_helpers import _ROOT_DIR, get_active_root_project

# Session key — /worktree butonlarının işlem yapacağı depo bağlamı
SESSION_REPO_KEY = "_gitops_repo"


async def resolve_repo(arg: str) -> tuple[str, Path] | None:
    """(proje_adı, depo_yolu) döndür; argüman verilmiş ama proje bulunamadıysa None."""
    project_id = arg.strip().split()[0] if arg.strip() else ""

    if project_id:
        from ...store import sqlite_store as db
        project = await db.project_get(project_id)
        if not project or not project.get("path"):
            return None
        return project.get("name") or project_id, Path(project["path"])

    active = get_active_root_project()
    if active and active.get("path"):
        return active.get("name") or active["id"], Path(active["path"])

    return "99-root", _ROOT_DIR
