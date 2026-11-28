"""SEC-SKILL-P16A-003 — /internal/terminal saklı sudo parolasını TOTP'siz vermez.

Eskiden "sudo" geçen her komuta `SYSTEM_PSSWRD` stdin'den besleniyordu; loopback'e
ulaşan her çağıran root alıyordu. Artık:

- sudo içeren komut, gövdede geçerli owner TOTP (`code`) yoksa çalıştırılmaz,
- onay tek kullanımlıktır (pencere açmaz),
- parola `execute_command(allow_sudo_password=True)` olmadan hiç verilmez,
- alt sürecin ortamından sırlar çıkarılır (`printenv SYSTEM_PSSWRD` boş döner).
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient


def _client() -> AsyncClient:
    from backend.routers.terminal_router import router

    app = FastAPI()
    app.include_router(router)
    transport = ASGITransport(app=app, client=("127.0.0.1", 54321))
    return AsyncClient(transport=transport, base_url="http://localhost:8010")


@pytest.fixture
def _shell_on(monkeypatch):
    from backend.config import settings

    monkeypatch.setattr(settings, "restrict_shell", False, raising=False)


@pytest.fixture
def _run(_shell_on):
    result = MagicMock(stdout="ok", returncode=0, timed_out=False)
    with patch("backend.features.terminal.execute_command", AsyncMock(return_value=result)) as run:
        yield run


def _gate_with(verifier_result):
    from backend.features.terminal import mentions_sudo
    from backend.routers._terminal_sudo_gate import TerminalSudoGate

    verifier = MagicMock()
    verifier.try_unlock = AsyncMock(return_value=verifier_result)
    return TerminalSudoGate(verifier, mentions_sudo), verifier


# ── mentions_sudo ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "sudo id",
    "sudo -S id",
    "whoami;sudo id",
    "whoami && sudo id",
    "/usr/bin/sudo id",
    's"u"do id',
    "s\\udo id",
    "echo x | sudo tee /etc/hosts",
    "SUDO id",
    "echo $(sudo cat /etc/shadow)",
    "echo a# ; sudo id",    # SEC-SKILL-P16A-006: kelime içi `#` yorum değil
])
def test_mentions_sudo_detects(cmd):
    from backend.features.terminal import mentions_sudo

    assert mentions_sudo(cmd) is True


@pytest.mark.parametrize("cmd", ["ls -la", "echo pseudo", "cat sudo_exec.log", ""])
def test_mentions_sudo_ignores(cmd):
    from backend.features.terminal import mentions_sudo

    assert mentions_sudo(cmd) is False


def test_mentions_sudo_covers_every_password_injection():
    """`_sudo_stdin`'in parola verdiği her komut kapıya da takılmalı."""
    from backend.features import terminal

    for cmd in ["sudo id", 's"u"do id', "a 'sudo' b", "sudo", 'x "sudo"']:
        if "sudo" in terminal._sudo_split(cmd):
            assert terminal.mentions_sudo(cmd), cmd


# ── Router: regresyon ───────────────────────────────────────────────────────

async def test_sudo_without_code_requires_totp_and_does_not_run(_run):
    async with _client() as client:
        resp = await client.post("/internal/terminal", json={"cmd": "sudo id"})
    assert resp.status_code == 403
    body = resp.json()
    assert body["requires_totp"] is True
    assert body["ok"] is False
    _run.assert_not_called()


async def test_chained_sudo_without_code_requires_totp(_run):
    async with _client() as client:
        resp = await client.post("/internal/terminal", json={"cmd": "whoami;sudo id"})
    assert resp.status_code == 403
    _run.assert_not_called()


async def test_sudo_with_invalid_code_does_not_run(_run):
    gate, verifier = _gate_with((False, None))
    with patch("backend.routers.terminal_router.get_terminal_sudo_gate", return_value=gate):
        async with _client() as client:
            resp = await client.post("/internal/terminal", json={"cmd": "sudo id", "code": "000000"})
    assert resp.status_code == 403
    assert resp.json()["requires_totp"] is True
    verifier.try_unlock.assert_awaited_once_with("000000")
    _run.assert_not_called()


async def test_sudo_lockout_does_not_run(_run):
    gate, _ = _gate_with((False, 600))
    with patch("backend.routers.terminal_router.get_terminal_sudo_gate", return_value=gate):
        async with _client() as client:
            resp = await client.post("/internal/terminal", json={"cmd": "sudo id", "code": "123456"})
    assert resp.status_code == 403
    assert "kilid" in resp.json()["stdout"].lower()
    _run.assert_not_called()


async def test_sudo_with_valid_code_runs_with_password(_run):
    gate, _ = _gate_with((True, None))
    with patch("backend.routers.terminal_router.get_terminal_sudo_gate", return_value=gate):
        async with _client() as client:
            resp = await client.post("/internal/terminal", json={"cmd": "sudo id", "code": "123456"})
    assert resp.status_code == 200
    _run.assert_awaited_once()
    assert _run.await_args.kwargs["allow_sudo_password"] is True


async def test_plain_command_runs_without_password(_run):
    async with _client() as client:
        resp = await client.post("/internal/terminal", json={"cmd": "ls"})
    assert resp.status_code == 200
    assert _run.await_args.kwargs["allow_sudo_password"] is False


# ── Tek kullanımlık onay ────────────────────────────────────────────────────

async def test_valid_code_does_not_open_a_window():
    """ttl=0 doğrulayıcı: başarılı TOTP sonrası kapı açık kalmaz."""
    from backend.guards.permission import TotpVerdict
    from backend.routers._desktop_totp_gate import DesktopTotpGate

    perm = MagicMock()
    perm.verify_totp_verdict.return_value = TotpVerdict.OK
    gate = DesktopTotpGate(ttl_seconds=0, lockout_sender="internal_terminal_sudo")
    with patch("backend.routers._desktop_totp_gate.get_perm_mgr", return_value=perm), \
         patch("backend.store.sqlite_store.totp_get_lockout", AsyncMock(return_value=(0, None))) as get_l, \
         patch("backend.store.sqlite_store.totp_reset_lockout", AsyncMock()) as reset_l:
        ok, _ = await gate.try_unlock("123456")
    assert ok is True
    assert gate.is_unlocked() is False
    get_l.assert_awaited_once_with("internal_terminal_sudo", "owner")
    reset_l.assert_awaited_once_with("internal_terminal_sudo", "owner")


# ── execute_command: parola ve ortam ────────────────────────────────────────

def _fake_proc():
    proc = MagicMock()
    proc.communicate = AsyncMock(return_value=(b"", b""))
    proc.returncode = 0
    return proc


async def test_execute_command_withholds_password_when_not_allowed(monkeypatch):
    from backend.config import settings
    from backend.features import terminal
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "system_psswrd", SecretStr("hunter2"), raising=False)
    spawn = AsyncMock(return_value=_fake_proc())
    with patch.object(asyncio, "create_subprocess_shell", spawn):
        await terminal.execute_command("sudo id", allow_sudo_password=False)
    args, kwargs = spawn.await_args
    assert args[0] == "sudo id"            # -S eklenmedi
    assert kwargs["stdin"] is None
    spawn.return_value.communicate.assert_awaited_once_with(input=None)


async def test_execute_command_default_keeps_messenger_behavior(monkeypatch):
    """Messenger /terminal (TOTP'den geçmiş) yolu: varsayılan parola verir."""
    from backend.config import settings
    from backend.features import terminal
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "system_psswrd", SecretStr("hunter2"), raising=False)
    spawn = AsyncMock(return_value=_fake_proc())
    with patch.object(asyncio, "create_subprocess_shell", spawn):
        await terminal.execute_command("sudo id")
    assert spawn.await_args.args[0] == "sudo -S id"
    spawn.return_value.communicate.assert_awaited_once_with(input=b"hunter2\n")


async def test_execute_command_child_env_has_no_secrets(monkeypatch):
    from backend.features import terminal

    monkeypatch.setenv("SYSTEM_PSSWRD", "hunter2")
    monkeypatch.setenv("TOTP_SECRET_ADMIN", "JBSWY3DP")
    monkeypatch.setenv("NGROK_AUTHTOKEN", "tok")
    result = await terminal.execute_command(
        "printenv SYSTEM_PSSWRD TOTP_SECRET_ADMIN NGROK_AUTHTOKEN; echo end",
        allow_sudo_password=False,
    )
    assert "hunter2" not in result.stdout
    assert "JBSWY3DP" not in result.stdout
    assert "tok\n" not in result.stdout
    assert result.stdout.strip().endswith("end")


# ── SecretEnvFilter ─────────────────────────────────────────────────────────

def test_secret_env_filter_drops_secrets_keeps_session_vars():
    from backend.features.terminal_env import SecretEnvFilter

    env = {
        "SYSTEM_PSSWRD": "x", "TOTP_SECRET": "x", "TOTP_SECRET_ADMIN": "x",
        "API_KEY": "x", "TELEGRAM_BOT_TOKEN": "x", "NGROK_AUTHTOKEN": "x",
        "CREDENTIAL_GITHUB_PASS": "x", "CREDENTIAL_GITHUB_USER": "x",
        "ANTHROPIC_BASE_URL": "x", "CUSTOM_SETTING_FIELD": "x",
        "PATH": "/usr/bin", "HOME": "/home/u", "DISPLAY": ":0",
        "XAUTHORITY": "/run/x", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/bus",
    }
    kept = SecretEnvFilter({"custom_setting_field"}).filter(env)
    assert set(kept) == {"PATH", "HOME", "DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS"}


def test_settings_secret_fields_are_all_filtered():
    """`Settings`'e eklenen her SecretStr alanı adıyla süzülür."""
    from pydantic import SecretStr

    from backend.config import Settings
    from backend.features.terminal_env import get_terminal_env_filter

    flt = get_terminal_env_filter()
    secret_fields = [n for n, f in Settings.model_fields.items() if f.annotation is SecretStr]
    assert "system_psswrd" in secret_fields
    for name in secret_fields:
        assert flt.is_secret(name.upper()), name


def test_sudo_password_decision_uses_same_tokens_as_classifier():
    """SEC-SKILL-P16A-006: parola kararı ile tehlike kararı aynı token listesinden."""
    from backend.features import terminal

    for cmd in ["echo a# ; sudo id", "whoami;sudo id", "sudo id"]:
        assert "sudo" in terminal._sudo_split(cmd), cmd
        assert terminal.is_dangerous(cmd) is True, cmd
        assert terminal.mentions_sudo(cmd) is True, cmd
