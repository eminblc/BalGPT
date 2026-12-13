"""`tests/_backend_sources.py`: kaynak tarayan testlerin ortak dosya listesi (TEST-BACKEND-SCAN-IGNORED-DIRS-1)."""
from __future__ import annotations

import subprocess

import pytest

from tests import _backend_sources as bs


def _seed(root):
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (root / "static").mkdir()
    (root / "static" / "s.py").write_text("x = 2\n", encoding="utf-8")
    (root / "xtts_venv" / "lib").mkdir(parents=True)
    (root / "xtts_venv" / "lib" / "bad.py").write_bytes(b"\xff\xfe\x00 not utf-8\n")
    (root / "other_env" / "lib").mkdir(parents=True)
    (root / "other_env" / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
    (root / "other_env" / "lib" / "bad.py").write_bytes(b"\xff\xfe\x00")


def _rels(root, files):
    return [p.relative_to(root).as_posix() for p in files]


def test_walk_fallback_skips_venvs_without_git(tmp_path, monkeypatch):
    _seed(tmp_path)
    monkeypatch.setattr(bs, "_git_listed", lambda backend, pattern: None)
    files = bs.tracked_backend_sources(backend=tmp_path)
    assert _rels(tmp_path, files) == ["pkg/ok.py", "static/s.py"]


def test_exclude_prefixes(tmp_path, monkeypatch):
    _seed(tmp_path)
    monkeypatch.setattr(bs, "_git_listed", lambda backend, pattern: None)
    files = bs.tracked_backend_sources(exclude_prefixes=("static/",), backend=tmp_path)
    assert _rels(tmp_path, files) == ["pkg/ok.py"]


def test_git_listing_ignores_gitignored_dirs(tmp_path):
    try:
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git yok")
    _seed(tmp_path)
    (tmp_path / ".gitignore").write_text("xtts_venv/\nother_env/\n", encoding="utf-8")
    files = bs.tracked_backend_sources(backend=tmp_path)
    assert _rels(tmp_path, files) == ["pkg/ok.py", "static/s.py"]


def test_real_backend_has_sources_and_no_venv():
    rels = _rels(bs.BACKEND_DIR, bs.tracked_backend_sources())
    assert "main.py" in rels
    assert not [r for r in rels if r.startswith(("venv/", "xtts_venv/"))]
