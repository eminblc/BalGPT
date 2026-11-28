"""SEC-SKILL-P16A-030: güvenilmeyen metin işleyen Bridge çağıranları kısıtlı perm_mode ister."""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.constants import BRIDGE_PERM_MODE_RESTRICTED

HOOK = Path(__file__).resolve().parents[1] / "claude-code-bridge" / "hooks" / "pre_tool_use.sh"


def _mock_client(captured: dict) -> AsyncMock:
    response = MagicMock()
    response.json.return_value = {"answer": "{}"}
    response.raise_for_status = MagicMock()

    async def fake_post(url, headers=None, json=None):
        captured.update(json)
        return response

    client = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(side_effect=fake_post)
    return client


def test_restricted_mode_is_not_bypass():
    assert BRIDGE_PERM_MODE_RESTRICTED == "plan"


@pytest.mark.asyncio
async def test_bridge_llm_provider_requests_restricted_mode():
    from backend.adapters.llm.bridge_provider import BridgeLLMProvider

    captured: dict = {}
    settings = MagicMock()
    settings.claude_bridge_url = "http://localhost:8013"
    settings.api_key.get_secret_value.return_value = "k"
    with patch("backend.adapters.llm.bridge_provider.settings", settings), \
         patch("backend.adapters.llm.bridge_provider.httpx.AsyncClient",
               return_value=_mock_client(captured)):
        await BridgeLLMProvider().complete([{"role": "user", "content": "x"}])
    assert captured["perm_mode"] == BRIDGE_PERM_MODE_RESTRICTED


@pytest.mark.asyncio
async def test_pdf_import_analysis_requests_restricted_mode():
    from backend.features.pdf_importer import PDFImporter

    captured: dict = {}
    importer = PDFImporter(MagicMock(), MagicMock())
    with patch("backend.features.chat.httpx.AsyncClient", return_value=_mock_client(captured)):
        await importer._analyze_with_bridge("belge metni")
    assert captured["session_id"] == "pdf_import"
    assert captured["perm_mode"] == BRIDGE_PERM_MODE_RESTRICTED


@pytest.mark.asyncio
async def test_send_to_bridge_omits_perm_mode_by_default():
    from backend.features.chat import send_to_bridge

    captured: dict = {}
    with patch("backend.features.chat.httpx.AsyncClient", return_value=_mock_client(captured)):
        await send_to_bridge("main", "selam")
    assert "perm_mode" not in captured


def test_pdf_write_rejects_dot_and_claude_paths(tmp_path):
    from backend.features.pdf_importer import PDFImporter

    importer = PDFImporter(MagicMock(), MagicMock())
    spec = {"main_files": [
        {"path": ".claude/settings.json", "content": "x"},
        {"path": "src/.git/hooks/pre-commit", "content": "x"},
        {"path": ".git/config", "content": "x"},
        {"path": "../escape.txt", "content": "x"},
        {"path": "src/main.py", "content": "ok"},
    ]}
    importer._write_project_files(tmp_path, spec)
    written = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert written == ["src/main.py"]
    assert not (tmp_path.parent / "escape.txt").exists()


@pytest.mark.parametrize("tool,decision", [
    ("Read", "approve"), ("Grep", "approve"),
    ("Bash", "block"), ("Write", "block"), ("Edit", "block"), ("WebFetch", "block"),
])
def test_pre_tool_use_hook_plan_mode_allows_only_read_only_tools(tool, decision):
    out = subprocess.run(
        ["bash", str(HOOK)],
        input=f'{{"tool_name": "{tool}", "tool_input": {{}}}}',
        capture_output=True, text=True, timeout=10,
        env={"PATH": "/usr/bin:/bin", "CLAUDE_CODE_PERMISSIONS": "plan"},
    )
    assert f'"decision":"{decision}"' in out.stdout
