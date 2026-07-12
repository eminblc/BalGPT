"""`routers/remote/_projects.py` — `/remote/api/projects*` REST katmanı testleri — RWEB-SEC-1.

`_API_GUARDS` uygulanması `test_remote_api_guards.py`'de denetlenir; bu dosya
route fonksiyonlarının kendi iş mantığını (404, 400, action dispatch) test eder.
`features/projects.py` mock'lanır — burada yalnızca router katmanı hedeflenir.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException


@pytest.mark.asyncio
async def test_get_project_detail_not_found_raises_404():
    from backend.routers.remote._projects import get_project_detail

    with patch("backend.features.projects.get_project", new=AsyncMock(return_value=None)):
        with pytest.raises(HTTPException) as exc_info:
            await get_project_detail("missing-id")

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_project_service_action_rejects_invalid_action():
    from backend.routers.remote._projects import project_service_action

    with pytest.raises(HTTPException) as exc_info:
        await project_service_action("proj1", "delete-everything")

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_project_service_action_not_found_raises_404():
    from backend.routers.remote._projects import project_service_action

    with patch("backend.features.projects.get_project", new=AsyncMock(return_value=None)):
        with pytest.raises(HTTPException) as exc_info:
            await project_service_action("missing-id", "start")

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_project_service_action_start_calls_start_project_services():
    from backend.routers.remote._projects import project_service_action

    fake_project = {"id": "proj1", "name": "Proj 1"}
    mock_session_mgr = MagicMock()
    mock_session_mgr.get.return_value = {"lang": "tr"}

    with patch("backend.features.projects.get_project", new=AsyncMock(return_value=fake_project)), \
         patch("backend.features.projects.start_project_services", new=AsyncMock()) as start_mock, \
         patch("backend.features.projects.stop_project_services", new=AsyncMock()) as stop_mock, \
         patch("backend.routers.remote._projects.get_session_mgr", return_value=mock_session_mgr):
        resp = await project_service_action("proj1", "start")

    assert resp.status_code == 200
    start_mock.assert_awaited_once()
    stop_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_project_service_action_restart_stops_then_starts():
    from backend.routers.remote._projects import project_service_action

    fake_project = {"id": "proj1", "name": "Proj 1"}
    mock_session_mgr = MagicMock()
    mock_session_mgr.get.return_value = {"lang": "tr"}

    with patch("backend.features.projects.get_project", new=AsyncMock(return_value=fake_project)), \
         patch("backend.features.projects.start_project_services", new=AsyncMock()) as start_mock, \
         patch("backend.features.projects.stop_project_services", new=AsyncMock()) as stop_mock, \
         patch("backend.routers.remote._projects.get_session_mgr", return_value=mock_session_mgr), \
         patch("backend.routers.remote._projects.asyncio.sleep", new=AsyncMock()):
        resp = await project_service_action("proj1", "restart")

    assert resp.status_code == 200
    stop_mock.assert_awaited_once()
    start_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_list_projects_returns_summary_fields():
    from backend.routers.remote._projects import list_projects

    fake_projects = [
        {"id": "p1", "name": "Proje 1", "status": "running", "metadata": '{"services": [{"port": 8123}]}'},
    ]
    with patch("backend.features.projects.list_projects", new=AsyncMock(return_value=fake_projects)):
        resp = await list_projects()

    import json
    body = json.loads(resp.body)
    assert body["projects"] == [
        {"id": "p1", "name": "Proje 1", "emoji": "🟢", "status": "running", "port": 8123},
    ]
