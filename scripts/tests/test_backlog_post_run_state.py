"""EXEC-POSTRUN-STATE-1 — koşu sonrası adımlar sürerken ilerleme dosyası "running" kalır."""
from __future__ import annotations

import json

from backend.features.backlog_executor._post_run_state import enter_post_run, leave_post_run


def _write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_enter_and_leave_restore_final_status(tmp_path):
    p = tmp_path / "progress.json"
    _write(p, {"status": "completed", "completed": 3})
    enter_post_run(p, "notes_analysis")
    assert _read(p)["status"] == "running" and _read(p)["post_run"] == "notes_analysis"
    enter_post_run(p, "closing")  # ikinci adım asıl sonucu ezmez
    assert _read(p)["post_run"] == "closing" and _read(p)["post_run_prev_status"] == "completed"
    leave_post_run(p)
    data = _read(p)
    assert data["status"] == "completed" and "post_run" not in data and "post_run_prev_status" not in data


def test_cancelled_result_is_restored(tmp_path):
    p = tmp_path / "progress.json"
    _write(p, {"status": "cancelled"})
    enter_post_run(p, "closing")
    leave_post_run(p)
    assert _read(p)["status"] == "cancelled"


def test_missing_or_broken_file_is_ignored(tmp_path):
    enter_post_run(tmp_path / "yok.json", "closing")
    leave_post_run(tmp_path / "yok.json")
    bad = tmp_path / "bozuk.json"
    bad.write_text("{", encoding="utf-8")
    enter_post_run(bad, "closing")
    assert bad.read_text(encoding="utf-8") == "{"
