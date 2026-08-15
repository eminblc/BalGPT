"""Bridge yeniden başlatma stratejileri — çalışma ortamına göre (BUG-BR-9).

Sorumluluk (SRP): Bridge servisinin *nasıl* yeniden başlatılacağını bilmek.
`BridgeMonitor` yalnızca *ne zaman* restart gerektiğine karar verir; komutun
kendisi buradaki stratejilerde kapsüllenmiştir.

BUG-BR-9 öncesinde `bridge_monitor.restart_bridge_service()` koşulsuz olarak
`sudo -n systemctl restart personal-agent-bridge.service` çalıştırıyordu. Docker
ve PM2 kurulumlarında `systemctl` (ve çoğu zaman `sudo`) bulunmadığı için
otomatik restart her denemede başarısız oluyor, health-check yalnızca
"restart başarısız" bildirimi üretebiliyordu. Artık ortam `detect_runtime()` ile
tespit edilip uygun strateji seçiliyor — `/restart` komutunun (`restart_cmd.py`)
zaten uyguladığı davranışın Bridge'e özel karşılığı.

OCP: Yeni bir çalışma ortamı desteklemek = yeni bir sınıf + `_REGISTRY` girdisi;
mevcut sınıflara veya bir if/elif zincirine dokunulmaz.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from ..constants import BRIDGE_RESTART_TIMEOUT_SEC
from ..guards.commands._runtime import detect_runtime
from ..i18n import t as _t

logger = logging.getLogger(__name__)

# Ortam başına Bridge servis/uygulama adları — tek kaynak.
SYSTEMD_BRIDGE_SERVICE = "personal-agent-bridge.service"
PM2_BRIDGE_APP = "99-bridge"          # ecosystem.config.js içindeki app adı


class BridgeRestarter(Protocol):
    """Bridge'i yeniden başlatan strateji arayüzü (DIP)."""

    async def restart(self) -> tuple[bool, str]:
        """(başarı, owner'a gösterilecek yerelleştirilmiş mesaj) döner."""
        ...


class _SubprocessBridgeRestarter:
    """Harici komut çalıştırarak restart eden stratejiler için ortak taban."""

    _cmd: tuple[str, ...] = ()

    async def restart(self) -> tuple[bool, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr_b = await asyncio.wait_for(
                    proc.communicate(), timeout=BRIDGE_RESTART_TIMEOUT_SEC
                )
            except asyncio.TimeoutError:
                proc.kill()
                return False, _t("bridge_monitor.restart_timeout", "tr")
            if proc.returncode == 0:
                return True, _t("bridge_monitor.restart_success", "tr")
            detail = stderr_b.decode(errors="replace").strip()[:200] or "—"
            return False, _t("bridge_monitor.restart_failed", "tr", detail=detail)
        except Exception as exc:
            return False, _t("bridge_monitor.restart_error", "tr", error=exc)


class SystemdBridgeRestarter(_SubprocessBridgeRestarter):
    """systemd (Linux native) — `sudo -n systemctl restart <bridge unit>`."""

    _cmd = ("sudo", "-n", "systemctl", "restart", SYSTEMD_BRIDGE_SERVICE)


class Pm2BridgeRestarter(_SubprocessBridgeRestarter):
    """PM2 — `pm2 restart 99-bridge`; yalnızca Bridge app'ine dokunur."""

    _cmd = ("pm2", "restart", PM2_BRIDGE_APP)


class DockerBridgeRestarter:
    """Docker — container içinde `docker` CLI yok; Bridge kendi kendini sonlandırır.

    Bridge'in `POST /restart` ucu (`server.js`) `process.exit(0)` çağırır;
    compose'daki `restart: unless-stopped` politikası container'ı tekrar ayağa
    kaldırır. `restart_cmd.py::_restart_docker` ile aynı mekanizma.

    Sınır: Bridge süreci tamamen ölmüşse bu HTTP çağrısı da başarısız olur —
    o senaryoda zaten Docker'ın restart politikası devrededir; bu strateji
    "süreç ayakta ama takılmış" durumunu kurtarmak içindir.
    """

    async def restart(self) -> tuple[bool, str]:
        import httpx

        from ..config import settings

        try:
            headers = {"X-Api-Key": settings.api_key.get_secret_value()}
            async with httpx.AsyncClient(timeout=BRIDGE_RESTART_TIMEOUT_SEC) as client:
                resp = await client.post(
                    f"{settings.claude_bridge_url}/restart", headers=headers
                )
            if resp.status_code >= 400:
                return False, _t(
                    "bridge_monitor.restart_failed", "tr", detail=f"HTTP {resp.status_code}"
                )
            return True, _t("bridge_monitor.restart_success", "tr")
        except Exception as exc:
            return False, _t("bridge_monitor.restart_error", "tr", error=exc)


class UnknownRuntimeBridgeRestarter:
    """Ortam tespit edilemedi — körlemesine komut denenmez, owner bilgilendirilir."""

    def __init__(self, runtime: str = "unknown") -> None:
        self._runtime = runtime

    async def restart(self) -> tuple[bool, str]:
        logger.warning(
            "Bridge otomatik restart atlandı — bilinmeyen çalışma ortamı: %s", self._runtime
        )
        return False, _t("bridge_monitor.restart_unknown_runtime", "tr", runtime=self._runtime)


_REGISTRY: dict[str, type] = {
    "systemd": SystemdBridgeRestarter,
    "docker": DockerBridgeRestarter,
    "pm2": Pm2BridgeRestarter,
}


def get_bridge_restarter(runtime: str | None = None) -> BridgeRestarter:
    """Çalışma ortamına uygun `BridgeRestarter` üretir (Factory + DIP).

    Args:
        runtime: Ortam adı; verilmezse `detect_runtime()` ile tespit edilir.
    """
    resolved = runtime or detect_runtime()
    restarter_cls = _REGISTRY.get(resolved)
    if restarter_cls is None:
        return UnknownRuntimeBridgeRestarter(resolved)
    return restarter_cls()
