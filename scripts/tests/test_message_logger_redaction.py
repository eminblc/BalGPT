"""REDACT-WRITE-1 — `messages` / `bridge_calls` tablolarına ham sır yazılmaz.

Bugüne kadar maskeleme yalnızca UZAKTAN LOG OKUMA yolundaydı
(`features/remote_cc/log_access.py`): sır diske giriyor, sadece uzak
istemciden gizleniyordu. Bu testler ters yönü kilitler — `db._sync_*`
çağrılarına ulaşan metinde sır KALMAMALI.

SQLite'a hiç dokunulmaz: `db._sync_message_log` / `db._sync_bridge_call_log`
monkeypatch ile yakalanır ve YAZILMAYA GİDEN argümanlar sınanır. Test
edilen şey depolama değil, "yazmadan önce maskele" sözleşmesidir.
"""
from __future__ import annotations

import pytest

from backend.store import message_logger

_PAT = "ghp_abcdefghijklmnopqrstuvwxyz0123"
_JWT_SECRET_LINE = "JWT_SECRET=1a2b3c4d5e6f7a8b9c0d1a2b3c4d5e6f"


@pytest.fixture()
def captured(monkeypatch):
    """`db._sync_*` çağrılarını yakalar — disk/DB'ye hiç gidilmez."""
    calls: dict[str, dict] = {}

    monkeypatch.setattr(message_logger.db, "_sync_message_log", lambda **kw: calls.update(message=kw))
    monkeypatch.setattr(message_logger.db, "_sync_bridge_call_log", lambda **kw: calls.update(bridge=kw))
    return calls


def test_gelen_mesaj_icerigi_maskelenir(captured):
    message_logger.log_inbound(
        msg_id="m1", sender="905301234567", msg_type="text",
        content=f"şunu çalıştır: export GITHUB_ACCESS_TOKEN={_PAT}",
    )
    content = captured["message"]["content"]
    assert _PAT not in content
    assert "<redacted>" in content


def test_giden_mesaj_icerigi_maskelenir(captured):
    message_logger.log_outbound(
        sender="905301234567", msg_type="text",
        content=f"komut çıktısı:\n{_JWT_SECRET_LINE}",
    )
    content = captured["message"]["content"]
    assert "1a2b3c4d5e6f7a8b9c0d1a2b3c4d5e6f" not in content
    assert "JWT_SECRET=<redacted>" in content


def test_ham_payload_da_maskelenir(captured):
    message_logger.log_inbound(
        msg_id="m2", sender="905301234567", msg_type="text", content="merhaba",
        raw_payload={"text": {"body": f"Authorization: Bearer eyJhbG.ciOiJIUzI.1NiJ9abcd"}},
    )
    assert "eyJhbG.ciOiJIUzI.1NiJ9abcd" not in captured["message"]["raw_json"]


def test_bridge_prompt_response_ve_hata_maskelenir(captured):
    message_logger.log_bridge_call(
        sender="905301234567", session_id="main",
        prompt=f"grep -r JWT .env → {_JWT_SECRET_LINE}",
        response=f"bulundu: {_PAT}",
        error_msg="postgres://owner:cokGizli123@localhost/db erisilemedi",
        success=False,
    )
    call = captured["bridge"]
    assert "1a2b3c4d5e6f7a8b9c0d1a2b3c4d5e6f" not in call["prompt"]
    assert _PAT not in call["response"]
    assert "cokGizli123" not in call["error_msg"]


def test_masum_icerik_bozulmaz(captured):
    """Yanlış pozitif maliyeti gerçek — sıradan mesaj aynen kalmalı."""
    original = "yarın saat 14:00'te toplantı var, hatırlat"
    message_logger.log_outbound(sender="905301234567", msg_type="text", content=original)
    assert captured["message"]["content"] == original


def test_token_sayaclari_korunur(captured):
    """`output_tokens: 1200` sır değil; maskelenirse teşhis verisi kaybolur."""
    payload = '{"usage":{"input_tokens":33,"output_tokens":1200}}'
    message_logger.log_bridge_call(sender="905301234567", session_id="main", prompt=payload)
    assert captured["bridge"]["prompt"] == payload
