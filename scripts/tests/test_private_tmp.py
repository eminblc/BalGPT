"""Süreç sahibine özel geçici dizin — herkesin yazabildiği /tmp'de öngörülebilir ad kalmasın (Sonar S5443).

Önceki hâl: yedekler (`/tmp/backup_*.99rb`, `/tmp/auto_backup_*`), içe aktarma öncesi DB kopyası
(`/tmp/pre_import_backup.db`, sabit ad), ekran görüntüleri (`/tmp/wa_internal_shot.png`, sabit ad;
`/tmp/monitor_<n>_<ad>.png`) herkesin yazabildiği dizine yazılıyordu. Aynı makinedeki başka bir
kullanıcı o adda bir symlink bırakırsa servis, kendi dosyalarından birinin üzerine DB içeriğini
yazar; ya da kendi açtığı dosyaya yazdırıp içeriği okur.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest

from backend.security.private_tmp import PrivateTempDir
from tests._backend_sources import tracked_backend_sources

_BACKEND = Path(__file__).resolve().parent.parent / "backend"


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


class TestPrivateTempDir:
    def test_root_is_owner_only_directory(self, tmp_path):
        tmp = PrivateTempDir(base=tmp_path, name="ajan")
        root = tmp.root
        assert root == tmp_path / "ajan"
        assert root.is_dir() and not root.is_symlink()
        assert os.lstat(root).st_uid == os.getuid()
        assert _mode(root) == 0o700

    def test_new_file_is_unique_and_owner_only(self, tmp_path):
        tmp = PrivateTempDir(base=tmp_path, name="ajan")
        a = tmp.new_file(prefix="backup_", suffix=".99rb")
        b = tmp.new_file(prefix="backup_", suffix=".99rb")
        assert a != b
        for p in (a, b):
            assert p.parent == tmp.root
            assert p.name.startswith("backup_") and p.name.endswith(".99rb")
            assert _mode(p) == 0o600

    @pytest.mark.asyncio
    async def test_new_file_async_matches_sync_contract(self, tmp_path):
        tmp = PrivateTempDir(base=tmp_path, name="ajan")
        p = await tmp.new_file_async(prefix="shot_", suffix=".png")
        assert p.parent == tmp.root and _mode(p) == 0o600

    def test_existing_loose_directory_is_tightened(self, tmp_path):
        loose = tmp_path / "ajan"
        loose.mkdir()
        loose.chmod(0o777)
        tmp = PrivateTempDir(base=tmp_path, name="ajan")
        assert tmp.root == loose
        assert _mode(loose) == 0o700

    def test_planted_symlink_is_not_followed(self, tmp_path):
        victim = tmp_path / "kurban"
        victim.mkdir()
        (tmp_path / "ajan").symlink_to(victim)
        tmp = PrivateTempDir(base=tmp_path, name="ajan")
        root = tmp.root
        assert root != tmp_path / "ajan"
        assert not root.is_symlink() and _mode(root) == 0o700
        assert victim not in tmp.new_file(prefix="x_").parents

    def test_planted_regular_file_is_not_used(self, tmp_path):
        (tmp_path / "ajan").write_text("tuzak")
        tmp = PrivateTempDir(base=tmp_path, name="ajan")
        assert tmp.root != tmp_path / "ajan" and tmp.root.is_dir()

    def test_contains(self, tmp_path):
        tmp = PrivateTempDir(base=tmp_path, name="ajan")
        inside = tmp.new_file(prefix="x_")
        assert tmp.contains(inside)
        assert not tmp.contains(tmp_path / "baska.png")
        assert not tmp.contains(tmp.root / ".." / "baska.png")


# Ad sabit kalması gereken tek sistem yolu: X11 soket dizini (protokolün sabit konumu; yalnız okunur).
_ALLOWED_TMP_LITERALS = {("features/desktop/desktop_common.py", "/tmp/.X11-unix")}
_TMP_LITERAL = re.compile(r"""["'](/(?:var/)?tmp(?:/[^"']*)?)["']""")


def test_backend_has_no_hardcoded_world_writable_tmp_paths():
    hits = []
    for path in tracked_backend_sources(exclude_prefixes=("static/",)):
        rel = path.relative_to(_BACKEND).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for literal in _TMP_LITERAL.findall(line):
                if (rel, literal) not in _ALLOWED_TMP_LITERALS:
                    hits.append(f"{rel}:{lineno} {literal}")
    assert hits == []


def test_db_import_snapshot_lives_in_private_dir(tmp_path, monkeypatch):
    from backend.features.backup import _db_importer
    from backend.security import private_tmp

    monkeypatch.setattr(private_tmp, "get_private_tmp", lambda: PrivateTempDir(base=tmp_path, name="ajan"))
    snapshot = _db_importer._snapshot_path()
    assert snapshot.parent == tmp_path / "ajan"
    assert _mode(snapshot.parent) == 0o700


def test_wizard_rejects_project_root_under_tmp():
    from backend.features.wizard_validator import WizardValidator

    assert WizardValidator.validate_path("/tmp/proje") == "unsafe_prefix"
    assert WizardValidator.validate_path("/srv/proje") is None


def test_desktop_output_path_must_be_private(tmp_path, monkeypatch):
    from backend.routers import _desktop_validation
    from backend.security import private_tmp

    tmp = PrivateTempDir(base=tmp_path, name="ajan")
    monkeypatch.setattr(private_tmp, "get_private_tmp", lambda: tmp)
    inside = str(tmp.root / "shot.png")
    assert _desktop_validation.validate_output_path(inside) == inside
    for outside in ("/tmp/shot.png", "/var/tmp/shot.png", str(tmp_path / "shot.png")):
        with pytest.raises(ValueError):
            _desktop_validation.validate_output_path(outside)


@pytest.mark.asyncio
async def test_telegram_media_is_saved_atomically_in_private_dir(tmp_path, monkeypatch):
    """S5445: `tempfile.mktemp` adı yalnız üretir, dosyayı açmaz — ad ile yazma arasında başka biri
    o ada symlink bırakabilir. İndirilen medya özel dizinde mkstemp ile (0600) açılmalı."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from backend.routers import _dispatcher
    from backend.security import private_tmp

    tmp = PrivateTempDir(base=tmp_path, name="ajan")
    monkeypatch.setattr(private_tmp, "get_private_tmp", lambda: tmp)
    downloader = MagicMock()
    downloader.download = AsyncMock(return_value=(b"\x89PNG", "image/png"))
    forward = AsyncMock()
    ctx = _dispatcher._MsgCtx(
        sender="s", msg_id="m", msg_type="image", text="", reply_id="", extra_desc="[görsel]",
        raw_payload={"tg_file_id": "F1"}, context_id="c", session={}, lang="tr",
    )
    with (
        patch.object(_dispatcher, "log_inbound"),
        patch("backend.adapters.media.get_media_downloader", return_value=downloader),
        patch.object(_dispatcher, "_forward_to_bridge", forward),
        patch("tempfile.mktemp", side_effect=AssertionError("mktemp yarış koşuludur")),
    ):
        await _dispatcher._handle_media(ctx)

    saved = [p for p in tmp.root.iterdir() if p.name.startswith("tg_media_")]
    assert len(saved) == 1
    assert saved[0].read_bytes() == b"\x89PNG"
    assert _mode(saved[0]) == 0o600
    assert str(saved[0]) in forward.await_args.args[1]
