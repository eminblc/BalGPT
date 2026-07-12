"""`/remote/api/projects` + `/remote/api/context` — proje REST API (RWEB-PROJ-1).

İnce REST katmanı; iş mantığı `features/projects.py` (project_crud.py +
project_service.py) üzerinden yeniden kullanılır — yeni SQL yok. Servis
başlat/durdur/yeniden başlat davranışı `menu_project.py`'deki
`project_start_*`/`project_stop_*`/`project_restart_*` buton handler'larıyla
simetriktir (restart = stop + 1sn bekleme + start). Detaylar plan §4.C
(`research/remote_web_app_plani_2026-07-12.md`).

`sender = settings.owner_id`: `start_project_services`/`stop_project_services`
kullanıcıya WhatsApp/Telegram üzerinden bilgi mesajı gönderir (yan etki) —
`_chat.py::_process_remote_message` ile aynı gerekçeyle owner kimliği kullanılır
(remote istemci zaten `RemoteAuthGuard` ile doğrulanmış tek owner'ı temsil eder).
"""
from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from ...app_types import PROJECT_STATUS_EMOJI as _STATUS_EMOJI
from ...config import settings
from ...guards import get_session_mgr
from ...guards.commands._root_project_helpers import get_active_root_project
from ._shared import _API_GUARDS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/remote")

_ALLOWED_SERVICE_ACTIONS = {"start", "stop", "restart"}


def _services_from_metadata(metadata: str | None) -> list[dict]:
    """`projects.metadata` JSON'undaki `services` listesini güvenli şekilde ayrıştır."""
    try:
        meta = json.loads(metadata or "{}")
    except (ValueError, TypeError):
        return []
    services = meta.get("services", [])
    return [s for s in services if isinstance(s, dict)] if isinstance(services, list) else []


def _project_summary(project: dict) -> dict:
    services = _services_from_metadata(project.get("metadata"))
    first_port = next((s.get("port") for s in services if s.get("port")), None)
    status = project.get("status", "idle")
    return {
        "id": project["id"],
        "name": project["name"],
        "emoji": _STATUS_EMOJI.get(status, "⚪"),
        "status": status,
        "port": first_port,
    }


@router.get("/api/projects", dependencies=_API_GUARDS)
async def list_projects() -> JSONResponse:
    """Proje listesi — kart görünümü için (id, ad, emoji, durum, port)."""
    from ...features.projects import list_projects as _list_projects
    projects = await _list_projects()
    return JSONResponse({"projects": [_project_summary(p) for p in projects]})


@router.get("/api/projects/{project_id}", dependencies=_API_GUARDS)
async def get_project_detail(project_id: str) -> JSONResponse:
    """Proje detayı: meta, path, servis listesi, aktif bağlam bilgisi (root/beta/focus)."""
    from ...features.projects import get_project
    project = await get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    active_root = get_active_root_project()
    session = get_session_mgr().get(settings.owner_id)
    status = project.get("status", "idle")

    return JSONResponse({
        "id": project["id"],
        "name": project["name"],
        "description": project.get("description", ""),
        "path": project.get("path", ""),
        "status": status,
        "emoji": _STATUS_EMOJI.get(status, "⚪"),
        "created_at": project.get("created_at"),
        "updated_at": project.get("updated_at"),
        "source_pdf": project.get("source_pdf"),
        "services": _services_from_metadata(project.get("metadata")),
        "context": {
            "is_root_active": bool(active_root and active_root.get("id") == project_id),
            "is_beta": session.get("beta_project_id") == project_id,
            "is_focus": session.get("active_project_id") == project_id,
        },
    })


@router.post("/api/projects/{project_id}/services/{action}", dependencies=_API_GUARDS)
async def project_service_action(project_id: str, action: str) -> JSONResponse:
    """Proje servislerini başlat/durdur/yeniden başlat (`project_service.py` reuse).

    `menu_project.py::_hp_project_restart` ile simetrik: restart = stop + 1sn + start.
    """
    if action not in _ALLOWED_SERVICE_ACTIONS:
        raise HTTPException(status_code=400, detail="Invalid action")

    from ...features.projects import get_project, start_project_services, stop_project_services
    project = await get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    sender = settings.owner_id
    lang = get_session_mgr().get(sender).get("lang", "tr")

    if action == "start":
        await start_project_services(project_id, sender, lang=lang)
    elif action == "stop":
        await stop_project_services(project_id, sender, lang=lang)
    else:
        await stop_project_services(project_id, sender, lang=lang)
        await asyncio.sleep(1)
        await start_project_services(project_id, sender, lang=lang)

    status_label = "stopped" if action == "stop" else f"{action}ed"
    return JSONResponse({"status": status_label, "project_id": project_id})


@router.get("/api/context", dependencies=_API_GUARDS)
async def get_active_context() -> JSONResponse:
    """Aktif root-project + beta durumu — app header rozeti için."""
    active_root = get_active_root_project()
    beta_project_id = get_session_mgr().get(settings.owner_id).get("beta_project_id")

    return JSONResponse({
        "active_project": active_root,
        "is_beta": bool(beta_project_id),
        "beta_project_id": beta_project_id,
    })
