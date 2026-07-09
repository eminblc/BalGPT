"""Telegram dosya yükleme akışı — iş mantığı (UPLOAD-1, SRP).

Sorumluluk: yükleme hedeflerini listelemek, hedef dizin yollarını çözümlemek/
doğrulamak ve gelen dosya baytlarını diske yazmak. Pending-state kontrolü ve
mesajlaşma routers/_file_upload_handler.py içindedir; buton/komut UI'ı
guards/commands/upload_file_cmd.py ve features/menu.py içindedir.

Güvenlik notu: Bu özellik yalnızca Perm.OWNER + Telegram owner allowlist
guard zincirinin arkasındadır (tek kullanıcı). Bu yüzden dosya uzantısı
kısıtlaması uygulanmaz; yalnızca (a) dosya adı path-traversal temizliği ve
(b) sistem-kritik dizinlere yazımı engelleyen bir denylist bulunur.
"""
from __future__ import annotations

import logging
import mimetypes
import uuid
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)


class InvalidUploadPathError(Exception):
    """Kullanıcının girdiği hedef dizin geçersiz veya izin verilmeyen bir konumda."""


# Sistem-kritik dizinler — yanlışlıkla üzerine yazımı önlemek için (soft guardrail
# felsefesiyle uyumlu, bkz. CLAUDE.md "Proje root yapısı değişikliği").
_DENYLIST: tuple[Path, ...] = tuple(
    Path(p) for p in (
        "/etc", "/usr", "/bin", "/sbin", "/boot", "/sys", "/proc",
        "/dev", "/lib", "/lib64", "/var/lib", "/root",
    )
)

# Hızlı seçim dizinleri — proje kökünden göreli alt yol. "root" → proje kökü.
QUICK_DIRS: dict[str, str] = {
    "reports":  "reports",
    "research": "research",
    "gemini":   "gemini",
    "root":     "",
}


async def list_upload_targets() -> list[dict]:
    """Yükleme hedefi olarak seçilebilecek projeleri döndürür (99-root dahil).

    99-root DB'de kayıtlı değilse ensure_99root_in_db() ile otomatik oluşturulur
    ve listenin başına eklenir — /scan ve /backlog komutlarıyla aynı mekanizma.
    """
    from .projects import list_projects
    from ..guards.commands._root_project_helpers import ensure_99root_in_db

    projects = await list_projects()
    root_project = await ensure_99root_in_db()
    if not any(p["id"] == root_project["id"] for p in projects):
        projects = [root_project, *projects]
    return projects


def resolve_quick_dir(project_path: str, kind: str) -> Path:
    """Hızlı seçim (reports/research/gemini/root) dizinini çözümler; yoksa oluşturur."""
    if kind not in QUICK_DIRS:
        raise InvalidUploadPathError(f"unknown quick dir kind: {kind}")
    sub = QUICK_DIRS[kind]
    target = (Path(project_path) / sub) if sub else Path(project_path)
    target.mkdir(parents=True, exist_ok=True)
    return target


def resolve_project_subpath(project_path: str, sub_path: str) -> Path:
    """Proje köküne göre özel bir alt yol çözümler; proje dışına çıkışı engeller."""
    sub_path = (sub_path or "").strip()
    project_root = Path(project_path).resolve()
    if not sub_path or sub_path in (".", "./"):
        target = project_root
    else:
        target = (project_root / sub_path).resolve()
        if target != project_root and project_root not in target.parents:
            raise InvalidUploadPathError("path escapes project root")
    target.mkdir(parents=True, exist_ok=True)
    return target


def validate_custom_path(raw_path: str) -> Path:
    """Kullanıcının girdiği mutlak (veya ~ ile başlayan) özel yolu doğrular."""
    raw_path = (raw_path or "").strip()
    if not raw_path:
        raise InvalidUploadPathError("empty path")

    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        raise InvalidUploadPathError("path must be absolute")

    resolved = candidate.resolve()
    if resolved == Path(resolved.anchor):
        raise InvalidUploadPathError("filesystem root not allowed")

    for denied in _DENYLIST:
        if resolved == denied or denied in resolved.parents:
            raise InvalidUploadPathError(f"denied path: {resolved}")

    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def generate_upload_filename(msg_type: str, mime: str = "") -> str:
    """Telegram fotoğraf/ses/video gibi orijinal dosya adı taşımayan medyalar için isim üretir."""
    ext = mimetypes.guess_extension(mime) if mime else None
    if not ext:
        ext = {"image": ".jpg", "audio": ".ogg", "video": ".mp4"}.get(msg_type, ".bin")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{msg_type}_{stamp}_{uuid.uuid4().hex[:6]}{ext}"


def save_uploaded_file(target_dir: str, filename: str, raw_bytes: bytes) -> Path:
    """Dosya baytlarını hedef dizine kaydeder; dosya adını path-traversal'a karşı temizler."""
    safe_name = Path(filename).name or generate_upload_filename("document")
    dest_dir = Path(target_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / safe_name
    dest.write_bytes(raw_bytes)
    logger.info("Dosya yüklendi: %s (%d bytes)", dest, len(raw_bytes))
    return dest
