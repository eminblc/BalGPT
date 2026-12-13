"""EXEC-ENGINE-CODEX-1 — `scripts/ops/executor_engine.py`: proje motor ayarı (göster / yaz / sil)."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from backend.features.backlog_executor.engines.selection import ProjectEngineConfig

_SPEC = importlib.util.spec_from_file_location(
    "ops_executor_engine", Path(__file__).resolve().parents[1] / "ops" / "executor_engine.py",
)
ops = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = ops  # dataclass modülünü sys.modules'ta arar
_SPEC.loader.exec_module(ops)


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "agent.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT, metadata TEXT, updated_at REAL)")
    con.execute("INSERT INTO projects VALUES ('a', 'A', ?, 0)", (json.dumps({"executor_closing": {"push": True}}),))
    con.execute("INSERT INTO projects VALUES ('b', 'B', '', 0)")
    con.commit()
    con.close()
    return path


def _meta(db: Path, pid: str) -> dict:
    con = sqlite3.connect(db)
    raw = con.execute("SELECT metadata FROM projects WHERE id=?", (pid,)).fetchone()[0]
    con.close()
    return json.loads(raw) if raw else {}


def _ids() -> tuple[str, ...]:
    return ("claude-code", "codex")


def test_set_all_keeps_other_metadata_and_is_read_by_executor(db):
    assert ops.main(["--db", str(db), "set", "codex", "--all", "--fallback", "claude-code"], engine_ids=_ids) == 0
    meta = _meta(db, "a")
    assert meta["executor_closing"] == {"push": True}
    assert meta["executor_engine"] == {"engine": "codex", "fallbackEngine": "claude-code"}
    cfg = ProjectEngineConfig.from_project({"metadata": json.dumps(_meta(db, "b"))})
    assert (cfg.engine, cfg.fallback_engine) == ("codex", "claude-code")


def test_clear_returns_to_default_claude(db):
    ops.main(["--db", str(db), "set", "codex", "a"], engine_ids=_ids)
    assert ops.main(["--db", str(db), "clear", "a"], engine_ids=_ids) == 0
    assert "executor_engine" not in _meta(db, "a")
    assert ProjectEngineConfig.from_project({"metadata": json.dumps(_meta(db, "a"))}).engine == ""


def test_unknown_engine_or_same_fallback_refused(db):
    assert ops.main(["--db", str(db), "set", "gpt", "--all"], engine_ids=_ids) == 2
    assert ops.main(["--db", str(db), "set", "codex", "--all", "--fallback", "codex"], engine_ids=_ids) == 2
    assert "executor_engine" not in _meta(db, "b")


def test_unknown_project_refused(db):
    with pytest.raises(KeyError):
        ops.main(["--db", str(db), "set", "codex", "yok"], engine_ids=_ids)


def test_real_catalog_ids_include_codex_and_claude():
    ids = ops.known_engine_ids()
    assert "codex" in ids and "claude-code" in ids


def test_show_lists_default(db, capsys):
    ops.main(["--db", str(db), "show"], engine_ids=_ids)
    assert "claude-code (varsayılan)" in capsys.readouterr().out
