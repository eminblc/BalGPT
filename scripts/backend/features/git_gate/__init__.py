"""git.example.invalid erişimini aç/kapat paketi (GITGATE-4) — facade.

Alt modüller:
  proxy_client — Gitea'ya reverse-proxy için paylaşımlı httpx.AsyncClient
  ssh_tunnel   — SSHTunnelProvider Protocol + NgrokSSHTunnelProvider
  service      — GitGateService (durum makinesi) + get_git_gate_service()
"""
from .proxy_client import get_proxy_client, lifecycle_shutdown
from .service import GitGateService, get_git_gate_service
from .ssh_tunnel import NgrokSSHTunnelProvider, SSHTunnelProvider

__all__ = [
    "get_proxy_client",
    "lifecycle_shutdown",
    "GitGateService",
    "get_git_gate_service",
    "NgrokSSHTunnelProvider",
    "SSHTunnelProvider",
]
