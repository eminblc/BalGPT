"""SEC-SKILL-P16A-011/012 — /internal/desktop sudo_exec ve run root yetkisi.

Regresyonlar:
  - A'nın açtığı masaüstü TOTP penceresi B'nin sudo_exec'ini geçirmemeli.
  - Onay eylem + tam argv + çağırana bağlı ve tek kullanımlık olmalı.
  - whitelist=['apt'] iken run ile paket kurulumu reddedilmeli (sink kontrolü).
  - Virgüllü SUDO_CMD_WHITELIST açılışı düşürmemeli.
"""
from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.desktop.desktop_privileged import (
    CommandWhitelistPolicy,
    SudoCommandNotAllowed,
    ensure_sudo_allowed,
)
from backend.features.desktop.privileged_approval import (
    OpenOutcome,
    PrivilegedApprovalRegistry,
    PrivilegedRequest,
)
from backend.routers._desktop_privileged_gate import (
    ApproveResult,
    DesktopPrivilegedGate,
    build_privileged_request,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def _verifier(valid: bool = True, lockout: int | None = None) -> MagicMock:
    v = MagicMock()
    v.try_unlock = AsyncMock(return_value=(valid, lockout))
    return v


def _gate(clock=None, verifier=None):
    registry = PrivilegedApprovalRegistry(clock or time.time)
    prompter = MagicMock()
    prompter.prompt = AsyncMock()
    return DesktopPrivilegedGate(registry, verifier or _verifier(), prompter), prompter


def _req(argv=("apt", "install", "-y", "scrot"), caller="sess-A", action="sudo_exec"):
    return PrivilegedRequest(action, tuple(argv), caller)


# ── Sink politikası ───────────────────────────────────────────────

@pytest.mark.parametrize("argv,allowed", [
    (["apt", "install", "x"], True),
    (["systemctl", "restart", "nginx"], True),
    (["systemctl", "restart", "nginx", "--now"], True),
    (["systemctl", "stop", "nginx"], False),
    (["/usr/bin/apt", "install"], False),
    (["aptitude"], False),
    (["bash", "-c", "apt install x"], False),
    ([], False),
    (["apt", ""], False),
    (["apt", "a\nb"], False),
])
def test_whitelist_matches_full_argv_prefix(argv, allowed):
    policy = CommandWhitelistPolicy(["apt", "systemctl restart nginx"])
    assert policy.allows(argv) is allowed


def test_empty_whitelist_is_unrestricted_but_rejects_malformed_argv():
    policy = CommandWhitelistPolicy([])
    assert policy.unrestricted
    assert policy.allows(["rm", "-rf", "/tmp/x"])
    assert not policy.allows([])
    assert not policy.allows("apt install")  # type: ignore[arg-type]


async def test_sudo_exec_sink_rejects_before_reading_password():
    from backend.config import settings
    from backend.features.desktop import desktop_system

    with patch.object(settings, "sudo_cmd_whitelist", ["apt"]), \
         patch("asyncio.create_subprocess_exec") as spawn:
        with pytest.raises(SudoCommandNotAllowed) as exc:
            await desktop_system.sudo_exec(["dpkg", "-i", "/tmp/x.deb"])
    spawn.assert_not_called()
    assert exc.value.allowed == ("apt",)


async def test_run_deb_rejected_when_whitelist_is_apt(tmp_path):
    """whitelist=['apt'] iken run ile .deb kurulumu (dpkg -i) reddedilmeli."""
    from backend.config import settings
    from backend.features.desktop import desktop_system

    deb = tmp_path / "pkg.deb"
    deb.write_bytes(b"x")
    with patch.object(settings, "sudo_cmd_whitelist", ["apt"]), \
         patch("asyncio.create_subprocess_exec") as spawn:
        with pytest.raises(SudoCommandNotAllowed):
            await desktop_system.run_installer(str(deb))
    spawn.assert_not_called()


async def test_sleep_policy_is_independent_of_desktop_whitelist():
    """Uyku akışı kendi politikasını taşır — SUDO_CMD_WHITELIST /sleep'i bozmaz."""
    from backend.config import settings
    from backend.features.system_sleep.privileged import SleepArgvPolicy, SudoExecRunner

    with patch.object(settings, "sudo_cmd_whitelist", ["apt"]):
        ensure_sudo_allowed(["systemctl", "suspend"], SleepArgvPolicy())
        with pytest.raises(SudoCommandNotAllowed):
            ensure_sudo_allowed(["systemctl", "poweroff"], SleepArgvPolicy())

    sink = AsyncMock(return_value=(0, ""))
    with patch("backend.features.desktop.desktop_system.sudo_exec", sink):
        await SudoExecRunner().run(["systemctl", "suspend"], timeout=5)
    assert isinstance(sink.await_args.kwargs["policy"], SleepArgvPolicy)


# ── Virgüllü ayar ─────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("apt,dpkg", ["apt", "dpkg"]),
    (" apt , systemctl restart nginx ,", ["apt", "systemctl restart nginx"]),
    ('["apt", "dpkg -i"]', ["apt", "dpkg -i"]),
    ("", []),
])
def test_comma_separated_whitelist_does_not_break_startup(monkeypatch, raw, expected):
    from backend.config import Settings

    monkeypatch.setenv("SUDO_CMD_WHITELIST", raw)
    assert Settings(_env_file=None).sudo_cmd_whitelist == expected


# ── Onay kayıt defteri ────────────────────────────────────────────

def test_approval_is_single_use_and_bound_to_argv_and_caller():
    registry = PrivilegedApprovalRegistry()
    a = _req()
    assert registry.open(a) is OpenOutcome.CREATED
    assert registry.approve_pending() == a

    assert not registry.consume_if_approved(_req(caller="sess-B"))
    assert not registry.consume_if_approved(_req(argv=("apt", "install", "-y", "evil")))
    assert not registry.consume_if_approved(_req(action="run"))
    assert registry.consume_if_approved(a)
    assert not registry.consume_if_approved(a)  # tek kullanım


def test_second_request_cannot_replace_pending_one():
    registry = PrivilegedApprovalRegistry()
    a, b = _req(), _req(argv=("rm", "-rf", "/"), caller="sess-B")
    assert registry.open(a) is OpenOutcome.CREATED
    assert registry.open(a) is OpenOutcome.ALREADY_PENDING
    assert registry.open(b) is OpenOutcome.BUSY
    assert registry.approve_pending() == a


def test_pending_and_approval_expire():
    clock = _Clock()
    registry = PrivilegedApprovalRegistry(clock, pending_ttl=60, approved_ttl=30)
    a = _req()
    registry.open(a)
    clock.now += 61
    assert registry.approve_pending() is None
    registry.open(a)
    registry.approve_pending()
    clock.now += 31
    assert not registry.consume_if_approved(a)


# ── Kapı ──────────────────────────────────────────────────────────

async def test_gate_prompts_owner_once_and_runs_only_after_approval():
    gate, prompter = _gate()
    a = _req()

    first = await gate.enforce(a, "tr")
    assert first["requires_totp"] and first["ok"] is False
    again = await gate.enforce(a, "tr")
    assert again["requires_totp"]
    prompter.prompt.assert_awaited_once()
    assert prompter.prompt.await_args.args[0] == a

    outcome = await gate.approve_with_code("123456")
    assert outcome.result is ApproveResult.APPROVED and outcome.request == a
    assert await gate.enforce(a, "tr") is None
    # Onay tüketildi — aynı istek yeniden onay ister.
    assert (await gate.enforce(a, "tr"))["requires_totp"]


async def test_other_caller_cannot_use_approval():
    gate, _ = _gate()
    await gate.enforce(_req(), "tr")
    await gate.approve_with_code("123456")
    resp = await gate.enforce(_req(caller="sess-B"), "tr")
    assert resp is not None and resp["requires_totp"]


async def test_invalid_code_keeps_pending_lockout_cancels_it():
    gate, _ = _gate(verifier=_verifier(valid=False))
    await gate.enforce(_req(), "tr")
    assert (await gate.approve_with_code("000000")).result is ApproveResult.INVALID

    gate._verifier = _verifier(valid=False, lockout=900)
    outcome = await gate.approve_with_code("000000")
    assert outcome.result is ApproveResult.LOCKOUT and outcome.lockout_minutes == 15
    assert (await gate.approve_with_code("123456")).result is ApproveResult.NONE_PENDING


async def test_no_pending_does_not_consume_code():
    verifier = _verifier()
    gate, _ = _gate(verifier=verifier)
    assert (await gate.approve_with_code("123456")).result is ApproveResult.NONE_PENDING
    verifier.try_unlock.assert_not_awaited()


async def test_prompt_failure_leaves_nothing_pending():
    gate, prompter = _gate()
    prompter.prompt.side_effect = RuntimeError("telegram down")
    resp = await gate.enforce(_req(), "tr")
    assert resp["requires_totp"]
    assert gate.cancel() is None


async def test_run_request_is_bound_to_file_content(tmp_path):
    f = tmp_path / "setup.deb"
    f.write_bytes(b"v1")
    r1 = await build_privileged_request("run", sudo_cmd=None, target=str(f), session_id="s")
    f.write_bytes(b"v2")
    r2 = await build_privileged_request("run", sudo_cmd=None, target=str(f), session_id="s")
    assert r1.fingerprint != r2.fingerprint
    assert await build_privileged_request("run", sudo_cmd=None, target=str(tmp_path / "x"), session_id="s") is None


# ── Endpoint ──────────────────────────────────────────────────────

def _local_request():
    req = MagicMock()
    req.scope = {}
    req.client.host = "127.0.0.1"
    return req


async def test_open_desktop_window_does_not_pass_privileged_action():
    """A'nın açtığı 900 sn pencere B'nin sudo_exec'ini geçirmemeli."""
    from backend.config import settings
    from backend.routers import desktop_router
    from backend.routers._desktop_totp_gate import get_desktop_totp_gate

    window = get_desktop_totp_gate()
    window._unlock_until = time.time() + 3600
    gate, prompter = _gate()
    sink = AsyncMock(return_value=(0, "root"))
    try:
        with patch("backend.routers.desktop_router.is_localhost", return_value=True), \
             patch.object(settings, "desktop_enabled", True), \
             patch.object(settings, "sudo_cmd_whitelist", []), \
             patch("backend.routers.desktop_router.get_desktop_privileged_gate", return_value=gate), \
             patch("backend.features.desktop.sudo_exec", sink):
            resp = await desktop_router.desktop_action(
                desktop_router.DesktopRequest(
                    action="sudo_exec", sudo_cmd=["id"], session_id="executor-B",
                ),
                _local_request(),
            )
            assert resp["requires_totp"] is True
            sink.assert_not_awaited()
            prompter.prompt.assert_awaited_once()

            await gate.approve_with_code("123456")
            resp = await desktop_router.desktop_action(
                desktop_router.DesktopRequest(
                    action="sudo_exec", sudo_cmd=["id"], session_id="executor-B",
                ),
                _local_request(),
            )
            assert resp["ok"] is True
            sink.assert_awaited_once()
    finally:
        window.reset()


async def test_disallowed_sudo_exec_does_not_bother_owner():
    from backend.config import settings
    from backend.routers import desktop_router

    gate, prompter = _gate()
    with patch("backend.routers.desktop_router.is_localhost", return_value=True), \
         patch.object(settings, "desktop_enabled", True), \
         patch.object(settings, "sudo_cmd_whitelist", ["apt"]), \
         patch("backend.routers.desktop_router.get_desktop_privileged_gate", return_value=gate):
        resp = await desktop_router.desktop_action(
            desktop_router.DesktopRequest(action="sudo_exec", sudo_cmd=["bash", "-c", "id"]),
            _local_request(),
        )
    assert resp["ok"] is False and "bash -c id" in resp["message"]
    prompter.prompt.assert_not_awaited()


async def test_approved_run_deb_still_rejected_by_sink(tmp_path):
    """Sahip onaylasa bile whitelist=['apt'] iken run ile .deb kurulmaz."""
    from backend.config import settings
    from backend.routers import desktop_router

    deb = tmp_path / "pkg.deb"
    deb.write_bytes(b"x")
    gate, _ = _gate()
    body = desktop_router.DesktopRequest(action="run", target=str(deb), session_id="s")
    with patch("backend.routers.desktop_router.is_localhost", return_value=True), \
         patch.object(settings, "desktop_enabled", True), \
         patch.object(settings, "sudo_cmd_whitelist", ["apt"]), \
         patch("backend.routers.desktop_router.get_desktop_privileged_gate", return_value=gate), \
         patch("backend.routers.desktop_router._get_active_window", AsyncMock(return_value="")), \
         patch("asyncio.create_subprocess_exec") as spawn:
        assert (await desktop_router.desktop_action(body, _local_request()))["requires_totp"]
        await gate.approve_with_code("123456")
        resp = await desktop_router.desktop_action(body, _local_request())
    assert resp["ok"] is False and "dpkg -i" in resp["message"]
    spawn.assert_not_called()


async def test_batch_refuses_privileged_actions():
    from backend.config import settings
    from backend.routers import desktop_router

    body = desktop_router.DesktopBatchRequest(actions=[
        desktop_router.DesktopRequest(action="get_windows"),
        desktop_router.DesktopRequest(action="sudo_exec", sudo_cmd=["id"]),
    ])
    with patch("backend.routers.desktop_router.is_localhost", return_value=True), \
         patch.object(settings, "desktop_enabled", True), \
         patch("backend.routers.desktop_router.enforce_totp", AsyncMock(return_value=None)) as window, \
         patch("backend.features.desktop.sudo_exec", AsyncMock()) as sink:
        resp = await desktop_router.desktop_batch(body, _local_request())
    assert resp["ok"] is False and "sudo_exec" in resp["message"]
    window.assert_not_awaited()
    sink.assert_not_awaited()


# ── Messenger onay akışı ──────────────────────────────────────────

class _Session(dict):
    def clear_desktop_privileged_totp(self):
        self["awaiting_desktop_privileged_totp"] = False


class _NoLock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _session_mgr():
    mgr = MagicMock()
    mgr.lock.return_value = _NoLock()
    return mgr


@pytest.mark.parametrize("text,valid,expected_key,flag_after", [
    ("123456", True, "auth.desktop_privileged.ok", False),
    ("000000", False, "auth.desktop_privileged.invalid", True),
    ("/cancel", True, "auth.desktop_privileged.denied", False),
])
async def test_owner_auth_flow(text, valid, expected_key, flag_after):
    from backend.routers import _desktop_privileged_auth as mod

    gate, _ = _gate(verifier=_verifier(valid=valid))
    await gate.enforce(_req(), "tr")
    session = _Session(awaiting_desktop_privileged_totp=True, lang="tr")
    messenger = MagicMock()
    messenger.send_text = AsyncMock()
    with patch.object(mod, "get_desktop_privileged_gate", return_value=gate), \
         patch.object(mod, "get_session_mgr", return_value=_session_mgr()), \
         patch.object(mod, "log_inbound"), patch.object(mod, "log_outbound"), \
         patch.object(mod, "t", side_effect=lambda key, lang, **kw: key):
        await mod.handle_desktop_privileged_totp_auth(
            "owner", text, "text", "m1", session, messenger,
        )
    messenger.send_text.assert_awaited_once_with("owner", expected_key)
    assert session["awaiting_desktop_privileged_totp"] is flag_after
    approved = await gate.enforce(_req(), "tr") is None
    assert approved is (expected_key == "auth.desktop_privileged.ok")
