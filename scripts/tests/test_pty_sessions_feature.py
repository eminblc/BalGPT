"""`features/pty_sessions.py::PtySessionManager` feature-seviyesi testleri — RWEB-SEC-1.

`test_remote_terminal_api.py`/`test_remote_terminal_ws.py` router katmanını
`PtySessionManager`'ı mock'layarak test eder (TOTP-once, HTTP sözleşmesi).
Bu dosya asıl feature'ı (`_scrub_env`, `_RingBuffer`, gerçek `bash -i` süreç
yaşam döngüsü — create/write/kill) doğrudan hedefler.
"""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest


# ── _scrub_env — sır sızıntısı önleme ────────────────────────────────────────

def test_scrub_env_removes_secret_patterns_and_sets_term():
    from backend.features.pty_sessions import _scrub_env

    source = {
        "ANTHROPIC_API_KEY": "sk-secret",
        "WHATSAPP_TOKEN": "tok",
        "SOME_SECRET": "s3cr3t",
        "DB_PSSWRD": "p4ss",
        "ADMIN_PASSWORD": "p4ss2",
        "HOME": "/home/user",
        "PATH": "/usr/bin",
        "TERM": "dumb",
    }
    scrubbed = _scrub_env(source)

    for leaked_key in (
        "ANTHROPIC_API_KEY", "WHATSAPP_TOKEN", "SOME_SECRET", "DB_PSSWRD", "ADMIN_PASSWORD",
    ):
        assert leaked_key not in scrubbed

    assert scrubbed["HOME"] == "/home/user"
    assert scrubbed["PATH"] == "/usr/bin"
    assert scrubbed["TERM"] == "xterm-256color"


def test_scrub_env_case_insensitive_matching():
    from backend.features.pty_sessions import _scrub_env

    scrubbed = _scrub_env({"anthropic_key_lower": "x", "my_token": "y"})
    assert "anthropic_key_lower" not in scrubbed
    assert "my_token" not in scrubbed


def test_scrub_env_drops_secrets_the_old_pattern_list_missed():
    """SEC-PTY-ENV-SCRUB-1: ortak SecretEnvFilter — eski PTY listesinin kaçırdığı adlar."""
    from backend.features.pty_sessions import _scrub_env

    scrubbed = _scrub_env({
        "TOTP_SECRET_ADMIN": "x",
        "NGROK_AUTHTOKEN": "x",
        "CREDENTIAL_GITHUB_PASS": "x",
        "HOME": "/home/user",
    })
    for leaked_key in ("TOTP_SECRET_ADMIN", "NGROK_AUTHTOKEN", "CREDENTIAL_GITHUB_PASS"):
        assert leaked_key not in scrubbed
    assert scrubbed["HOME"] == "/home/user"


def test_scrub_env_uses_injected_filter():
    """Tek kaynak: karar enjekte edilen süzgeçten gelir, PTY'de ikinci liste yok."""
    from backend.features.pty_sessions import _scrub_env
    from backend.features.terminal_env import SecretEnvFilter

    flt = SecretEnvFilter({"custom_setting_field"}, patterns=())
    scrubbed = _scrub_env({"CUSTOM_SETTING_FIELD": "x", "MY_TOKEN": "y"}, flt)
    assert "CUSTOM_SETTING_FIELD" not in scrubbed
    assert scrubbed["MY_TOKEN"] == "y"


# ── _RingBuffer — sabit boyutlu scrollback ───────────────────────────────────

def test_ring_buffer_returns_full_data_under_limit():
    from backend.features.pty_sessions import _RingBuffer

    buf = _RingBuffer(max_bytes=100)
    buf.append(b"hello")
    buf.append(b" world")
    assert buf.snapshot() == b"hello world"


def test_ring_buffer_trims_oldest_data_when_over_limit():
    from backend.features.pty_sessions import _RingBuffer

    buf = _RingBuffer(max_bytes=10)
    buf.append(b"0123456789")  # tam 10 byte
    buf.append(b"ABCDE")       # +5 byte -> ilk 5 byte atılmalı
    snapshot = buf.snapshot()
    assert len(snapshot) == 10
    assert snapshot == b"56789ABCDE"


def test_ring_buffer_min_size_is_one_byte():
    from backend.features.pty_sessions import _RingBuffer

    buf = _RingBuffer(max_bytes=0)
    buf.append(b"xyz")
    assert len(buf.snapshot()) == 1
    assert buf.snapshot() == b"z"


# ── PtySessionManager — unknown term_id davranışları ─────────────────────────

@pytest.mark.asyncio
async def test_manager_operations_on_unknown_term_id():
    from backend.features.pty_sessions import PtySessionManager

    manager = PtySessionManager()
    assert manager.get("missing") is None
    assert manager.list() == []
    assert await manager.resize("missing", 80, 24) is False
    assert await manager.rename("missing", "x") is False
    assert await manager.write_stdin("missing", "ls\n") is False
    assert await manager.kill("missing") is False
    assert manager.attach("missing") is None
    manager.detach("missing", asyncio.Queue())  # no-op, exception atmamalı


# ── PtySessionManager — gerçek bash -i süreç yaşam döngüsü ───────────────────

@pytest.mark.asyncio
async def test_manager_create_write_scrollback_and_kill():
    """create() gerçek bir `bash -i` süreci açar; write_stdin ile yazılan komutun
    çıktısı ring buffer'a (scrollback) yansımalı; kill() süreci sonlandırıp
    manager'dan silmeli."""
    from backend.features.pty_sessions import PtySessionManager

    mock_settings = MagicMock()
    mock_settings.remote_term_max_sessions = 6
    mock_settings.remote_term_buffer_kb = 256

    manager = PtySessionManager()
    with patch("backend.config.settings", mock_settings):
        session = await manager.create(title="test-term")

    try:
        assert session.alive is True
        assert manager.get(session.term_id) is session
        assert any(s["term_id"] == session.term_id for s in manager.list())

        marker = "pty_test_marker_9f3a"
        ok = await manager.write_stdin(session.term_id, f"echo {marker}\n")
        assert ok is True

        # Pompa task'ının çıktıyı ring buffer'a yazması için kısa bekleme.
        for _ in range(50):
            if marker.encode() in session.scrollback():
                break
            await asyncio.sleep(0.1)
        assert marker.encode() in session.scrollback()
    finally:
        killed = await manager.kill(session.term_id)
        assert killed is True

    assert manager.get(session.term_id) is None
    assert manager.list() == []
    assert session.alive is False


@pytest.mark.asyncio
async def test_manager_create_enforces_max_sessions():
    from backend.features.pty_sessions import PtySessionManager

    mock_settings = MagicMock()
    mock_settings.remote_term_max_sessions = 1
    mock_settings.remote_term_buffer_kb = 256

    manager = PtySessionManager()
    with patch("backend.config.settings", mock_settings):
        session = await manager.create(title="only-one")
        try:
            with pytest.raises(RuntimeError, match="Maksimum"):
                await manager.create(title="second")
        finally:
            await manager.kill(session.term_id)


@pytest.mark.asyncio
async def test_manager_attach_detach_subscribes_and_unsubscribes_listener():
    from backend.features.pty_sessions import PtySessionManager

    mock_settings = MagicMock()
    mock_settings.remote_term_max_sessions = 6
    mock_settings.remote_term_buffer_kb = 256

    manager = PtySessionManager()
    with patch("backend.config.settings", mock_settings):
        session = await manager.create(title="attach-test")

    try:
        attached = manager.attach(session.term_id)
        assert attached is not None
        scrollback, queue = attached
        assert scrollback == b""
        assert isinstance(queue, asyncio.Queue)
        assert queue in session._listeners  # noqa: SLF001 — feature-internal doğrulama

        manager.detach(session.term_id, queue)
        assert queue not in session._listeners  # noqa: SLF001
    finally:
        await manager.kill(session.term_id)


@pytest.mark.asyncio
async def test_manager_write_stdin_noop_after_kill():
    from backend.features.pty_sessions import PtySessionManager

    mock_settings = MagicMock()
    mock_settings.remote_term_max_sessions = 6
    mock_settings.remote_term_buffer_kb = 256

    manager = PtySessionManager()
    with patch("backend.config.settings", mock_settings):
        session = await manager.create(title="kill-then-write")

    await manager.kill(session.term_id)
    # kill() sonrası term_id manager'dan silindiği için write_stdin False dönmeli.
    assert await manager.write_stdin(session.term_id, "echo x\n") is False


@pytest.mark.asyncio
async def test_audit_stdin_never_logs_line_content(caplog):
    """SEC-SKILL-P16A-021: stdin denetimi satır içeriğini (parola/sır olabilir)
    remote_audit.log'a yazmamalı; yalnızca uzunluk kaydedilir."""
    import logging

    from backend.features.pty_sessions import PtySession

    session = PtySession(
        term_id="t1", title="x", master_fd=-1, process=MagicMock(), buffer_bytes=1024,
    )
    fake_password = "Zx9QwErTy-FAKE-pass-1234"
    with caplog.at_level(logging.INFO, logger="backend.features.pty_sessions_audit"):
        session._audit_stdin(f"export MINIO_ROOT_PASSWORD={fake_password}\r")
        session._audit_stdin(fake_password[:10])
        session._audit_stdin(fake_password[10:] + "\n")

    text = caplog.text
    assert "pty_stdin" in text
    assert fake_password not in text
    assert "MINIO_ROOT_PASSWORD" not in text
    assert fake_password[:10] not in text
    assert f"len={len('export MINIO_ROOT_PASSWORD=' + fake_password)}" in text
    assert f"len={len(fake_password)}" in text
