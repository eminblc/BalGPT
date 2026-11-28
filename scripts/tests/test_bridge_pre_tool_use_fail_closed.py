"""SEC-SKILL-P16A-028: bypass dışı kipte PreToolUse kancası açık başarısız olmaz."""
from __future__ import annotations

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "claude-code-bridge" / "hooks" / "pre_tool_use.sh"
TOKEN = "hook-token-xyz"
STDIN = '{"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {"command": "id"}}'


class _FakeBridge:
    """Gerçek /perm_check gibi: token yoksa 401, varsa verilen gövdeyi döner."""

    def __init__(self, body: str = '{"decision":"approve"}', status: int = 200):
        outer = self
        self.seen: dict = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.seen = dict(self.headers)
                ok = self.headers.get("X-Bridge-Hook-Token") == TOKEN
                code, payload = (status, body) if ok else (401, '{"error":"Unauthorized"}')
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload.encode())

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


def _run(url: str, mode: str = "default", token: str | None = TOKEN) -> dict:
    env = {"PATH": "/usr/bin:/bin", "CLAUDE_CODE_PERMISSIONS": mode, "CLAUDE_BRIDGE_URL": url}
    if token is not None:
        env["CLAUDE_BRIDGE_HOOK_TOKEN"] = token
    out = subprocess.run(["bash", str(HOOK)], input=STDIN, capture_output=True,
                         text=True, timeout=15, env=env)
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.fixture
def bridge():
    started: list[_FakeBridge] = []

    def make(**kw):
        b = _FakeBridge(**kw)
        started.append(b)
        return b

    yield make
    for b in started:
        b.close()


def test_unreachable_bridge_blocks():
    assert _run("http://127.0.0.1:1")["decision"] == "block"


def test_missing_token_blocks_without_calling_bridge(bridge):
    b = bridge()
    assert _run(b.url, token=None)["decision"] == "block"
    assert b.seen == {}


def test_wrong_token_401_blocks(bridge):
    b = bridge()
    assert _run(b.url, token="wrong")["decision"] == "block"


def test_empty_or_garbage_response_blocks(bridge):
    assert _run(bridge(body="").url)["decision"] == "block"
    assert _run(bridge(body="<html>oops</html>").url)["decision"] == "block"


def test_bridge_decision_is_passed_through_and_mode_header_sent(bridge):
    b = bridge(body='{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"defer"}}')
    out = _run(b.url, mode="acceptEdits")
    assert out["hookSpecificOutput"]["permissionDecision"] == "defer"
    assert b.seen["X-Bridge-Perm-Mode"] == "acceptEdits"


def test_bypass_mode_still_approves_without_bridge():
    assert _run("http://127.0.0.1:1", mode="bypassPermissions", token=None)["decision"] == "approve"
