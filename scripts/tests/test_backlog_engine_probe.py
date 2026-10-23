"""EXEC-ENGINE-PROBE-1 — bağlantı beklemesinin yoklama hedefi motora özgü.

Ağ kullanılmaz: dış uç bağlayıcısı (`connect`) sahte, Bridge sağlık ucu sahte
`httpx.AsyncClient` ile taklit edilir.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.backlog_executor import _fault_probe
from backend.features.backlog_executor._fault_probe import (
    DEFAULT_UPSTREAM,
    BridgeAndUpstreamProbe,
    UpstreamEndpoint,
    build_connectivity_probe,
)
from backend.features.backlog_executor.engines import (
    DEFAULT_ENGINE_ID,
    CurrentEngineUpstream,
    EngineDispatcher,
    EngineSelection,
    SettingsUrlTarget,
    TlsHostTarget,
    get_engine_catalog,
)
from backend.features.backlog_executor.engines.catalog import EngineDescriptor

_SETTINGS = SimpleNamespace(ollama_base_url="http://localhost:11434")


# ── Katalog: her motor kendi hedefini bildirir ────────────────────────────────

EXPECTED = {
    "claude-code": UpstreamEndpoint("api.anthropic.com", 443, tls=True),
    "codex": UpstreamEndpoint("api.openai.com", 443, tls=True),
    "gemini": UpstreamEndpoint("generativelanguage.googleapis.com", 443, tls=True),
    "cursor-agent": UpstreamEndpoint("api2.cursor.sh", 443, tls=True),
    "antigravity": UpstreamEndpoint("cloudcode-pa.googleapis.com", 443, tls=True),
    "aider-ollama": UpstreamEndpoint("localhost", 11434, tls=False),
    "opencode-ollama": UpstreamEndpoint("localhost", 11434, tls=False),
}


def test_every_builtin_engine_declares_its_probe_target():
    catalog = get_engine_catalog()
    assert set(catalog.ids()) == set(EXPECTED)
    for descriptor in catalog.descriptors():
        assert descriptor.probe_target is not None, descriptor.engine_id
        assert descriptor.probe_endpoint(_SETTINGS) == EXPECTED[descriptor.engine_id]


def test_default_engine_probes_the_same_upstream_as_before():
    descriptor = get_engine_catalog().require(DEFAULT_ENGINE_ID)
    assert descriptor.probe_endpoint(_SETTINGS) == DEFAULT_UPSTREAM
    assert DEFAULT_UPSTREAM == UpstreamEndpoint("api.anthropic.com", 443, tls=True)


def test_engine_without_target_probes_only_the_bridge():
    bare = EngineDescriptor(engine_id="x-1", label="X", transport="bridge_cli")
    assert bare.probe_endpoint(_SETTINGS) is None


# ── Hedef türleri ────────────────────────────────────────────────────────────

def test_tls_host_target_is_fixed():
    assert TlsHostTarget("api.example.test").endpoint(object()) == UpstreamEndpoint("api.example.test", 443, True)
    assert TlsHostTarget("h.test", 8443).endpoint(object()) == UpstreamEndpoint("h.test", 8443, True)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://10.0.0.5:11434", UpstreamEndpoint("10.0.0.5", 11434, tls=False)),
        ("https://ollama.example.test", UpstreamEndpoint("ollama.example.test", 443, tls=True)),
        ("http://ollama.local", UpstreamEndpoint("ollama.local", 80, tls=False)),
        ("", UpstreamEndpoint("localhost", 11434, tls=False)),           # boş → varsayılan
        ("   ", UpstreamEndpoint("localhost", 11434, tls=False)),
        ("localhost:11434", UpstreamEndpoint("localhost", 11434, tls=False)),  # şemasız → bozuk
        ("http://h.test:notaport", UpstreamEndpoint("localhost", 11434, tls=False)),
        (None, UpstreamEndpoint("localhost", 11434, tls=False)),
        (MagicMock(), UpstreamEndpoint("localhost", 11434, tls=False)),   # dize değil
    ],
)
def test_settings_url_target(value, expected):
    target = SettingsUrlTarget("ollama_base_url", "http://localhost:11434")
    assert target.endpoint(SimpleNamespace(ollama_base_url=value)) == expected


def test_settings_url_target_missing_setting_falls_back_to_default():
    assert SettingsUrlTarget("nope", "http://localhost:11434").endpoint(object()) == UpstreamEndpoint(
        "localhost", 11434, tls=False,
    )


# ── Koşunun o anki motoru: yedek motora geçişte hedef de değişir ─────────────

def test_current_engine_upstream_follows_dispatcher_switch():
    catalog = get_engine_catalog()
    dispatcher = EngineDispatcher(EngineSelection(catalog.require("codex")), create_engine=MagicMock())
    upstream = CurrentEngineUpstream(lambda: dispatcher.current.descriptor, _SETTINGS)
    assert upstream() == EXPECTED["codex"]
    dispatcher.switch_to(EngineSelection(catalog.require(DEFAULT_ENGINE_ID)))
    assert upstream() == DEFAULT_UPSTREAM


# ── Yoklayıcı: hedefi her yoklamada sorar, bağlayıcı enjekte (ağ yok) ─────────

def _bridge_ok():
    client = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.get = AsyncMock(return_value=MagicMock(status_code=200))
    return client


def _connector(exc: Exception | None = None):
    writer = MagicMock()
    writer.wait_closed = AsyncMock()
    return AsyncMock(side_effect=exc) if exc else AsyncMock(return_value=(MagicMock(), writer))


async def _check(upstream, connect):
    with patch.object(_fault_probe.httpx, "AsyncClient", return_value=_bridge_ok()):
        return await BridgeAndUpstreamProbe("http://bridge.test", upstream=upstream, connect=connect).check()


async def test_tls_target_is_handshaken_with_sni():
    connect = _connector()
    result = await _check(lambda: EXPECTED["codex"], connect)
    assert result.ok
    args, kwargs = connect.await_args
    assert args == ("api.openai.com", 443)
    assert kwargs["server_hostname"] == "api.openai.com" and kwargs["ssl"] is not None


async def test_plain_tcp_target_has_no_tls():
    connect = _connector()
    result = await _check(lambda: EXPECTED["aider-ollama"], connect)
    assert result.ok
    args, kwargs = connect.await_args
    assert args == ("localhost", 11434) and kwargs == {}


async def test_unreachable_target_is_named_in_detail():
    result = await _check(lambda: EXPECTED["gemini"], _connector(OSError("unreachable")))
    assert not result.ok and "generativelanguage.googleapis.com erişilemiyor" in result.detail


async def test_no_target_checks_only_the_bridge():
    connect = _connector()
    result = await _check(lambda: None, connect)
    assert result.ok and result.detail == "Bridge ayakta"
    connect.assert_not_awaited()


async def test_target_is_asked_on_every_check():
    targets = iter([EXPECTED["codex"], EXPECTED[DEFAULT_ENGINE_ID]])
    connect = _connector()
    probe = BridgeAndUpstreamProbe("http://bridge.test", upstream=lambda: next(targets), connect=connect)
    with patch.object(_fault_probe.httpx, "AsyncClient", side_effect=lambda **_: _bridge_ok()):
        await probe.check()
        await probe.check()
    assert [c.args[0] for c in connect.await_args_list] == ["api.openai.com", "api.anthropic.com"]


async def test_builder_without_upstream_keeps_the_default_target():
    connect = _connector()
    probe = build_connectivity_probe(SimpleNamespace(claude_bridge_url="http://bridge.test"))
    with patch.object(_fault_probe.httpx, "AsyncClient", return_value=_bridge_ok()), \
         patch.object(_fault_probe.asyncio, "open_connection", new=connect):
        assert (await probe.check()).ok
    args, kwargs = connect.await_args
    assert args == ("api.anthropic.com", 443) and kwargs["server_hostname"] == "api.anthropic.com"
