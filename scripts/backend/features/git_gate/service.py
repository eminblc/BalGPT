"""GitGateService — git.example.invalid erişimini aç/kapat yaşam döngüsü (SRP).

İki bağımsız parça birlikte açılıp kapanır:
  1. HTTP kapısı — `guards/runtime_state.py` bayrağı; `routers/git_gate_proxy_router.py`
     bu bayrak kapalıyken 503 döner, açıkken Gitea'ya (`GITEA_LOCAL_URL`) proxy'ler.
  2. SSH tüneli — `SSHTunnelProvider` (DIP) aracılığıyla dinamik ngrok TCP tüneli.

Fail-closed: servis restart'ında ikisi de kapalı başlar (bkz. runtime_state
başlangıç değeri + ngrok tüneli zaten process'ler arası kalıcı değil).
Zaman pencereli otomatik kapanış YOK — kullanıcı kararı (GITGATE-USER-3).
"""
from __future__ import annotations

from .ssh_tunnel import NgrokSSHTunnelProvider, SSHTunnelProvider
from ...guards.runtime_state import is_git_gate_open, set_git_gate_open


class GitGateService:
    """Git gate durum makinesi — DIP: somut `NgrokSSHTunnelProvider`'ı değil
    `SSHTunnelProvider` Protocol'ünü bilir (constructor injection)."""

    def __init__(self, ssh_provider: SSHTunnelProvider) -> None:
        self._ssh_provider = ssh_provider
        self._ssh_url: str | None = None

    async def open(self) -> dict:
        """Kapıyı açar: HTTP proxy'yi aktive eder + SSH tünelini kurar.

        Returns:
            {"http_open": True, "ssh_url": "tcp://..." | None}
        """
        set_git_gate_open(True)
        self._ssh_url = await self._ssh_provider.open()
        return {"http_open": True, "ssh_url": self._ssh_url}

    async def close(self) -> None:
        """Kapıyı kapatır: HTTP proxy 503'e döner + SSH tüneli silinir."""
        set_git_gate_open(False)
        await self._ssh_provider.close()
        self._ssh_url = None

    def status(self) -> dict:
        """Mevcut durumu döndürür (network çağrısı yapmaz)."""
        return {"http_open": is_git_gate_open(), "ssh_url": self._ssh_url}


def build_git_gate_service() -> GitGateService:
    """Factory — DIP: çağıranlar somut `NgrokSSHTunnelProvider`'ı import etmez."""
    from ...config import settings

    return GitGateService(NgrokSSHTunnelProvider(settings.ngrok_local_api, settings.gitea_ssh_port))


_service: GitGateService | None = None


def get_git_gate_service() -> GitGateService:
    """Modül düzeyinde singleton — komutlar ve router bu fonksiyonla erişir."""
    global _service
    if _service is None:
        _service = build_git_gate_service()
    return _service
