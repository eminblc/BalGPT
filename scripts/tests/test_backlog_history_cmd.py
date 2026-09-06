"""/backlog-history — DASH-2: argüman ayrıştırma, satır modeli, liste ve dosya gönderimi."""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from backend.guards.commands._backlog_history_report import BacklogHistoryReport, BacklogRunView
from backend.guards.commands.backlog_history_cmd import (
    MAX_CHAT_LIMIT,
    BacklogHistoryCommand,
    HistoryQuery,
)

NOW = 1_800_000_000.0


def _row(i: int = 1, **kw) -> dict:
    base = {
        "id": f"run-{i:04d}-abcdef", "agent_type": "backlog_executor", "project_id": "proj-a",
        "session_id": "executor_proj-a_all", "status": "completed",
        "started_at": NOW - 4000 - i, "completed_at": NOW - 100 - i, "duration_ms": 3_900_000,
        "output": "completed=25 failed=0 skipped=0 total=25", "error_msg": None, "metadata": "{}",
        "created_at": NOW - 4000 - i,
    }
    base.update(kw)
    return base


# ── HistoryQuery ─────────────────────────────────────────────────────

class TestHistoryQuery:
    def test_defaults(self):
        q = HistoryQuery.parse("")
        assert (q.limit, q.project, q.as_file) == (5, None, False)

    def test_limit_capped(self):
        assert HistoryQuery.parse("20").limit == 20
        assert HistoryQuery.parse("500").limit == MAX_CHAT_LIMIT
        assert HistoryQuery.parse("0").limit == 1

    def test_file_words_and_project(self):
        q = HistoryQuery.parse("dosya proj-a")
        assert q.as_file and q.project == "proj-a"
        assert HistoryQuery.parse("FILE").as_file
        assert HistoryQuery.parse("tümü").as_file

    def test_button_suffix_colon_form(self):
        q = HistoryQuery.parse("file:rcc")
        assert q.as_file and q.project == "rcc"
        q = HistoryQuery.parse("20:rcc")
        assert q.limit == 20 and q.project == "rcc" and not q.as_file


# ── BacklogRunView ───────────────────────────────────────────────────

class TestBacklogRunView:
    def test_parses_output_counts_and_duration(self):
        v = BacklogRunView.from_row(_row())
        assert (v.completed, v.failed, v.skipped, v.total) == (25, 0, 0, 25)
        assert v.duration_s == pytest.approx(3900.0)
        assert v.icon == "✅" and not v.is_active and v.prefix == ""

    def test_prefix_from_session_id_when_no_metadata(self):
        v = BacklogRunView.from_row(_row(session_id="executor_proj-a_AUDIT-"))
        assert v.prefix == "AUDIT-"

    def test_metadata_wins_over_session_id(self):
        meta = '{"prefix": "SEC-", "backlog_file": "SEC_BACKLOG.md", "model": "opus", "dry_run": true, "run_id": "prog-1"}'
        v = BacklogRunView.from_row(_row(metadata=meta, session_id="executor_proj-a_all"))
        assert v.prefix == "SEC-" and v.backlog_file == "SEC_BACKLOG.md"
        assert v.model == "opus" and v.dry_run and v.progress_run_id == "prog-1"

    def test_aborted_counts_from_error_msg(self):
        v = BacklogRunView.from_row(_row(
            status="failed", output=None,
            error_msg="aborted (Bridge 503) — completed=1 failed=0 skipped=4 total=5",
        ))
        assert (v.completed, v.skipped, v.total) == (1, 4, 5)
        assert v.icon == "❌" and "Bridge 503" in v.error

    def test_running_duration_from_now(self):
        v = BacklogRunView.from_row(
            _row(status="running", completed_at=None, duration_ms=None, output=None), now=NOW,
        )
        assert v.is_active and v.duration_s == pytest.approx(4001.0)


# ── Satır biçimi ─────────────────────────────────────────────────────

class TestFormatRow:
    def test_completed_row(self):
        v = BacklogRunView.from_row(_row())
        row = BacklogHistoryCommand.format_row(1, v, "tr")
        assert row.startswith("1. ✅ ") and "*proj-a* · 25/25 · ❌0 · ⏱ 1sa 5dk" in row

    def test_extras(self):
        meta = '{"prefix": "AUDIT-", "backlog_file": "SUB.md", "run_id": "p1"}'
        v = BacklogRunView.from_row(_row(metadata=meta, output="completed=3 failed=1 skipped=2 total=6"))
        v.tokens = 123_456
        row = BacklogHistoryCommand.format_row(2, v, "tr")
        assert " ⏭2" in row and "prefix `AUDIT-`" in row and "`SUB.md`" in row and "🪙 123k" in row

    def test_failed_row_has_error(self):
        v = BacklogRunView.from_row(_row(status="failed", error_msg="kota bitti"))
        assert "↳ kota bitti" in BacklogHistoryCommand.format_row(1, v, "tr")


# ── Komut akışı ──────────────────────────────────────────────────────

def _patch_repo(rows: list[dict], total: int):
    return (
        patch("backend.store.repositories.agent_run_repo.agent_run_list_by_type", AsyncMock(return_value=rows)),
        patch("backend.store.repositories.agent_run_repo.agent_run_count_by_type", AsyncMock(return_value=total)),
        patch("backend.store.repositories.token_stat_repo.get_totals_by_run_ids", AsyncMock(return_value={})),
    )


class TestCommandList:
    def test_default_list_sends_five_with_buttons(self, _no_real_messenger_sends):
        rows = [_row(i) for i in range(1, 6)]
        p1, p2, p3 = _patch_repo(rows, 140)
        with p1 as lst, p2, p3:
            asyncio.run(BacklogHistoryCommand().execute("owner", "", {"lang": "tr"}))
        lst.assert_awaited_once_with("backlog_executor", project_id=None, limit=5)
        text, buttons = _no_real_messenger_sends.send_buttons.call_args.args[1:3]
        assert "son 5 / toplam 140" in text and text.count("\n1. ") == 1 and "5. ✅" in text
        assert [b["id"] for b in buttons] == ["backloghistory_file", "backloghistory_20", "backlog_status"]

    def test_project_filter_and_button_suffix(self, _no_real_messenger_sends):
        p1, p2, p3 = _patch_repo([_row(1, project_id="rcc")], 1)
        with p1 as lst, p2, p3:
            asyncio.run(BacklogHistoryCommand().execute("owner", "rcc 20", {"lang": "tr"}))
        lst.assert_awaited_once_with("backlog_executor", project_id="rcc", limit=20)
        text, buttons = _no_real_messenger_sends.send_buttons.call_args.args[1:3]
        assert "proje: *rcc*" in text
        assert buttons[0]["id"] == "backloghistory_file:rcc" and buttons[1]["id"] == "backloghistory_20:rcc"

    def test_empty(self, _no_real_messenger_sends):
        p1, p2, p3 = _patch_repo([], 0)
        with p1, p2, p3:
            asyncio.run(BacklogHistoryCommand().execute("owner", "", {"lang": "tr"}))
        _no_real_messenger_sends.send_text.assert_awaited_once()
        assert "📭" in _no_real_messenger_sends.send_text.call_args.args[1]

    def test_tokens_attached_from_metadata_run_id(self, _no_real_messenger_sends):
        rows = [_row(1, metadata='{"run_id": "prog-9"}')]
        p1, p2, _ = _patch_repo(rows, 1)
        totals = AsyncMock(return_value={"prog-9": {"input_tokens": 1000, "output_tokens": 500}})
        with p1, p2, patch("backend.store.repositories.token_stat_repo.get_totals_by_run_ids", totals):
            asyncio.run(BacklogHistoryCommand().execute("owner", "", {"lang": "tr"}))
        totals.assert_awaited_once_with(["prog-9"])
        assert "🪙 1k" in _no_real_messenger_sends.send_buttons.call_args.args[1]


class TestCommandFile:
    def test_file_export_sends_document_and_cleans_tmp(self, _no_real_messenger_sends):
        rows = [_row(i) for i in range(1, 4)]
        p1, p2, p3 = _patch_repo(rows, 3)
        sent: dict = {}

        async def fake_send_document(to, source, filename, caption=""):
            sent.update(to=to, source=source, filename=filename, caption=caption,
                        content=Path(source).read_text(encoding="utf-8"))

        _no_real_messenger_sends.send_document = AsyncMock(side_effect=fake_send_document)
        with p1 as lst, p2, p3:
            asyncio.run(BacklogHistoryCommand().execute("owner", "dosya", {"lang": "tr"}))
        assert lst.call_args.kwargs["limit"] >= 1000
        assert sent["filename"].startswith("backlog_history_all_") and sent["filename"].endswith(".md")
        assert "# Backlog Executor Geçmişi" in sent["content"] and "| 3 |" in sent["content"]
        assert "3 run" in sent["caption"]
        assert not Path(sent["source"]).exists()

    def test_file_export_without_media_support_falls_back_to_text(self):
        """MediaMessenger olmayan kanal → metin listesi."""
        from backend.adapters.messenger import messenger_factory

        class _TextOnly:
            supports_interactive_buttons = False

            def __init__(self):
                self.send_text = AsyncMock()
                self.send_buttons = AsyncMock()
                self.send_list = AsyncMock()

        m = _TextOnly()
        messenger_factory.set_messenger(m)
        try:
            p1, p2, p3 = _patch_repo([_row(1)], 1)
            with p1, p2, p3:
                asyncio.run(BacklogHistoryCommand().execute("owner", "file", {"lang": "tr"}))
        finally:
            messenger_factory.reset_messenger()
        text = m.send_text.call_args.args[1]
        assert "desteklemiyor" in text and "1. ✅" in text

    def test_send_failure_reports_and_cleans(self, _no_real_messenger_sends):
        _no_real_messenger_sends.send_document = AsyncMock(side_effect=RuntimeError("boom"))
        p1, p2, p3 = _patch_repo([_row(1)], 1)
        with p1, p2, p3:
            asyncio.run(BacklogHistoryCommand().execute("owner", "dosya", {"lang": "tr"}))
        assert "gönderilemedi" in _no_real_messenger_sends.send_text.call_args.args[1]
        assert not list(Path("/tmp").glob("backlog_history_*.md"))


# ── Rapor ────────────────────────────────────────────────────────────

class TestReport:
    def test_summary_by_project_and_rows(self):
        views = [
            BacklogRunView.from_row(_row(1)),
            BacklogRunView.from_row(_row(2, project_id="rcc", status="failed",
                                         output="completed=1 failed=1 skipped=3 total=5",
                                         error_msg="Bridge 503 | pipe")),
        ]
        views[0].tokens = 2000
        md = BacklogHistoryReport(views, lang="tr", project_filter=None, total_count=2, generated_at=NOW).build()
        assert "| Toplam run | 2 |" in md
        assert "| Run durumu (tamamlandı / başarısız / iptal / aktif) | 1 / 1 / 0 / 0 |" in md
        assert "| Item (tamamlanan / başarısız / atlanan) | 26 / 1 / 3 |" in md
        assert "| Başarı oranı (item) | %96 |" in md
        assert "| proj-a | 1 |" in md and "| rcc | 1 |" in md
        assert "Bridge 503 \\| pipe" in md          # tablo hücresinde boru kaçışı
        assert "| 1 |" in md and "| 2 |" in md and "🪙" not in md and "2k" in md
