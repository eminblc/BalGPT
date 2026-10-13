"""EXEC-NET-RESILIENCE-1 — Bağlantı yoklaması adaptörü (`ConnectivityProbe` portu).

İki ucuz yoklama, ikisi de geçmeli:

  * **Bridge** — `GET <CLAUDE_BRIDGE_URL>/health` (kimlik istemeyen sağlık ucu);
  * **Dış dünya** — `api.anthropic.com:443`'e TCP + TLS el sıkışması. HTTP isteği
    atılmaz, kimlik/anahtar gönderilmez; yalnız "Claude'a giden yol açık mı?"
    sorusunu yanıtlar. Olayda (2026-10-13) Bridge ayaktaydı, kopan internetti —
    yalnız Bridge'i yoklamak yeterli olmazdı.

Yoklama hiçbir zaman istisna fırlatmaz; her hata "bağlantı yok" sonucudur.
"""
from __future__ import annotations

import asyncio
import logging
import ssl

import httpx

from ._fault_wait import ProbeResult

logger = logging.getLogger(__name__)

#: Claude Code CLI'nin konuştuğu uç — yalnız el sıkışması yapılır.
UPSTREAM_HOST = "api.anthropic.com"
UPSTREAM_PORT = 443

_PROBE_TIMEOUT_SECONDS = 10.0


class BridgeAndUpstreamProbe:
    """Bridge sağlık ucu + dış dünyaya TLS el sıkışması."""

    def __init__(
        self,
        bridge_url: str,
        *,
        upstream_host: str = UPSTREAM_HOST,
        upstream_port: int = UPSTREAM_PORT,
        timeout: float = _PROBE_TIMEOUT_SECONDS,
    ) -> None:
        self._bridge_url = bridge_url.rstrip("/")
        self._host = upstream_host
        self._port = upstream_port
        self._timeout = timeout

    async def check(self) -> ProbeResult:
        bridge = await self._check_bridge()
        if not bridge.ok:
            return bridge
        return await self._check_upstream()

    async def _check_bridge(self) -> ProbeResult:
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.get(f"{self._bridge_url}/health")
        except Exception as exc:  # noqa: BLE001
            return ProbeResult(False, f"Bridge sağlık ucu yanıt vermiyor: {type(exc).__name__}")
        if response.status_code != 200:
            return ProbeResult(False, f"Bridge sağlık ucu HTTP {response.status_code}")
        return ProbeResult(True, "Bridge ayakta")

    async def _check_upstream(self) -> ProbeResult:
        writer = None
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    self._host, self._port,
                    ssl=ssl.create_default_context(), server_hostname=self._host,
                ),
                timeout=self._timeout,
            )
        except Exception as exc:  # noqa: BLE001 — DNS, bağlantı, TLS, zaman aşımı
            return ProbeResult(False, f"{self._host} erişilemiyor: {type(exc).__name__}")
        finally:
            if writer is not None:
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
                except Exception:  # noqa: BLE001 — kapanış hatası sonucu değiştirmez
                    logger.debug("Bağlantı yoklaması: soket kapanışı beklenmedi")
        return ProbeResult(True, "bağlantı var")


def build_connectivity_probe(settings: object) -> BridgeAndUpstreamProbe:
    """Ayarlardan varsayılan yoklamayı kur (runner'ın kompozisyon noktası)."""
    return BridgeAndUpstreamProbe(str(getattr(settings, "claude_bridge_url", "")))
