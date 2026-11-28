"""LocalFileImporter unit testleri — tmp_path tabanlı gerçek dosya sistemi.

Test kategorileri:
  - Temel dosya yazma
  - Dizin otomatik oluşturma
  - Mevcut dosyaları .bak ile yedekleme
  - Path traversal koruması
  - Sembolik link koruması
  - Boş dict davranışı
  - Durum dict içeriği ("ok" / "error:")
"""
from __future__ import annotations

from pathlib import Path

import pytest

from backend.features.backup._env_exporter import ENV_FILE_KEY
from backend.features.backup._file_importer import LocalFileImporter


# ---------------------------------------------------------------------------
# Temel yazma testleri
# ---------------------------------------------------------------------------


class TestLocalFileImporterBasic:
    @pytest.mark.asyncio
    async def test_returns_dict(self, tmp_path: Path):
        importer = LocalFileImporter(tmp_path)
        result = await importer.import_files({})
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_writes_single_file(self, tmp_path: Path):
        importer = LocalFileImporter(tmp_path)
        files = {"conv_history/session_001.json": b'{"id": "001"}'}
        result = await importer.import_files(files)

        assert result["conv_history/session_001.json"] == "ok"
        written = tmp_path / "conv_history" / "session_001.json"
        assert written.exists()
        assert written.read_bytes() == b'{"id": "001"}'

    @pytest.mark.asyncio
    async def test_writes_multiple_files(self, tmp_path: Path):
        importer = LocalFileImporter(tmp_path)
        files = {
            "projects/proj/CLAUDE.md": b"# Claude",
            "projects/proj/BACKLOG.md": b"## Backlog",
            "conv_history/ses.json": b"{}",
        }
        result = await importer.import_files(files)

        assert all(v == "ok" for v in result.values())
        assert (tmp_path / "projects" / "proj" / "CLAUDE.md").read_bytes() == b"# Claude"

    @pytest.mark.asyncio
    async def test_returns_ok_status_for_each_file(self, tmp_path: Path):
        importer = LocalFileImporter(tmp_path)
        files = {"blacklist.json": b"a", "projects/b.txt": b"b"}
        result = await importer.import_files(files)

        assert result["blacklist.json"] == "ok"
        assert result["projects/b.txt"] == "ok"

    @pytest.mark.asyncio
    async def test_empty_files_dict_returns_empty(self, tmp_path: Path):
        importer = LocalFileImporter(tmp_path)
        result = await importer.import_files({})
        assert result == {}


# ---------------------------------------------------------------------------
# Dizin oluşturma testleri
# ---------------------------------------------------------------------------


class TestDirectoryCreation:
    @pytest.mark.asyncio
    async def test_creates_missing_parent_dirs(self, tmp_path: Path):
        importer = LocalFileImporter(tmp_path)
        files = {"projects/b/c/deep.md": b"deep content"}
        result = await importer.import_files(files)

        assert result["projects/b/c/deep.md"] == "ok"
        assert (tmp_path / "projects" / "b" / "c" / "deep.md").read_bytes() == b"deep content"

    @pytest.mark.asyncio
    async def test_creates_nested_structure(self, tmp_path: Path):
        importer = LocalFileImporter(tmp_path)
        files = {
            "projects/my_proj/src/main.py": b"# main",
            "projects/my_proj/src/utils.py": b"# utils",
        }
        result = await importer.import_files(files)

        assert all(v == "ok" for v in result.values())
        assert (tmp_path / "projects" / "my_proj" / "src" / "main.py").exists()


# ---------------------------------------------------------------------------
# .bak yedekleme testleri
# ---------------------------------------------------------------------------


class TestBackupOnOverwrite:
    @pytest.mark.asyncio
    async def test_existing_file_renamed_to_bak(self, tmp_path: Path):
        existing = tmp_path / "blacklist.json"
        existing.write_bytes(b"original")

        importer = LocalFileImporter(tmp_path)
        result = await importer.import_files({"blacklist.json": b"new content"})

        assert result["blacklist.json"] == "ok"
        assert existing.read_bytes() == b"new content"
        bak = tmp_path / "blacklist.json.bak"
        assert bak.exists()
        assert bak.read_bytes() == b"original"

    @pytest.mark.asyncio
    async def test_nested_existing_file_renamed_to_bak(self, tmp_path: Path):
        (tmp_path / "projects").mkdir()
        existing = tmp_path / "projects" / "file.txt"
        existing.write_bytes(b"old")

        importer = LocalFileImporter(tmp_path)
        result = await importer.import_files({"projects/file.txt": b"new"})

        assert result["projects/file.txt"] == "ok"
        assert existing.read_bytes() == b"new"
        assert (tmp_path / "projects" / "file.txt.bak").read_bytes() == b"old"

    @pytest.mark.asyncio
    async def test_nonexistent_file_written_without_bak(self, tmp_path: Path):
        importer = LocalFileImporter(tmp_path)
        result = await importer.import_files({"projects/new_file.txt": b"content"})

        assert result["projects/new_file.txt"] == "ok"
        assert (tmp_path / "projects/new_file.txt").read_bytes() == b"content"
        assert not (tmp_path / "projects" / "new_file.txt.bak").exists()


# ---------------------------------------------------------------------------
# Path traversal güvenlik testleri
# ---------------------------------------------------------------------------


class TestPathTraversalProtection:
    @pytest.mark.asyncio
    async def test_relative_path_traversal_blocked(self, tmp_path: Path):
        """../escape girişimi reddedilmeli."""
        importer = LocalFileImporter(tmp_path)
        files = {"../outside.txt": b"malicious"}
        result = await importer.import_files(files)

        assert result["../outside.txt"].startswith("error:")
        # Dosya data_dir dışına yazılmamış olmalı
        outside = tmp_path.parent / "outside.txt"
        assert not outside.exists()

    @pytest.mark.asyncio
    async def test_deep_traversal_blocked(self, tmp_path: Path):
        """../../etc/passwd tipi girişim reddedilmeli."""
        importer = LocalFileImporter(tmp_path)
        files = {"../../etc/passwd": b"root:x:0:0"}
        result = await importer.import_files(files)

        status = result["../../etc/passwd"]
        assert status.startswith("error:")

    @pytest.mark.asyncio
    async def test_valid_paths_still_work_after_traversal_check(self, tmp_path: Path):
        """Geçerli yollar traversal kontrolünden etkilenmemeli."""
        importer = LocalFileImporter(tmp_path)
        files = {
            "../outside.txt": b"bad",
            "projects/file.txt": b"good",
        }
        result = await importer.import_files(files)

        assert result["projects/file.txt"] == "ok"
        assert (tmp_path / "projects" / "file.txt").read_bytes() == b"good"


# ---------------------------------------------------------------------------
# Sembolik link koruması
# ---------------------------------------------------------------------------


class TestSymlinkProtection:
    @pytest.mark.asyncio
    async def test_symlink_target_not_overwritten(self, tmp_path: Path, tmp_path_factory):
        """Sembolik link hedefi silinip dosyayla değiştirilmemeli."""
        outside = tmp_path_factory.mktemp("outside") / "real.txt"
        outside.write_bytes(b"original")

        link = tmp_path / "blacklist.json"
        link.symlink_to(outside)

        importer = LocalFileImporter(tmp_path)
        result = await importer.import_files({"blacklist.json": b"injected"})

        assert result["blacklist.json"].startswith("error:")
        # Orijinal içerik korunmalı
        assert outside.read_bytes() == b"original"


# ---------------------------------------------------------------------------
# Default data_dir testleri
# ---------------------------------------------------------------------------


class TestDefaultDataDir:
    def test_constructor_accepts_none(self):
        importer = LocalFileImporter(None)
        assert importer._data_dir.name == "data"

    def test_constructor_resolves_path(self, tmp_path: Path):
        importer = LocalFileImporter(tmp_path)
        assert importer._data_dir == tmp_path.resolve()


# ---------------------------------------------------------------------------
# Hata durumu testleri
# ---------------------------------------------------------------------------


class TestErrorHandling:
    @pytest.mark.asyncio
    async def test_multiple_files_error_does_not_stop_others(self, tmp_path: Path):
        """Bir dosya başarısız olsa da diğerleri yazılmaya devam etmeli."""
        importer = LocalFileImporter(tmp_path)
        files = {
            "../bad.txt": b"bad",
            "projects/good.txt": b"good",
        }
        result = await importer.import_files(files)

        # bad.txt hata, good.txt ok
        assert result["../bad.txt"].startswith("error:")
        assert result["projects/good.txt"] == "ok"
        assert (tmp_path / "projects/good.txt").exists()


# ---------------------------------------------------------------------------
# SEC-SKILL-P16A-034 — izin listesi dışı yollar yazılmamalı
# ---------------------------------------------------------------------------


class TestExportAllowlist:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "rel_path",
        [
            "personal_agent.db",
            "scheduler.db",
            "claude_sessions/main.json",
            "active_context.json",
            "projects",  # dizin adının kendisi dosya olarak yazılamaz
            "blacklist.json/x",
            "projects/../scheduler.db",
        ],
    )
    async def test_non_exported_paths_rejected(self, tmp_path: Path, rel_path: str):
        importer = LocalFileImporter(tmp_path)
        result = await importer.import_files({rel_path: b"x"})

        assert result[rel_path].startswith("error:")
        assert not (tmp_path / "personal_agent.db").exists()
        assert not (tmp_path / "scheduler.db").exists()
        assert not (tmp_path / "claude_sessions").exists()
        assert not (tmp_path / "active_context.json").exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "rel_path",
        [
            "projects/p/CLAUDE.md",
            "conv_history/s.json",
            "browser_sessions/b.json",
            "media/m.bin",
            "blacklist.json",
            ENV_FILE_KEY,
        ],
    )
    async def test_exported_paths_accepted(self, tmp_path: Path, rel_path: str):
        importer = LocalFileImporter(tmp_path)
        result = await importer.import_files({rel_path: b"x"})

        assert result[rel_path] == "ok"
