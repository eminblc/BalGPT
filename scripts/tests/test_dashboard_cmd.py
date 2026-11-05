"""/dashboard — DASH-2: veri toplayıcı + bölüm renderer'ları + buton mantığı."""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest

from backend.guards.commands._dashboard_data import DashboardData, DashboardDataCollector
from backend.guards.commands._dashboard_sections import (
    AgentsSection,
    BacklogSection,
    GatesSection,
    ScannerSection,
    SchedulerSection,
)
from backend.guards.commands.dashboard_cmd import DashboardCommand

NOW = 1_800_000_000.0


def _data(**kw) -> DashboardData:
    d = DashboardData(now=NOW)
    for k, v in kw.items():
        setattr(d, k, v)
    return d


# ── Backlog bölümü ───────────────────────────────────────────────────

class TestBacklogSection:
    def test_active_entry_shows_eta_current_items_and_queue(self):
        d = _data(backlog_active=[{
            "project_id": "proj-a", "backlog_file": "BACKLOG.md", "total_items": 25,
            "completed": 9, "failed": 1, "skipped": 0, "started_at": NOW - 3600,
            "run_id": "586d335f-eae4", "queued_pending": 1,
            "in_progress": ["AUDIT-029", "AUDIT-030"], "prefix": "AUDIT-",
        }])
        text = BacklogSection().render(d, "tr")
        assert "▶️ *proj-a*" in text
        assert "10/25" in text and "✅9 ❌1 ⏭0" in text
        # 10 iş / 3600 sn → kalan 15 iş ≈ 5400 sn = 1sa 30dk
        assert "kalan ~1sa 30dk" in text
        assert "`AUDIT-029`, `AUDIT-030`" in text
        assert "Kuyrukta: 1" in text
        assert "prefix `AUDIT-`" in text

    def test_items_waiting_to_merge_count_as_done(self):
        d = _data(backlog_active=[{
            "project_id": "proj-a", "total_items": 28, "completed": 14, "failed": 0, "skipped": 0,
            "started_at": NOW - 3600, "run_id": "037b7f7f",
            "in_progress": ["ITEM-1"], "pending_merge": ["ITEM-2", "ITEM-3"],
        }])
        text = BacklogSection().render(d, "tr")
        assert "16/28" in text and "✅14 ⏳2 ❌0 ⏭0" in text
        assert "▓▓▓▓▓░░░░░ %57" in text
        assert "`ITEM-2`, `ITEM-3`" in text

    def test_branch_being_merged_is_shown_apart_from_the_queue(self):
        d = _data(backlog_active=[{
            "project_id": "proj-a", "total_items": 28, "completed": 14, "failed": 0, "skipped": 0,
            "started_at": NOW - 3600, "run_id": "037b7f7f",
            "pending_merge": ["ITEM-2", "ITEM-3"], "merging": "ITEM-2",
        }])
        text = BacklogSection().render(d, "tr")
        assert "16/28" in text and "✅14 ⏳2" in text         # iki dal da bitmiş iş sayılır
        assert "birleştiriliyor: `ITEM-2`" in text
        assert "birleşme sırasında: `ITEM-3`" in text

    def test_waiting_and_blocked_items_are_visible(self):
        d = _data(backlog_active=[{
            "project_id": "proj-a", "total_items": 28, "completed": 14, "failed": 0, "skipped": 0,
            "started_at": NOW - 3600, "run_id": "037b7f7f",
            "waiting_on": {"A-1": ["B-1"], "A-2": ["B-1"]},
            "blocked_items": [{"item": "C-1", "reason": "x"}],
        }])
        text = BacklogSection().render(d, "tr")
        assert "14/28" in text and "✅14 ❌0 ⏭0" in text
        assert "bağımlılık bekleyen: 2" in text
        assert "engelli: 1" in text

    def test_idle_shows_last_completed_run(self):
        d = _data(last_backlog_run={
            "id": "8c703e1c-aaaa", "project_id": "proj-a", "status": "completed",
            "started_at": NOW - 8000, "completed_at": NOW - 100, "duration_ms": 7_900_000,
            "output": "completed=25 failed=0 skipped=0 total=25", "metadata": "{}",
        })
        text = BacklogSection().render(d, "tr")
        assert text.startswith("🛠 Backlog executor: ⏹ boşta")
        assert "son: *proj-a* ✅25/25 ❌0" in text
        assert "2sa 11dk" in text

    def test_idle_shows_failed_run_reason(self):
        d = _data(last_backlog_run={
            "id": "x", "project_id": "rcc", "status": "failed", "started_at": NOW - 60,
            "completed_at": NOW, "duration_ms": 60_000, "output": None,
            "error_msg": "aborted (Bridge 503) — completed=1 failed=0 skipped=4 total=5",
        })
        text = BacklogSection().render(d, "tr")
        assert "başarısız" in text and "Bridge 503" in text

    def test_wrong_old_shape_is_ignored(self):
        """Eski top-level {'status': 'running'} şekli artık okunmuyor — aktif liste boşsa boşta."""
        d = _data()
        assert BacklogSection().render(d, "tr").startswith("🛠 Backlog executor: ⏹ boşta")


# ── Scanner bölümü ───────────────────────────────────────────────────

class TestScannerSection:
    @pytest.fixture(autouse=True)
    def _scan_enabled(self, monkeypatch):
        """Bölümün çizimi sınanır — tarama açıkken (SCAN-SUSPEND-1; kapalıyken boş döner)."""
        from backend.config import settings
        monkeypatch.setattr(settings, "scan_enabled", True, raising=False)

    def test_running_scanner_phase_with_eta(self):
        d = _data(scanner={
            "running_agent_run": {"id": "abc123def", "project_id": "rcc", "started_at": NOW - 900},
            "phase": "scanner", "scan_type": "security", "total_chunks": 40, "completed_chunks": 12,
        })
        text = ScannerSection().render(d, "tr")
        assert "security · *rcc* · faz: scanner" in text
        assert "12/40 chunk" in text
        assert "kalan ~35dk" in text
        assert "`abc123`" in text

    def test_reviewer_phase_uses_batches(self):
        d = _data(scanner={
            "running_agent_run": {"id": "r1", "started_at": NOW - 60},
            "phase": "reviewer", "scan_type": "bugfix", "total_batches": 8, "completed_batches": 0,
        })
        text = ScannerSection().render(d, "tr")
        assert "0/8 batch" in text and "hesaplanıyor" in text

    def test_idle_with_last_scan(self):
        d = _data(last_scan={"project_id": "proj-a", "scan_type": "test-coverage", "status": "reviewed",
                             "accepted": 11, "rejected": 158, "reviewed_at": NOW - 5})
        text = ScannerSection().render(d, "tr")
        assert "⏹ boşta" in text and "✅11 ❌158" in text and "test-coverage" in text

    def test_paused_flag(self):
        d = _data(scanner={"running_agent_run": None, "pause_requested": True, "phase": "scanner",
                           "scan_type": "security", "total_chunks": 4, "completed_chunks": 2, "started_at": NOW - 10})
        text = ScannerSection().render(d, "tr")
        assert "⏸" in text and "duraklatıldı" in text


# ── Scheduler bölümü ─────────────────────────────────────────────────

class TestSchedulerSection:
    def test_countdown_and_deleted_excluded(self):
        import datetime as dt
        nxt = dt.datetime.fromtimestamp(NOW + 2 * 3600 + 5 * 60, dt.timezone.utc).isoformat()
        d = _data(jobs=[
            {"id": "32349f00", "description": "Health Check", "cron_expr": "0 9 * * *", "active": 1,
             "action_type": "run_bridge", "status": "scheduled", "next_run_time": nxt},
            {"id": "deadbeef", "description": "silinmiş", "cron_expr": "0 1 * * *", "active": 1,
             "action_type": "run_bridge", "status": "deleted", "next_run_time": None},
            {"id": "aaaa1111", "description": "pasif", "cron_expr": "0 2 * * *", "active": 0,
             "action_type": "send_message", "status": "scheduled", "next_run_time": None},
        ])
        text = SchedulerSection().render(d, "tr")
        assert "(1 aktif / 2 toplam)" in text
        assert "Health Check" in text and "`0 9 * * *`" in text
        assert "⏳ 2sa 5dk sonra" in text
        assert "silinmiş" not in text

    def test_unavailable(self):
        assert "erişilemiyor" in SchedulerSection().render(_data(jobs=None), "tr")

    def test_no_next_run(self):
        d = _data(jobs=[{"id": "1", "description": "x", "cron_expr": "0 9 * * *", "active": 1,
                         "action_type": "run_bridge", "status": "scheduled", "next_run_time": None}])
        assert "sonraki: ?" in SchedulerSection().render(d, "tr")


# ── Agents / Gates ───────────────────────────────────────────────────

class TestAgentsAndGates:
    def test_agents_rows_and_pending(self):
        d = _data(active_runs=[
            {"id": "8c703e1c", "agent_type": "backlog_executor", "project_id": "proj-a",
             "status": "running", "started_at": NOW - 120},
            {"id": "1a2b3c4d", "agent_type": "scheduler_cron", "session_id": "main",
             "status": "pending", "created_at": NOW - 5},
        ])
        text = AgentsSection().render(d, "tr")
        assert "(2)" in text and "`backlog_executor`" in text and "2dk 0sn" in text
        assert "kuyrukta 5sn" in text

    def test_gates_line_with_remaining(self):
        d = _data(gates={
            "public": {"open": False, "remaining_seconds": None},
            "remote_cc": {"open": True, "auto_close_in_seconds": 43 * 60},
            "git": {"open": True},
        }, app_locked=True)
        text = GatesSection().render(d, "tr")
        assert "public kapalı" in text and "remote-cc açık (⏳ 43dk)" in text and "git açık" in text
        assert "kilitli" in text


# ── Komut orkestrasyonu ──────────────────────────────────────────────

class TestDashboardCommand:
    def test_render_has_header_footer_and_all_sections(self, monkeypatch):
        from backend.config import settings
        monkeypatch.setattr(settings, "scan_enabled", True, raising=False)  # SCAN-SUSPEND-1
        text = DashboardCommand().render(_data(), "tr")
        assert text.startswith("📊 *Dashboard")
        for marker in ("🎯", "🔍", "🛠", "🤖", "⏰", "🔐", "/backlog-history"):
            assert marker in text

    def test_buttons_stop_when_backlog_active(self):
        d = _data(backlog_active=[{"project_id": "proj-a"}])
        ids = [b["id"] for b in DashboardCommand.buttons(d, "tr")]
        assert ids == ["cmd_dashboard", "backlog_cancel_proj-a", "cmd_agents"]
        assert all(len(b["title"]) <= 20 for b in DashboardCommand.buttons(d, "tr"))

    def test_buttons_history_when_idle(self):
        ids = [b["id"] for b in DashboardCommand.buttons(_data(), "tr")]
        assert ids == ["cmd_dashboard", "cmd_backlog_history", "cmd_agents"]

    def test_section_error_does_not_break_render(self):
        class Boom:
            def render(self, data, lang):
                raise RuntimeError("x")
        text = DashboardCommand(sections=(Boom(),)).render(_data(), "tr")
        assert "Boom" in text and "çizilemedi" in text

    def test_execute_sends_buttons(self, _no_real_messenger_sends):
        fake = _data(backlog_active=[{"project_id": "p1"}])
        collector = AsyncMock()
        collector.collect = AsyncMock(return_value=fake)
        asyncio.run(DashboardCommand(collector=collector).execute("owner", "", {"lang": "tr"}))
        _no_real_messenger_sends.send_buttons.assert_awaited_once()
        text, buttons = _no_real_messenger_sends.send_buttons.call_args.args[1:3]
        assert "Dashboard" in text and buttons[1]["id"] == "backlog_cancel_p1"


# ── Veri toplayıcı ───────────────────────────────────────────────────

class TestCollector:
    def test_collect_reads_new_backlog_shape(self):
        collector = DashboardDataCollector()

        async def fake_fetch(path):
            if path.endswith("/backlog/status"):
                return {"active": [{"project_id": "proj-a", "status": "running"}, "junk"], "last": None}
            return {"running_agent_run": None}

        with patch.object(collector, "_fetch_json", side_effect=fake_fetch), \
             patch.object(DashboardDataCollector, "_last_backlog_run", AsyncMock(return_value=None)), \
             patch.object(DashboardDataCollector, "_active_runs", AsyncMock(return_value=[])), \
             patch.object(DashboardDataCollector, "_root_project", return_value=None), \
             patch.object(DashboardDataCollector, "_last_scan", return_value=None), \
             patch.object(DashboardDataCollector, "_jobs", return_value=[]), \
             patch.object(DashboardDataCollector, "_gates", return_value=None), \
             patch.object(DashboardDataCollector, "_app_locked", return_value=False):
            data = asyncio.run(collector.collect())
        assert data.backlog_active == [{"project_id": "proj-a", "status": "running"}]
        assert abs(data.now - time.time()) < 5

    def test_fetch_json_unreachable_returns_empty(self):
        collector = DashboardDataCollector(base_url="http://127.0.0.1:9", timeout=0.2)
        assert asyncio.run(collector._fetch_json("/x")) == {}

    def test_next_cron_fallback(self):
        iso = DashboardDataCollector._next_cron_iso("0 9 * * *")
        assert iso and "T09:00:00" in iso
        assert DashboardDataCollector._next_cron_iso("bozuk cron") is None
