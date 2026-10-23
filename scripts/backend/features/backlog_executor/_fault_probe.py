"""EXEC-NET-RESILIENCE-1 — Bağlantı yoklaması adaptörü (`ConnectivityProbe` portu).

İki ucuz yoklama, ikisi de geçmeli:

  * **Bridge** — `GET <CLAUDE_BRIDGE_URL>/health` (kimlik istemeyen sağlık ucu);
  * **Dış dünya** — koşunun kodlama motorunun konuştuğu uca TCP (+ TLS) el sıkışması.
    HTTP isteği atılmaz, kimlik/anahtar gönderilmez; yalnız "motora giden yol açık mı?"
    sorusunu yanıtlar. Olayda (2026-10-13) Bridge ayaktaydı, kopan internetti —
    yalnız Bridge'i yoklamak yeterli olmazdı.

Hedef (EXEC-ENGINE-PROBE-1) motor tanımından gelir (`EngineDescriptor.probe_target`,
`engines/probe_targets.py`) ve her yoklamada yeniden sorulur — yedek motora geçen
koşu yeni motorun ucunu yoklar. Hedef verilmezse varsayılan `api.anthropic.com:443`
(Claude Code); motor hedef bildirmiyorsa (`None`) yalnız Bridge yoklanır.

Yoklama hiçbir zaman istisna fırlatmaz; her hata "bağlantı yok" sonucudur.
"""
from __future__ import annotations

import asyncio
import logging
import ssl
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

import httpx

from ._fault_wait import ProbeResult

logger = logging.getLogger(__name__)

#: Claude Code CLI'nin konuştuğu uç — yalnız el sıkışması yapılır (varsayılan hedef).
UPSTREAM_HOST = "api.anthropic.com"
UPSTREAM_PORT = 443

_PROBE_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class UpstreamEndpoint:
    """Yoklanan dış uç: TCP bağlantısı, `tls` ise üstüne TLS el sıkışması."""

    host: str
    port: int = 443
    tls: bool = True


DEFAULT_UPSTREAM = UpstreamEndpoint(UPSTREAM_HOST, UPSTREAM_PORT)

#: Her yoklamada sorulan hedef kaynağı; `None` → dış uç yoklanmaz (yalnız Bridge).
UpstreamSource = Callable[[], Optional[UpstreamEndpoint]]
#: `asyncio.open_connection` imzası — testte sahtesi verilir (ağ kullanılmaz).
Connector = Callable[..., Awaitable[tuple]]


class BridgeAndUpstreamProbe:
    """Bridge sağlık ucu + motorun dış ucuna el sıkışması."""

    def __init__(
        self,
        bridge_url: str,
        *,
        upstream: UpstreamSource | None = None,
        timeout: float = _PROBE_TIMEOUT_SECONDS,
        connect: Connector | None = None,
    ) -> None:
        self._bridge_url = bridge_url.rstrip("/")
        self._upstream = upstream or (lambda: DEFAULT_UPSTREAM)
        self._timeout = timeout
        self._connect = connect

    async def check(self) -> ProbeResult:
        bridge = await self._check_bridge()
        if not bridge.ok:
            return bridge
        endpoint = self._upstream()
        if endpoint is None:
            return bridge
        return await self._check_upstream(endpoint)

    async def _check_bridge(self) -> ProbeResult:
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.get(f"{self._bridge_url}/health")
        except Exception as exc:  # noqa: BLE001
            return ProbeResult(False, f"Bridge sağlık ucu yanıt vermiyor: {type(exc).__name__}")
        if response.status_code != 200:
            return ProbeResult(False, f"Bridge sağlık ucu HTTP {response.status_code}")
        return ProbeResult(True, "Bridge ayakta")

    async def _check_upstream(self, endpoint: UpstreamEndpoint) -> ProbeResult:
        # Bağlayıcı çağrı anında çözülür: testler modüldeki `asyncio.open_connection`'ı yamar.
        connect = self._connect or asyncio.open_connection
        tls = (
            {"ssl": ssl.create_default_context(), "server_hostname": endpoint.host}
            if endpoint.tls else {}
        )
        writer = None
        try:
            _reader, writer = await asyncio.wait_for(
                connect(endpoint.host, endpoint.port, **tls),
                timeout=self._timeout,
            )
        except Exception as exc:  # noqa: BLE001 — DNS, bağlantı, TLS, zaman aşımı
            return ProbeResult(False, f"{endpoint.host} erişilemiyor: {type(exc).__name__}")
        finally:
            if writer is not None:
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
                except Exception:  # noqa: BLE001 — kapanış hatası sonucu değiştirmez
                    logger.debug("Bağlantı yoklaması: soket kapanışı beklenmedi")
        return ProbeResult(True, "bağlantı var")


def build_connectivity_probe(
    settings: object, upstream: UpstreamSource | None = None,
) -> BridgeAndUpstreamProbe:
    """Ayarlardan yoklamayı kur (runner'ın kompozisyon noktası).

    `upstream` koşunun motorundan hedefi verir; verilmezse varsayılan (Claude) uç.
    """
    return BridgeAndUpstreamProbe(str(getattr(settings, "claude_bridge_url", "")), upstream=upstream)
