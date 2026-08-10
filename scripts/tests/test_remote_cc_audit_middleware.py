"""RCc-6 — `RemoteCcAuditMiddleware` testleri.

Küçük bir FastAPI test app'i middleware'e sarılır (`test_client_ip_helper.py` ile
aynı TestClient deseni); `caplog` ile `backend.routers.remote_cc_audit`
logger'ının ürettiği tek satır doğrulanır.
"""
from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from backend.routers.remote_cc._audit_middleware import RemoteCcAuditMiddleware
from backend.routers.remote_cc._audit_state import stash_audit_state


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RemoteCcAuditMiddleware)

    @app.get("/remote-cc/jobs/{job_id}")
    async def get_job(job_id: str):
        return {"id": job_id}

    @app.get("/remote-cc/jobs")
    async def list_jobs(limit: int = 20):
        return {"jobs": []}

    @app.post("/remote-cc/chat")
    async def chat():
        return {"status": "queued"}

    @app.get("/remote-cc/rejected")
    async def rejected():
        raise HTTPException(status_code=403, detail="Forbidden")

    @app.get("/whatsapp/webhook")
    async def other_route():
        return {"ok": True}

    return app


@pytest.fixture
def client():
    return TestClient(_build_app(), raise_server_exceptions=False)


def _last_remote_cc_record(caplog):
    records = [r for r in caplog.records if r.name == "backend.routers.remote_cc_audit"]
    assert records, "remote_cc_audit logger'ına hiç kayıt düşmedi"
    return records[-1]


def test_non_remote_cc_path_is_not_logged(client, caplog):
    with caplog.at_level(logging.INFO, logger="backend.routers.remote_cc_audit"):
        resp = client.get("/whatsapp/webhook")
    assert resp.status_code == 200
    assert not [r for r in caplog.records if r.name == "backend.routers.remote_cc_audit"]


def test_successful_request_logs_status_200(client, caplog):
    with caplog.at_level(logging.INFO, logger="backend.routers.remote_cc_audit"):
        resp = client.get("/remote-cc/jobs/job-42")
    assert resp.status_code == 200
    msg = _last_remote_cc_record(caplog).getMessage()
    assert "status=200" in msg
    assert "path=/remote-cc/jobs/job-42" in msg
    assert "method=GET" in msg


def test_job_id_extracted_from_path_when_no_state_override(client, caplog):
    with caplog.at_level(logging.INFO, logger="backend.routers.remote_cc_audit"):
        client.get("/remote-cc/jobs/job-99")
    msg = _last_remote_cc_record(caplog).getMessage()
    assert "job_id=job-99" in msg


def test_query_string_used_as_params_fallback(client, caplog):
    with caplog.at_level(logging.INFO, logger="backend.routers.remote_cc_audit"):
        client.get("/remote-cc/jobs?limit=5")
    msg = _last_remote_cc_record(caplog).getMessage()
    assert "params=limit=5" in msg


def test_rejected_request_still_logged_with_real_status(client, caplog):
    with caplog.at_level(logging.INFO, logger="backend.routers.remote_cc_audit"):
        resp = client.get("/remote-cc/rejected")
    assert resp.status_code == 403
    msg = _last_remote_cc_record(caplog).getMessage()
    assert "status=403" in msg


def test_no_client_id_or_job_id_defaults_to_dash(client, caplog):
    with caplog.at_level(logging.INFO, logger="backend.routers.remote_cc_audit"):
        client.get("/remote-cc/jobs?limit=5")
    msg = _last_remote_cc_record(caplog).getMessage()
    assert "client_id=-" in msg
    assert "tool=-" in msg
    assert "scope=-" in msg


def test_duration_ms_is_present_and_nonnegative(client, caplog):
    with caplog.at_level(logging.INFO, logger="backend.routers.remote_cc_audit"):
        client.get("/remote-cc/jobs/j1")
    msg = _last_remote_cc_record(caplog).getMessage()
    import re
    match = re.search(r"duration_ms=(\d+)", msg)
    assert match is not None
    assert int(match.group(1)) >= 0


# ══════════════════════════════════════════════════════════════════
# stash_audit_state → middleware bütünlüğü (uçtan uca)
# ══════════════════════════════════════════════════════════════════

def _build_stash_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RemoteCcAuditMiddleware)

    @app.post("/remote-cc/chat")
    async def chat_handler(request: Request):
        stash_audit_state(
            request, client_id="dev-machine", job_id="job-abc",
            param_summary="conversation_id=c1 message_len=5", scope="chat",
        )
        return {"job_id": "job-abc", "status": "queued"}

    return app


def test_stashed_state_appears_in_audit_log(caplog):
    client = TestClient(_build_stash_app())
    with caplog.at_level(logging.INFO, logger="backend.routers.remote_cc_audit"):
        resp = client.post("/remote-cc/chat", json={"message": "hi"})
    assert resp.status_code == 200
    msg = _last_remote_cc_record(caplog).getMessage()
    assert "client_id=dev-machine" in msg
    assert "job_id=job-abc" in msg
    assert "scope=chat" in msg
    assert "params=conversation_id=c1 message_len=5" in msg
