"""RCC-FILES-1 — remote_cc dosya aktarımı testleri (feature + tool katmanı).

Kapsam:
  - `RemoteCcFileRootRegistry`  — CSV ayrıştırma, :ro bayrağı, geçersiz/yasaklı kök düşürme
  - `RemoteCcPathPolicy`        — traversal, symlink, bileşen/ad denylist'i, kök hapsi
  - `RemoteCcFileService`       — write/read/list happy-path + hata yolları, parçalı taşıma
  - `_tools_files.py`           — registry kaydı + scope'lar, base64, boyut sınırı,
                                  checksum, hata çevirisi, denetim izi/bildirim

Feature testleri gerçek dosya sistemine (tmp_path) yazar — yol güvenliği ancak
gerçek symlink/izinlerle anlamlı doğrulanır. Tool testleri servis katmanını
mock'lar (`test_remote_cc_tools.py`'nin deseni).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import BaseModel, ValidationError


# ══════════════════════════════════════════════════════════════════
# Yardımcılar
# ══════════════════════════════════════════════════════════════════

def _settings(tmp_path, roots: str = "", max_bytes: int = 8 * 1024 * 1024):
    """file_transfer'ın okuduğu iki alanı taşıyan sahte settings."""
    return SimpleNamespace(
        resolved_data_dir=tmp_path / "data",
        remote_cc_files_roots=roots,
        remote_cc_files_max_bytes=max_bytes,
    )


def _registry(tmp_path, roots: str = ""):
    from backend.features.remote_cc import file_transfer

    with patch.object(file_transfer, "settings", _settings(tmp_path, roots)):
        return file_transfer.RemoteCcFileRootRegistry().all()


def _service_with(tmp_path, roots: str = ""):
    """Servis + patch bağlamı — `with` içinde kullanılmalı."""
    from backend.features.remote_cc import file_transfer

    return file_transfer.RemoteCcFileService(), patch.object(
        file_transfer, "settings", _settings(tmp_path, roots),
    )


# ══════════════════════════════════════════════════════════════════
# RemoteCcFileRootRegistry
# ══════════════════════════════════════════════════════════════════

def test_builtin_inbox_root_always_present(tmp_path):
    roots = _registry(tmp_path)
    assert [r.name for r in roots] == ["inbox"]
    assert roots[0].writable is True
    assert roots[0].auto_create is True
    assert roots[0].path == (tmp_path / "data" / "remote_cc_files").resolve()


def test_configured_root_is_added(tmp_path):
    extra = tmp_path / "share"
    extra.mkdir()
    roots = {r.name: r for r in _registry(tmp_path, f"share:{extra}")}
    assert set(roots) == {"inbox", "share"}
    assert roots["share"].path == extra.resolve()
    assert roots["share"].writable is True
    assert roots["share"].auto_create is False


def test_ro_suffix_marks_root_read_only(tmp_path):
    extra = tmp_path / "proj"
    extra.mkdir()
    roots = {r.name: r for r in _registry(tmp_path, f"proj:{extra}:ro")}
    assert roots["proj"].writable is False


def test_rw_suffix_is_explicit_writable(tmp_path):
    extra = tmp_path / "proj"
    extra.mkdir()
    roots = {r.name: r for r in _registry(tmp_path, f"proj:{extra}:rw")}
    assert roots["proj"].writable is True


def test_configured_root_can_override_builtin_inbox(tmp_path):
    custom = tmp_path / "custom_inbox"
    custom.mkdir()
    roots = {r.name: r for r in _registry(tmp_path, f"inbox:{custom}")}
    assert len(roots) == 1
    assert roots["inbox"].path == custom.resolve()
    assert roots["inbox"].auto_create is False


def test_relative_root_path_is_dropped(tmp_path):
    roots = _registry(tmp_path, "bad:relative/path")
    assert [r.name for r in roots] == ["inbox"]


def test_invalid_root_name_is_dropped(tmp_path):
    extra = tmp_path / "x"
    extra.mkdir()
    roots = _registry(tmp_path, f"Bad Name:{extra}")
    assert [r.name for r in roots] == ["inbox"]


def test_root_in_absolute_denylist_is_dropped(tmp_path):
    roots = _registry(tmp_path, "etc:/etc/ssl,rootdir:/root/secrets")
    assert [r.name for r in roots] == ["inbox"]


def test_filesystem_root_is_dropped(tmp_path):
    roots = _registry(tmp_path, "everything:/")
    assert [r.name for r in roots] == ["inbox"]


def test_malformed_entry_is_dropped_without_breaking_others(tmp_path):
    good = tmp_path / "good"
    good.mkdir()
    roots = _registry(tmp_path, f"nocolon,,{'' }good:{good}")
    assert {r.name for r in roots} == {"inbox", "good"}


def test_unknown_root_raises(tmp_path):
    from backend.features.remote_cc import file_transfer

    with patch.object(file_transfer, "settings", _settings(tmp_path)):
        with pytest.raises(file_transfer.RemoteCcFileError) as exc:
            file_transfer.RemoteCcFileRootRegistry().get("nope")
    assert exc.value.code == "unknown_root"


def test_require_writable_rejects_ro_root(tmp_path):
    from backend.features.remote_cc import file_transfer

    extra = tmp_path / "proj"
    extra.mkdir()
    with patch.object(file_transfer, "settings", _settings(tmp_path, f"proj:{extra}:ro")):
        with pytest.raises(file_transfer.RemoteCcFileError) as exc:
            file_transfer.RemoteCcFileRootRegistry().require_writable("proj")
    assert exc.value.code == "root_not_writable"


# ══════════════════════════════════════════════════════════════════
# RemoteCcPathPolicy — traversal / denylist / symlink
# ══════════════════════════════════════════════════════════════════

def _root(tmp_path, writable=True):
    from backend.features.remote_cc.file_transfer import RemoteCcFileRoot

    base = tmp_path / "root"
    base.mkdir(exist_ok=True)
    return RemoteCcFileRoot(name="r", path=base.resolve(), writable=writable, auto_create=False)


@pytest.mark.parametrize("bad", [
    "../outside.txt",
    "sub/../../outside.txt",
    "/etc/passwd",
    "~/secret.txt",
    "",
    "   ",
    "with\x00nul.txt",
])
def test_policy_rejects_invalid_paths(tmp_path, bad):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError, RemoteCcPathPolicy

    with pytest.raises(RemoteCcFileError) as exc:
        RemoteCcPathPolicy().resolve(_root(tmp_path), bad)
    assert exc.value.code == "invalid_path"


@pytest.mark.parametrize("bad", [
    ".git/config",
    ".ssh/id_rsa",
    ".claude/settings.json",
    ".gnupg/secring.gpg",
    ".aws/credentials",
    ".env",
    ".env.production",
    "sub/prod.env",
    "keys/id_rsa",
    "keys/id_ed25519.pub",
    "certs/server.pem",
    "certs/tls.key",
    "data/personal_agent.db",
    "data/foo.sqlite3",
    "backups/full.99rb",
    "sub/.netrc",
    "sub/authorized_keys",
    "sub/credentials.json",
    "secret_example_steps.json",
    "secret_example.html",
    "sub/secret_example_quotes.json",
    # SEC-SKILL-P16A-020: ham günlükler ve oturum/konuşma depoları
    "outputs/logs/app.log",
    "outputs/logs/app.log.3",
    "outputs/logs/root_actions.log",
    "data/browser_sessions/site.json",
    "data/claude_sessions/main.json",
    "data/conv_history/web_1.json",
])
def test_policy_rejects_denylisted_names(tmp_path, bad):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError, RemoteCcPathPolicy

    with pytest.raises(RemoteCcFileError) as exc:
        RemoteCcPathPolicy().resolve(_root(tmp_path), bad)
    assert exc.value.code == "path_denied"


def test_policy_denylist_is_case_insensitive(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError, RemoteCcPathPolicy

    with pytest.raises(RemoteCcFileError) as exc:
        RemoteCcPathPolicy().resolve(_root(tmp_path), "Certs/Server.PEM")
    assert exc.value.code == "path_denied"


def test_policy_rejects_overlong_component(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError, RemoteCcPathPolicy

    with pytest.raises(RemoteCcFileError) as exc:
        RemoteCcPathPolicy().resolve(_root(tmp_path), "a" * 256)
    assert exc.value.code == "invalid_path"


def test_policy_rejects_symlinked_file(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError, RemoteCcPathPolicy

    root = _root(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (root.path / "link.txt").symlink_to(outside)

    with pytest.raises(RemoteCcFileError) as exc:
        RemoteCcPathPolicy().resolve(root, "link.txt")
    assert exc.value.code == "symlink_denied"


def test_policy_rejects_symlinked_parent_directory(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError, RemoteCcPathPolicy

    root = _root(tmp_path)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "f.txt").write_text("secret", encoding="utf-8")
    (root.path / "linkdir").symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(RemoteCcFileError) as exc:
        RemoteCcPathPolicy().resolve(root, "linkdir/f.txt")
    assert exc.value.code == "symlink_denied"


def test_policy_accepts_normal_nested_path(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcPathPolicy

    root = _root(tmp_path)
    resolved = RemoteCcPathPolicy().resolve(root, "sub/dir/report.md")
    assert resolved == root.path / "sub" / "dir" / "report.md"
    assert resolved.is_relative_to(root.path)


def test_policy_allows_empty_path_only_when_requested(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcPathPolicy

    root = _root(tmp_path)
    assert RemoteCcPathPolicy().resolve(root, "", allow_empty=True) == root.path


def test_policy_strips_dot_segments(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcPathPolicy

    root = _root(tmp_path)
    assert RemoteCcPathPolicy().resolve(root, "./sub/./f.txt") == root.path / "sub" / "f.txt"


# ══════════════════════════════════════════════════════════════════
# RemoteCcFileService — write
# ══════════════════════════════════════════════════════════════════

def test_write_creates_file_in_autocreated_inbox(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        result = asyncio.run(svc.write("inbox", "sub/hello.txt", b"merhaba", "create"))

    dest = tmp_path / "data" / "remote_cc_files" / "sub" / "hello.txt"
    assert dest.read_bytes() == b"merhaba"
    assert result.bytes_written == 7
    assert result.total_size == 7
    assert result.sha256 == hashlib.sha256(b"merhaba").hexdigest()
    assert result.path == "sub/hello.txt"
    assert result.abs_path == str(dest)


def test_write_uses_owner_only_permissions(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "f.txt", b"x", "create"))

    dest = tmp_path / "data" / "remote_cc_files" / "f.txt"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert not os.access(dest, os.X_OK)


def test_write_create_mode_refuses_existing_file(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "f.txt", b"first", "create"))
        with pytest.raises(RemoteCcFileError) as exc:
            asyncio.run(svc.write("inbox", "f.txt", b"second", "create"))
    assert exc.value.code == "file_exists"
    assert (tmp_path / "data" / "remote_cc_files" / "f.txt").read_bytes() == b"first"


def test_write_overwrite_mode_replaces_content(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "f.txt", b"first", "create"))
        result = asyncio.run(svc.write("inbox", "f.txt", b"second", "overwrite"))
    assert (tmp_path / "data" / "remote_cc_files" / "f.txt").read_bytes() == b"second"
    assert result.total_size == 6


def test_write_append_builds_file_in_chunks(tmp_path):
    """Parçalı gönderim sözleşmesi: 1. parça overwrite, sonrakiler append."""
    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "big.bin", b"AAA", "overwrite"))
        asyncio.run(svc.write("inbox", "big.bin", b"BBB", "append"))
        last = asyncio.run(svc.write("inbox", "big.bin", b"CCC", "append"))

    assert (tmp_path / "data" / "remote_cc_files" / "big.bin").read_bytes() == b"AAABBBCCC"
    assert last.bytes_written == 3
    assert last.total_size == 9


def test_write_append_requires_existing_file(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    svc, ctx = _service_with(tmp_path)
    with ctx:
        with pytest.raises(RemoteCcFileError) as exc:
            asyncio.run(svc.write("inbox", "missing.bin", b"x", "append"))
    assert exc.value.code == "not_found"


def test_write_to_read_only_root_is_rejected(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    ro = tmp_path / "ro"
    ro.mkdir()
    svc, ctx = _service_with(tmp_path, f"ro:{ro}:ro")
    with ctx:
        with pytest.raises(RemoteCcFileError) as exc:
            asyncio.run(svc.write("ro", "f.txt", b"x", "create"))
    assert exc.value.code == "root_not_writable"
    assert list(ro.iterdir()) == []


def test_write_to_missing_configured_root_is_rejected(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    missing = tmp_path / "does_not_exist"
    svc, ctx = _service_with(tmp_path, f"gone:{missing}")
    with ctx:
        with pytest.raises(RemoteCcFileError) as exc:
            asyncio.run(svc.write("gone", "f.txt", b"x", "create"))
    assert exc.value.code == "root_missing"
    assert not missing.exists()


def test_write_over_directory_is_rejected(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    svc, ctx = _service_with(tmp_path)
    with ctx:
        (tmp_path / "data" / "remote_cc_files" / "adir").mkdir(parents=True)
        with pytest.raises(RemoteCcFileError) as exc:
            asyncio.run(svc.write("inbox", "adir", b"x", "overwrite"))
    assert exc.value.code == "not_a_file"


def test_write_leaves_no_partial_file_behind(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "f.txt", b"data", "create"))
    names = [p.name for p in (tmp_path / "data" / "remote_cc_files").iterdir()]
    assert names == ["f.txt"]


def test_write_traversal_never_touches_disk(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    svc, ctx = _service_with(tmp_path)
    with ctx:
        with pytest.raises(RemoteCcFileError):
            asyncio.run(svc.write("inbox", "../escaped.txt", b"x", "overwrite"))
    assert not (tmp_path / "data" / "escaped.txt").exists()


# ══════════════════════════════════════════════════════════════════
# RemoteCcFileService — read
# ══════════════════════════════════════════════════════════════════

def test_read_returns_whole_file_with_file_hash(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "f.txt", b"content", "create"))
        result = asyncio.run(svc.read("inbox", "f.txt", 0, 1024))

    assert result.data == b"content"
    assert result.eof is True
    assert result.total_size == 7
    assert result.sha256_file == hashlib.sha256(b"content").hexdigest()
    assert result.sha256_chunk == result.sha256_file


def test_read_chunked_sets_eof_only_on_last_chunk(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "f.bin", b"0123456789", "create"))
        first = asyncio.run(svc.read("inbox", "f.bin", 0, 4))
        second = asyncio.run(svc.read("inbox", "f.bin", 4, 4))
        third = asyncio.run(svc.read("inbox", "f.bin", 8, 4))

    assert (first.data, first.eof, first.sha256_file) == (b"0123", False, None)
    assert (second.data, second.eof) == (b"4567", False)
    assert (third.data, third.eof) == (b"89", True)
    assert first.data + second.data + third.data == b"0123456789"


def test_read_at_exact_eof_offset_returns_empty(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "f.bin", b"abc", "create"))
        result = asyncio.run(svc.read("inbox", "f.bin", 3, 10))
    assert result.data == b""
    assert result.eof is True


def test_read_offset_past_end_is_rejected(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "f.bin", b"abc", "create"))
        with pytest.raises(RemoteCcFileError) as exc:
            asyncio.run(svc.read("inbox", "f.bin", 99, 10))
    assert exc.value.code == "offset_out_of_range"


def test_read_missing_file_raises_not_found(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    svc, ctx = _service_with(tmp_path)
    with ctx:
        (tmp_path / "data" / "remote_cc_files").mkdir(parents=True)
        with pytest.raises(RemoteCcFileError) as exc:
            asyncio.run(svc.read("inbox", "nope.txt", 0, 10))
    assert exc.value.code == "not_found"


def test_read_from_read_only_root_is_allowed(tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    (ro / "note.md").write_text("hello", encoding="utf-8")
    svc, ctx = _service_with(tmp_path, f"ro:{ro}:ro")
    with ctx:
        result = asyncio.run(svc.read("ro", "note.md", 0, 100))
    assert result.data == b"hello"


def test_read_cannot_reach_dotenv_even_inside_a_root(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".env").write_text("SECRET=1", encoding="utf-8")
    svc, ctx = _service_with(tmp_path, f"proj:{proj}:ro")
    with ctx:
        with pytest.raises(RemoteCcFileError) as exc:
            asyncio.run(svc.read("proj", ".env", 0, 100))
    assert exc.value.code == "path_denied"


def test_read_cannot_reach_raw_logs_inside_project_root(tmp_path):
    """SEC-SKILL-P16A-020: `logs` aracı maskeler; `file_get` aynı dosyayı ham veremez."""
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    proj = tmp_path / "proj"
    (proj / "outputs" / "logs").mkdir(parents=True)
    (proj / "outputs" / "logs" / "root_actions.log").write_text("ghp_SECRET", encoding="utf-8")
    svc, ctx = _service_with(tmp_path, f"proj:{proj}:ro")
    with ctx:
        with pytest.raises(RemoteCcFileError) as exc:
            asyncio.run(svc.read("proj", "outputs/logs/root_actions.log", 0, 100))
    assert exc.value.code == "path_denied"


def test_list_hides_logs_and_session_stores(tmp_path):
    proj = tmp_path / "proj"
    (proj / "outputs" / "logs").mkdir(parents=True)
    (proj / "outputs" / "logs" / "app.log").write_text("x", encoding="utf-8")
    (proj / "data" / "browser_sessions").mkdir(parents=True)
    (proj / "data" / "browser_sessions" / "s.json").write_text("{}", encoding="utf-8")
    (proj / "readme.txt").write_text("ok", encoding="utf-8")
    svc, ctx = _service_with(tmp_path, f"proj:{proj}:ro")
    with ctx:
        res = asyncio.run(svc.list_dir("proj", "", True, 100))
    paths = {e["path"] for e in res["entries"]}
    assert "readme.txt" in paths
    assert not any("app.log" in p or "browser_sessions" in p for p in paths)


# ══════════════════════════════════════════════════════════════════
# RemoteCcFileService — list
# ══════════════════════════════════════════════════════════════════

def test_list_returns_files_and_dirs(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "a.txt", b"aa", "create"))
        asyncio.run(svc.write("inbox", "sub/b.txt", b"bbb", "create"))
        listing = asyncio.run(svc.list_dir("inbox", "", False, 100))

    by_name = {e["name"]: e for e in listing["entries"]}
    assert set(by_name) == {"a.txt", "sub"}
    assert by_name["a.txt"]["type"] == "file"
    assert by_name["a.txt"]["size"] == 2
    assert by_name["sub"]["type"] == "dir"
    assert listing["truncated"] is False


def test_list_recursive_includes_nested_entries(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "sub/deep/c.txt", b"c", "create"))
        listing = asyncio.run(svc.list_dir("inbox", "", True, 100))
    assert "sub/deep/c.txt" in {e["path"] for e in listing["entries"]}


def test_list_hides_denylisted_and_symlinked_entries(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        base = tmp_path / "data" / "remote_cc_files"
        base.mkdir(parents=True)
        (base / "ok.txt").write_text("x", encoding="utf-8")
        (base / ".env").write_text("SECRET=1", encoding="utf-8")
        (base / "app.db").write_text("db", encoding="utf-8")
        (base / "link.txt").symlink_to(tmp_path / "outside.txt")
        listing = asyncio.run(svc.list_dir("inbox", "", False, 100))

    assert {e["name"] for e in listing["entries"]} == {"ok.txt"}


def test_list_limit_marks_truncated(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        for i in range(5):
            asyncio.run(svc.write("inbox", f"f{i}.txt", b"x", "create"))
        listing = asyncio.run(svc.list_dir("inbox", "", False, 2))
    assert len(listing["entries"]) == 2
    assert listing["truncated"] is True


def test_list_empty_autocreated_inbox_returns_empty(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        listing = asyncio.run(svc.list_dir("inbox", "", False, 10))
    assert listing == {"root": "inbox", "path": "", "entries": [], "truncated": False}


def test_list_file_path_raises_not_a_dir(tmp_path):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "f.txt", b"x", "create"))
        with pytest.raises(RemoteCcFileError) as exc:
            asyncio.run(svc.list_dir("inbox", "f.txt", False, 10))
    assert exc.value.code == "not_a_dir"


def test_roots_info_reports_writability_and_existence(tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    svc, ctx = _service_with(tmp_path, f"ro:{ro}:ro")
    with ctx:
        info = {r["name"]: r for r in svc.roots_info()}

    assert info["ro"]["writable"] is False
    assert info["ro"]["exists"] is True
    assert info["inbox"]["writable"] is True
    assert info["inbox"]["exists"] is False       # henüz oluşturulmadı


# ══════════════════════════════════════════════════════════════════
# Tool katmanı — kayıt sözleşmesi
# ══════════════════════════════════════════════════════════════════

def test_file_tools_registered_with_expected_scopes():
    from backend.routers.remote_cc._tools import RemoteCcTool, registry

    expected = {
        "file_put":   "files:write",
        "file_get":   "files:read",
        "file_list":  "files:read",
        "file_roots": "files:read",
    }
    for tool_id, scope in expected.items():
        tool = registry.get(tool_id)
        assert tool is not None, f"{tool_id} registry'de yok"
        assert tool.required_scope == scope
        assert isinstance(tool, RemoteCcTool)
        assert issubclass(tool.param_model, BaseModel)


def test_file_tools_reject_unknown_fields():
    """rcc'nin yetenek yoklaması 422'ye bağlı — bkz. docs §13/3."""
    from backend.routers.remote_cc._tools_files import FileGetParams, FilePutParams

    with pytest.raises(ValidationError):
        FilePutParams(path="a.txt", content_b64="", unknown_flag=True)
    with pytest.raises(ValidationError):
        FileGetParams(path="a.txt", nope=1)


def test_file_put_params_default_root_is_inbox():
    from backend.routers.remote_cc._tools_files import FilePutParams

    assert FilePutParams(path="a.txt", content_b64="").root == "inbox"


def test_file_put_params_rejects_unknown_mode():
    from backend.routers.remote_cc._tools_files import FilePutParams

    with pytest.raises(ValidationError):
        FilePutParams(path="a.txt", content_b64="", mode="delete")


def test_file_get_params_rejects_negative_offset():
    from backend.routers.remote_cc._tools_files import FileGetParams

    with pytest.raises(ValidationError):
        FileGetParams(path="a.txt", offset=-1)


# ══════════════════════════════════════════════════════════════════
# Tool katmanı — base64 / boyut / checksum
# ══════════════════════════════════════════════════════════════════

def _fake_settings_for_tools(max_bytes=1024, notify=False):
    return SimpleNamespace(
        remote_cc_files_max_bytes=max_bytes,
        remote_cc_notify_owner=notify,
        owner_id="owner",
        default_language="tr",
    )


def test_decode_rejects_oversize_before_decoding():
    from backend.routers.remote_cc import _tools_files
    from backend.routers.remote_cc._tools import RemoteCcToolError

    payload = base64.b64encode(b"x" * 2048).decode()
    with patch("backend.config.settings", _fake_settings_for_tools(max_bytes=1024)):
        with pytest.raises(RemoteCcToolError) as exc:
            _tools_files._decode(payload)
    assert exc.value.code == "too_large"


def test_decode_rejects_invalid_base64():
    from backend.routers.remote_cc import _tools_files
    from backend.routers.remote_cc._tools import RemoteCcToolError

    with patch("backend.config.settings", _fake_settings_for_tools()):
        with pytest.raises(RemoteCcToolError) as exc:
            _tools_files._decode("not base64!!!")
    assert exc.value.code == "invalid_base64"


def test_file_put_tool_writes_and_audits(tmp_path):
    from backend.routers.remote_cc import _tools_files

    payload = b"remote payload"
    params = _tools_files.FilePutParams(
        path="a.txt", content_b64=base64.b64encode(payload).decode(), mode="overwrite",
    )
    service = MagicMock()
    service.write = AsyncMock(return_value=SimpleNamespace(
        root="inbox", path="a.txt", abs_path="/tmp/a.txt", mode="overwrite",
        bytes_written=len(payload), total_size=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
    ))
    audit = MagicMock()

    with patch("backend.config.settings", _fake_settings_for_tools()), \
         patch.object(_tools_files, "get_remote_cc_file_service", return_value=service), \
         patch.object(_tools_files, "append_root_action_log", audit):
        result = asyncio.run(_tools_files.FilePutTool().execute(params))

    service.write.assert_awaited_once_with("inbox", "a.txt", payload, "overwrite")
    assert result["bytes_written"] == len(payload)
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()
    audit.assert_called_once()
    assert audit.call_args[0][1] == "file_put"


def test_file_put_tool_reports_checksum_mismatch():
    from backend.routers.remote_cc import _tools_files
    from backend.routers.remote_cc._tools import RemoteCcToolError

    params = _tools_files.FilePutParams(
        path="a.txt", content_b64=base64.b64encode(b"data").decode(), sha256="0" * 64,
    )
    service = MagicMock()
    service.write = AsyncMock(return_value=SimpleNamespace(
        root="inbox", path="a.txt", abs_path="/tmp/a.txt", mode="create",
        bytes_written=4, total_size=4, sha256=hashlib.sha256(b"data").hexdigest(),
    ))

    with patch("backend.config.settings", _fake_settings_for_tools()), \
         patch.object(_tools_files, "get_remote_cc_file_service", return_value=service):
        with pytest.raises(RemoteCcToolError) as exc:
            asyncio.run(_tools_files.FilePutTool().execute(params))
    assert exc.value.code == "checksum_mismatch"


def test_file_put_tool_translates_feature_error():
    from backend.features.remote_cc.file_transfer import RemoteCcFileError
    from backend.routers.remote_cc import _tools_files
    from backend.routers.remote_cc._tools import RemoteCcToolError

    params = _tools_files.FilePutParams(path="a.txt", content_b64="")
    service = MagicMock()
    service.write = AsyncMock(side_effect=RemoteCcFileError("path_denied", "nope"))

    with patch("backend.config.settings", _fake_settings_for_tools()), \
         patch.object(_tools_files, "get_remote_cc_file_service", return_value=service):
        with pytest.raises(RemoteCcToolError) as exc:
            asyncio.run(_tools_files.FilePutTool().execute(params))
    assert exc.value.code == "path_denied"
    assert exc.value.message == "nope"


def test_file_put_notifies_owner_once_but_not_on_append():
    from backend.routers.remote_cc import _tools_files

    service = MagicMock()
    service.write = AsyncMock(return_value=SimpleNamespace(
        root="inbox", path="a.bin", abs_path="/tmp/a.bin", mode="append",
        bytes_written=3, total_size=9, sha256="a" * 64,
    ))
    notify = AsyncMock()

    with patch("backend.config.settings", _fake_settings_for_tools()), \
         patch.object(_tools_files, "get_remote_cc_file_service", return_value=service), \
         patch.object(_tools_files, "append_root_action_log", MagicMock()), \
         patch.object(_tools_files, "_notify_owner", notify):
        params = _tools_files.FilePutParams(
            path="a.bin", content_b64=base64.b64encode(b"abc").decode(), mode="append",
        )
        asyncio.run(_tools_files.FilePutTool().execute(params))
        notify.assert_not_awaited()

        service.write = AsyncMock(return_value=SimpleNamespace(
            root="inbox", path="a.bin", abs_path="/tmp/a.bin", mode="overwrite",
            bytes_written=3, total_size=3, sha256="a" * 64,
        ))
        params = _tools_files.FilePutParams(
            path="a.bin", content_b64=base64.b64encode(b"abc").decode(), mode="overwrite",
        )
        asyncio.run(_tools_files.FilePutTool().execute(params))
        notify.assert_awaited_once()


def test_file_get_tool_returns_base64_and_clamps_max_bytes():
    from backend.routers.remote_cc import _tools_files

    service = MagicMock()
    service.read = AsyncMock(return_value=SimpleNamespace(
        root="inbox", path="a.txt", abs_path="/tmp/a.txt", offset=0,
        bytes_returned=5, total_size=5, eof=True, data=b"hello",
        sha256_chunk="c" * 64, sha256_file="c" * 64, modified_at="2026-08-13T00:00:00+00:00",
    ))

    with patch("backend.config.settings", _fake_settings_for_tools(max_bytes=1024)), \
         patch.object(_tools_files, "get_remote_cc_file_service", return_value=service), \
         patch.object(_tools_files, "append_root_action_log", MagicMock()):
        params = _tools_files.FileGetParams(path="a.txt", max_bytes=999_999)
        result = asyncio.run(_tools_files.FileGetTool().execute(params))

    # İstemcinin istediği 999_999 sunucu sınırına (1024) kırpılır.
    service.read.assert_awaited_once_with("inbox", "a.txt", 0, 1024)
    assert base64.b64decode(result["content_b64"]) == b"hello"
    assert result["eof"] is True


def test_file_get_tool_uses_server_limit_when_max_bytes_zero():
    from backend.routers.remote_cc import _tools_files

    service = MagicMock()
    service.read = AsyncMock(return_value=SimpleNamespace(
        root="inbox", path="a.txt", abs_path="/tmp/a.txt", offset=0,
        bytes_returned=0, total_size=0, eof=True, data=b"",
        sha256_chunk="c" * 64, sha256_file="c" * 64, modified_at="2026-08-13T00:00:00+00:00",
    ))

    with patch("backend.config.settings", _fake_settings_for_tools(max_bytes=4096)), \
         patch.object(_tools_files, "get_remote_cc_file_service", return_value=service), \
         patch.object(_tools_files, "append_root_action_log", MagicMock()):
        asyncio.run(_tools_files.FileGetTool().execute(_tools_files.FileGetParams(path="a.txt")))

    service.read.assert_awaited_once_with("inbox", "a.txt", 0, 4096)


def test_file_roots_tool_exposes_roots_and_limit(tmp_path):
    from backend.routers.remote_cc import _tools_files

    service = MagicMock()
    service.roots_info = MagicMock(return_value=[{"name": "inbox"}])

    with patch("backend.config.settings", _fake_settings_for_tools(max_bytes=4096)), \
         patch.object(_tools_files, "get_remote_cc_file_service", return_value=service):
        result = asyncio.run(_tools_files.FileRootsTool().execute(_tools_files.FileRootsParams()))

    assert result == {
        "roots": [{"name": "inbox"}],
        "max_bytes_per_call": 4096,
        "default_root": "inbox",
    }


def test_notify_owner_is_silent_when_disabled():
    from backend.routers.remote_cc import _tools_files

    messenger = MagicMock()
    with patch("backend.config.settings", _fake_settings_for_tools(notify=False)), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", messenger):
        asyncio.run(_tools_files._notify_owner("remote_cc.file_put_notify", root="inbox", path="a", size=1))
    messenger.assert_not_called()


# ══════════════════════════════════════════════════════════════════
# Uçtan uca — tool → gerçek servis → disk (registry.dispatch üzerinden)
# ══════════════════════════════════════════════════════════════════

def test_dispatch_round_trip_put_then_get(tmp_path):
    """`registry.dispatch()` ile gönder → al: baytlar birebir korunur."""
    from backend.features.remote_cc import file_transfer
    from backend.routers.remote_cc._tools import registry

    payload = bytes(range(256))
    real_service = file_transfer.RemoteCcFileService()

    with patch.object(file_transfer, "settings", _settings(tmp_path)), \
         patch("backend.config.settings", _fake_settings_for_tools(max_bytes=1024)), \
         patch("backend.routers.remote_cc._tools_files.get_remote_cc_file_service",
               return_value=real_service), \
         patch("backend.routers.remote_cc._tools_files.append_root_action_log", MagicMock()):
        asyncio.run(registry.dispatch("file_put", {
            "path": "bin/blob.dat",
            "content_b64": base64.b64encode(payload).decode(),
            "mode": "overwrite",
        }))
        got = asyncio.run(registry.dispatch("file_get", {"path": "bin/blob.dat"}))

    assert base64.b64decode(got["content_b64"]) == payload
    assert got["eof"] is True
    assert got["sha256_file"] == hashlib.sha256(payload).hexdigest()
    assert (tmp_path / "data" / "remote_cc_files" / "bin" / "blob.dat").read_bytes() == payload


def test_dispatch_rejects_traversal_end_to_end(tmp_path):
    from backend.features.remote_cc import file_transfer
    from backend.routers.remote_cc._tools import RemoteCcToolError, registry

    real_service = file_transfer.RemoteCcFileService()
    with patch.object(file_transfer, "settings", _settings(tmp_path)), \
         patch("backend.config.settings", _fake_settings_for_tools()), \
         patch("backend.routers.remote_cc._tools_files.get_remote_cc_file_service",
               return_value=real_service):
        with pytest.raises(RemoteCcToolError) as exc:
            asyncio.run(registry.dispatch("file_put", {
                "path": "../../../etc/cron.d/pwned",
                "content_b64": base64.b64encode(b"x").decode(),
                "mode": "overwrite",
            }))
    assert exc.value.code == "invalid_path"


# ══════════════════════════════════════════════════════════════════
# RCC-AGENTFILE-1 — ajan talimat dosyalarına YAZMA kapalı, OKUMA açık
# ══════════════════════════════════════════════════════════════════

_AGENT_FILES = [
    "CLAUDE.md",
    "claude.md",                 # büyük/küçük harf duyarsız olmalı
    "CLAUDE.local.md",
    "GUARDRAILS.md",
    "BACKLOG.md",
    "AGENT.md",
    "MEMORY.md",
    ".claude-routes.json",
    "active_context.json",
    ".mcp.json",
]


@pytest.mark.parametrize("name", _AGENT_FILES)
def test_write_to_agent_instruction_file_is_denied(tmp_path, name):
    """Kök ajanın sistem promptu/görev listesi uzaktan zehirlenemez."""
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    svc, ctx = _service_with(tmp_path)
    with ctx:
        with pytest.raises(RemoteCcFileError) as exc_info:
            asyncio.run(svc.write("inbox", name, b"zehirli icerik", "create"))

    assert exc_info.value.code == "write_denied"
    assert not (tmp_path / "data" / "remote_cc_files" / name).exists()


@pytest.mark.parametrize("name", ["CLAUDE.md", "BACKLOG.md", "active_context.json"])
def test_write_denied_in_subdirectory_too(tmp_path, name):
    """Alt dizine gizlenmiş hedef de reddedilir (yalnızca kök seviyesi değil)."""
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    svc, ctx = _service_with(tmp_path)
    with ctx:
        with pytest.raises(RemoteCcFileError) as exc_info:
            asyncio.run(svc.write("inbox", f"a/b/{name}", b"x", "create"))
    assert exc_info.value.code == "write_denied"


def test_write_denied_also_blocks_append_mode(tmp_path):
    """`append` ile BACKLOG.md'ye madde eklemek de kapalı (executor tetiklenemez)."""
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    inbox = tmp_path / "data" / "remote_cc_files"
    inbox.mkdir(parents=True)
    (inbox / "BACKLOG.md").write_text("# mevcut\n", encoding="utf-8")

    svc, ctx = _service_with(tmp_path)
    with ctx:
        with pytest.raises(RemoteCcFileError) as exc_info:
            asyncio.run(svc.write("inbox", "BACKLOG.md", b"- [ ] EVIL-1 ...", "append"))
    assert exc_info.value.code == "write_denied"
    assert (inbox / "BACKLOG.md").read_text(encoding="utf-8") == "# mevcut\n"


@pytest.mark.parametrize("name", ["CLAUDE.md", "BACKLOG.md", ".claude-routes.json"])
def test_reading_agent_instruction_file_is_still_allowed(tmp_path, name):
    """OKUMA bilerek serbest — uzak ajanın proje kurallarını okuması meşrudur."""
    inbox = tmp_path / "data" / "remote_cc_files"
    inbox.mkdir(parents=True)
    (inbox / name).write_bytes(b"kurallar")

    svc, ctx = _service_with(tmp_path)
    with ctx:
        result = asyncio.run(svc.read("inbox", name, 0, 1024))
    assert result.data == b"kurallar"


def test_listing_agent_instruction_files_is_still_allowed(tmp_path):
    inbox = tmp_path / "data" / "remote_cc_files"
    inbox.mkdir(parents=True)
    (inbox / "CLAUDE.md").write_bytes(b"x")

    svc, ctx = _service_with(tmp_path)
    with ctx:
        listing = asyncio.run(svc.list_dir("inbox", "", False, 50))
    assert any(e["name"] == "CLAUDE.md" for e in listing["entries"])


def test_ordinary_markdown_write_still_works(tmp_path):
    """Kural dar: NOTLAR.md gibi sıradan dosyalar etkilenmez."""
    svc, ctx = _service_with(tmp_path)
    with ctx:
        result = asyncio.run(svc.write("inbox", "notlar.md", b"selam", "create"))
    assert result.bytes_written == 5


# ══════════════════════════════════════════════════════════════════
# SEC-SKILL-P16A-019 — executor'ın talimat girdileri yazmaya kapalı
# ══════════════════════════════════════════════════════════════════

_EXECUTOR_INPUT_FILES = [
    "AGENTS.md", "agents.md", "GEMINI.md", ".cursorrules",
    "BACKLOG.md", "MOBILE-BACKLOG.md", "sprint2_backlog.md", "backlog.md",
    "EXECUTORS_COMMENTS.md", "executors_comments.md",
    ".backlog-model-rules.json",
    ".executor/worktree-hook", ".executor/queue/X-1/backlog.md",
    ".cursor/rules/evil.mdc",
]


@pytest.mark.parametrize("name", _EXECUTOR_INPUT_FILES)
def test_write_to_executor_instruction_input_is_denied(tmp_path, name):
    from backend.features.remote_cc.file_transfer import RemoteCcFileError

    svc, ctx = _service_with(tmp_path)
    with ctx:
        with pytest.raises(RemoteCcFileError) as exc_info:
            asyncio.run(svc.write("inbox", name, b"zehirli", "create"))
    assert exc_info.value.code == "write_denied"
    assert not (tmp_path / "data" / "remote_cc_files" / name).exists()


def test_executor_instruction_inputs_parity_with_denylist():
    """Executor'ın gerçekte okuduğu talimat adları yasak listeden düşemez."""
    import fnmatch

    from backend.features.backlog_executor._notes_analysis import COMMENTS_FILE
    from backend.features.backlog_executor._queue import QUEUE_BACKLOG
    from backend.features.backlog_executor._worktrees import QUEUE_RELDIR
    from backend.features.backlog_executor._hooks import HOOK_RELPATH
    from backend.features.backlog_executor.engines.rules import AGENTS_FILE, CLAUDE_FILE
    from backend.features.backlog_executor.routing.rules import PROJECT_RULES_FILE
    from backend.features.remote_cc.file_transfer import (
        _WRITE_DENIED_COMPONENTS, _WRITE_DENIED_NAME_PATTERNS,
    )

    names = [AGENTS_FILE, CLAUDE_FILE, COMMENTS_FILE, QUEUE_BACKLOG, "BACKLOG.md",
             "X-BACKLOG.md", PROJECT_RULES_FILE]
    for name in names:
        lowered = name.lower()
        assert any(fnmatch.fnmatch(lowered, p) for p in _WRITE_DENIED_NAME_PATTERNS), name
    # Kuyruk dizini ve kanca aynı `.executor/` köküne bağlı — kök bileşen yasak olmalı.
    assert QUEUE_RELDIR.parts[0].lower() in _WRITE_DENIED_COMPONENTS
    assert HOOK_RELPATH.parts[0].lower() in _WRITE_DENIED_COMPONENTS


def test_ordinary_files_still_writable(tmp_path):
    svc, ctx = _service_with(tmp_path)
    with ctx:
        asyncio.run(svc.write("inbox", "notes/readme.md", b"ok", "create"))
        asyncio.run(svc.write("inbox", "backlog-notes.txt", b"ok", "create"))
