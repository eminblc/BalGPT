"""EXEC-RUN-CANCELLED-1 — kullanıcının durdurduğu koşu `cancelled` kapanır (önceden `completed`)."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.backlog_executor._run_outcome import RunOutcome, resolve_outcome
from tests.test_backlog_executor import (  # noqa: F401 — fixture'lar
    _LIFECYCLE,
    _PROJECT_GET,
    _PROJECT_ID,
    _RUNNER_MODULE,
    _http_response,
    backlog_file,
    mock_settings,
    project_with_backlog,
)


@pytest.mark.parametrize(
    ("aborted", "cancel", "expected"),
    [
        (False, False, RunOutcome.COMPLETED),
        (True, False, RunOutcome.FAILED),
        (False, True, RunOutcome.CANCELLED),
        (True, True, RunOutcome.CANCELLED),  # bağlantı beklerken durdurma: sebep kullanıcı
    ],
)
def test_resolve_outcome(aborted, cancel, expected):
    assert resolve_outcome(aborted, cancel) is expected


def test_message_keys_are_distinct():
    keys = {outcome.message_key for outcome in RunOutcome}
    assert keys == {"backlog.done_summary", "backlog.run_cancelled", "backlog.run_aborted"}


@pytest.fixture
def lifecycle():
    lc = MagicMock()
    lc.start_run = AsyncMock(return_value="exec-run-001")
    lc.mark_running = AsyncMock()
    lc.mark_completed = AsyncMock()
    lc.mark_failed = AsyncMock()
    lc.mark_cancelled = AsyncMock()
    return lc


def _cancelling_client():
    """İlk maddeyi başarıyla bitirirken durdurma isteği gelir (madde sınırında durulur)."""
    from backend.guards.runtime_state import request_backlog_cancel

    ok = _http_response(200, {"answer": "Yapıldı, testler geçti.\nSTATUS: ok", "session_id": "executor_SEC-001"})

    async def post(*_a, **_kw):
        request_backlog_cancel(_PROJECT_ID)
        return ok

    client = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(side_effect=post)
    return client


@pytest.mark.asyncio
async def test_user_cancel_closes_run_as_cancelled(tmp_path, lifecycle, mock_settings, project_with_backlog):
    from backend.features.backlog_executor.runner import BacklogExecutorAgent
    from backend.guards.runtime_state import clear_backlog_cancel

    (tmp_path / "BACKLOG.md").write_text("- [ ] SEC-001 Birinci\n- [ ] SEC-002 İkinci\n", encoding="utf-8")
    messenger = MagicMock()
    messenger.send_text = AsyncMock()
    try:
        with patch(_PROJECT_GET, new=AsyncMock(return_value=project_with_backlog)), \
             patch(_LIFECYCLE, return_value=lifecycle), \
             patch(f"{_RUNNER_MODULE}.get_settings", return_value=mock_settings), \
             patch(f"{_RUNNER_MODULE}.httpx.AsyncClient", return_value=_cancelling_client()), \
             patch("backend.adapters.messenger.get_messenger", return_value=messenger), \
             patch(f"{_RUNNER_MODULE}._progress_file_path", return_value=tmp_path / "progress.json"):
            result = await BacklogExecutorAgent().run(_PROJECT_ID, parallel=1)
    finally:
        clear_backlog_cancel(_PROJECT_ID)

    assert result["completed"] == 1 and result["skipped"] == 1
    lifecycle.mark_cancelled.assert_awaited_once()
    lifecycle.mark_completed.assert_not_awaited()
    lifecycle.mark_failed.assert_not_awaited()
    assert json.loads((tmp_path / "progress.json").read_text())["status"] == "cancelled"
    texts = " ".join(call.args[1] for call in messenger.send_text.await_args_list)
    assert "Durduruldu" in texts
