"""99-root projesi için paylaşılan yardımcı fonksiyonlar (SRP).

scan_cmd ve backlog_cmd tarafından kullanılır; başka hiçbir modüle bağımlılık yoktur.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from ...app_types import ACTIVE_CONTEXT_PATH as _ACTIVE_CONTEXT_PATH

_logger = logging.getLogger(__name__)

# 99-root proje kök dizini — bu dosyanın konumundan türetilir
_ROOT_DIR = Path(__file__).parent.parent.parent.parent.parent.resolve()
_ROOT_PROJECT_ID = "99-root"
_ROOT_PROJECT_NAME = "99-root"


def get_active_root_project() -> dict | None:
    """active_context.json'dan aktif proje bilgisini döndür.

    Tek doğruluk kaynağı (single source of truth): /backlog, /scan, /dashboard,
    bridge ve /project komutu tarafından kullanılır.

    CMD-PROJ-MERGE-1: Tek state alanı `active_project` — /project <id> ile
    ayarlanır. `active_root_project` yalnızca migration fallback'idir: eski
    /root-project ile yazılmış, henüz `update_active_context_project()`
    tarafından dokunulmamış (dolayısıyla migrate olmamış) active_context.json
    dosyaları için geriye dönük uyumluluk sağlar.
    """
    try:
        if not _ACTIVE_CONTEXT_PATH.exists():
            return None
        ctx = json.loads(_ACTIVE_CONTEXT_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        _logger.warning("active_context.json okunamadı: %s", exc)
        return None

    ap = ctx.get("active_project")
    if ap and ap.get("id"):
        return ap

    rp = ctx.get("active_root_project")
    if rp and rp.get("id"):
        return rp

    return None


async def ensure_99root_in_db() -> dict:
    """99-root projesini DB'de bulur; yoksa oluşturur. Proje dict'ini döndürür.

    Önce ID ile, sonra path ile arar. İkisi de yoksa yeni kayıt açar.
    """
    from ...store.repositories.project_repo import (
        project_get,
        project_list,
        project_create,
    )

    # 1. ID ile ara
    project = await project_get(_ROOT_PROJECT_ID)
    if project:
        return project

    # 2. Path ile ara (başka bir ID altında kayıtlı olabilir)
    projects = await project_list()
    for p in projects:
        try:
            if Path(p.get("path", "")).resolve() == _ROOT_DIR:
                return p
        except Exception:  # noqa: BLE001
            pass

    # 3. Bulunamadı — oluştur
    return await project_create(
        name=_ROOT_PROJECT_NAME,
        description="99-root ana ajan projesi",
        path=str(_ROOT_DIR),
    )
