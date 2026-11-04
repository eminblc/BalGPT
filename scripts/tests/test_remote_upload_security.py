"""`POST /remote/api/upload` + `features/file_upload.py` güvenlik testleri — RWEB-SEC-1.

Kapsam: dosya boyutu limiti (`remote_upload_max_mb`), path-traversal'a karşı
dosya adı temizliği (`save_uploaded_file`/router filename sanitizasyonu) ve
`session_id` format doğrulaması (`_WEB_SESSION_ID_RE`).
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

_VALID_SESSION_ID = "web_" + "a" * 32


class _FakeUploadFile:
    def __init__(self, content: bytes, filename: str, content_type: str | None = None):
        self._content = content
        self.filename = filename
        self.content_type = content_type

    async def read(self) -> bytes:
        return self._content


# ── features/file_upload.py::save_uploaded_file — path traversal ────────────

def test_save_uploaded_file_strips_directory_traversal(tmp_path):
    from backend.features.file_upload import save_uploaded_file

    dest = save_uploaded_file(str(tmp_path), "../../etc/passwd", b"pwned")

    assert dest.parent == tmp_path
    assert dest.name == "passwd"
    assert dest.read_bytes() == b"pwned"
    # Hedef dizin dışına hiçbir dosya yazılmamalı
    assert not (tmp_path.parent / "etc").exists()


def test_save_uploaded_file_strips_absolute_path_in_filename(tmp_path):
    from backend.features.file_upload import save_uploaded_file

    dest = save_uploaded_file(str(tmp_path), "/etc/shadow", b"x")

    assert dest.parent == tmp_path
    assert dest.name == "shadow"


def test_save_uploaded_file_empty_filename_generates_name(tmp_path):
    from backend.features.file_upload import save_uploaded_file

    dest = save_uploaded_file(str(tmp_path), "", b"data")
    assert dest.parent == tmp_path
    assert dest.name  # boş olmayan üretilmiş bir ad olmalı


# ── features/file_upload.py::validate_custom_path — denylist ────────────────

def test_validate_custom_path_rejects_denylisted_system_dir():
    from backend.features.file_upload import InvalidUploadPathError, validate_custom_path

    with pytest.raises(InvalidUploadPathError):
        validate_custom_path("/etc/cron.d")


def test_system_critical_rule_survives_a_symlinked_system_dir(tmp_path):
    """macOS'ta `/etc` → `/private/etc`: çözülmüş yol, listedeki yazılı hâlle eşleşmez."""
    from backend.security.system_paths import expand_with_resolved, is_system_critical

    real = tmp_path / "private" / "etc"
    real.mkdir(parents=True)
    link = tmp_path / "etc"
    link.symlink_to(real)
    roots = expand_with_resolved([str(link)])

    assert is_system_critical((link / "ssl").resolve(), roots)
    assert is_system_critical(real, roots)
    assert not is_system_critical(tmp_path / "private" / "other", roots)


def test_validate_custom_path_rejects_filesystem_root():
    from backend.features.file_upload import InvalidUploadPathError, validate_custom_path

    with pytest.raises(InvalidUploadPathError):
        validate_custom_path("/")


def test_validate_custom_path_rejects_relative_path():
    from backend.features.file_upload import InvalidUploadPathError, validate_custom_path

    with pytest.raises(InvalidUploadPathError):
        validate_custom_path("relative/path")


# ── features/file_upload.py::resolve_project_subpath — proje dışına çıkış ───

def test_resolve_project_subpath_rejects_escape(tmp_path):
    from backend.features.file_upload import InvalidUploadPathError, resolve_project_subpath

    project_dir = tmp_path / "proj"
    project_dir.mkdir()

    with pytest.raises(InvalidUploadPathError):
        resolve_project_subpath(str(project_dir), "../../outside")


def test_resolve_project_subpath_allows_nested_subdir(tmp_path):
    from backend.features.file_upload import resolve_project_subpath

    project_dir = tmp_path / "proj"
    project_dir.mkdir()

    target = resolve_project_subpath(str(project_dir), "reports/2026")
    assert target == (project_dir / ".uploads" / "reports" / "2026").resolve()
    assert target.is_dir()
    assert not (project_dir / "reports").exists()  # proje ağacında izlenen dizin yaratılmaz


# ── UPLOAD-GITIGNORE-001: yüklemeler tek, git'in yok saydığı `.uploads/` alanına ─

def test_resolve_quick_dir_writes_under_ignored_upload_area(tmp_path):
    from backend.features.file_upload import resolve_quick_dir

    project_dir = tmp_path / "proj"
    (project_dir / ".git" / "info").mkdir(parents=True)

    reports = resolve_quick_dir(str(project_dir), "reports")
    root = resolve_quick_dir(str(project_dir), "root")
    resolve_quick_dir(str(project_dir), "research")

    assert reports == (project_dir / ".uploads" / "reports").resolve()
    assert root == (project_dir / ".uploads").resolve()
    assert sorted(p.name for p in project_dir.iterdir()) == [".git", ".uploads"]
    exclude = (project_dir / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert exclude.splitlines().count("/.uploads/") == 1


def test_upload_area_without_git_repo_still_works(tmp_path):
    from backend.features.file_upload import resolve_quick_dir

    project_dir = tmp_path / "plain"
    project_dir.mkdir()
    assert resolve_quick_dir(str(project_dir), "gemini") == (project_dir / ".uploads" / "gemini").resolve()
    assert not (project_dir / ".git").exists()


def test_resolve_project_subpath_rejects_escape_from_upload_area(tmp_path):
    from backend.features.file_upload import InvalidUploadPathError, resolve_project_subpath

    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    with pytest.raises(InvalidUploadPathError):
        resolve_project_subpath(str(project_dir), "../docs")  # proje içinde ama alanın dışında


# ── routers/remote/_media.py::upload_media — HTTP sözleşmesi ────────────────

@pytest.mark.asyncio
async def test_upload_media_rejects_invalid_session_id():
    from backend.routers.remote._media import upload_media

    with pytest.raises(HTTPException) as exc_info:
        await upload_media(
            file=_FakeUploadFile(b"data", "file.txt"),
            session_id="not-a-valid-session-id",
            caption="",
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_upload_media_rejects_empty_file():
    from backend.routers.remote._media import upload_media

    with pytest.raises(HTTPException) as exc_info:
        await upload_media(
            file=_FakeUploadFile(b"", "file.txt"),
            session_id=_VALID_SESSION_ID,
            caption="",
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_upload_media_rejects_oversized_file():
    from backend.routers.remote._media import upload_media

    mock_settings = MagicMock()
    mock_settings.remote_upload_max_mb = 0  # herhangi bir içerik limiti aşar

    with patch("backend.routers.remote._media.settings", mock_settings):
        with pytest.raises(HTTPException) as exc_info:
            await upload_media(
                file=_FakeUploadFile(b"x", "file.txt"),
                session_id=_VALID_SESSION_ID,
                caption="",
            )
    assert exc_info.value.status_code == 413


@pytest.mark.asyncio
async def test_upload_media_sanitizes_traversal_filename_and_saves_under_upload_dir(tmp_path):
    from backend.routers.remote import _media

    mock_settings = MagicMock()
    mock_settings.remote_upload_max_mb = 25

    with patch.object(_media, "_WEB_UPLOAD_DIR", tmp_path), \
         patch.object(_media, "settings", mock_settings), \
         patch.object(_media, "_dispatch_web_media", new=AsyncMock()) as dispatch_mock:
        resp = await _media.upload_media(
            file=_FakeUploadFile(b"malicious", "../../../etc/passwd", "text/plain"),
            session_id=_VALID_SESSION_ID,
            caption="",
        )

    assert resp.status_code == 200
    # Kaydedilen dosya yalnızca tmp_path altında olmalı, dışına çıkmamalı.
    saved_files = list(tmp_path.iterdir())
    assert len(saved_files) == 1
    assert saved_files[0].name.endswith("_passwd")
    assert saved_files[0].parent == tmp_path

    dispatch_mock.assert_awaited_once()
    call_kwargs = dispatch_mock.await_args.kwargs
    assert call_kwargs["filename"] == "passwd"
    assert Path(call_kwargs["local_path"]).parent == tmp_path
