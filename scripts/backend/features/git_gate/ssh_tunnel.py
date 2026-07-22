"""SSH tüneli sağlayıcısı — DIP: `GitGateService` somut sağlayıcıyı değil
`SSHTunnelProvider` Protocol'ünü bilir (test'te kolayca mock'lanır).

`NgrokSSHTunnelProvider`, ngrok'un yerel REST API'sini (`:4040`) kullanır —
ana webhook tüneli (`personal-agent`, `pyngrok` ile yönetilir) aynı ngrok
agent process'inde ikinci bir isimli tünel olarak açılır/kapanır; process
restart gerekmez, `personal-agent` tüneline dokunulmaz (bkz. memory:
"Ngrok Gitea SSH Tüneli").
"""
from __future__ import annotations

import logging
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)

_TUNNEL_NAME = "gitea-ssh"


class SSHTunnelProvider(Protocol):
    """SSH erişimi için dinamik tünel aç/kapat soyutlaması."""

    async def open(self) -> str | None:
        """Tüneli açar; public adresi (`tcp://host:port`) döndürür. Başarısızsa None."""
        ...

    async def close(self) -> None:
        """Tüneli kapatır. Zaten kapalıysa no-op."""
        ...


class NgrokSSHTunnelProvider:
    """ngrok yerel API'si (`NGROK_LOCAL_API`) ile `gitea-ssh` adlı TCP tünelini yönetir."""

    def __init__(self, ngrok_local_api: str, ssh_port: int) -> None:
        self._api = ngrok_local_api.rstrip("/")
        self._port = ssh_port

    async def open(self) -> str | None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                resp = await client.post(
                    f"{self._api}/api/tunnels",
                    json={"name": _TUNNEL_NAME, "addr": str(self._port), "proto": "tcp"},
                )
                resp.raise_for_status()
                public_url: str = resp.json()["public_url"]
                logger.info("gitea-ssh tüneli açıldı: %s", public_url)
                return public_url
            except Exception as exc:
                logger.error("gitea-ssh tüneli açılamadı: %s", exc)
                return None

    async def close(self) -> None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                resp = await client.delete(f"{self._api}/api/tunnels/{_TUNNEL_NAME}")
                if resp.status_code not in (204, 404):
                    resp.raise_for_status()
                logger.info("gitea-ssh tüneli kapatıldı.")
            except Exception as exc:
                logger.warning("gitea-ssh tüneli kapatma hatası: %s", exc)
