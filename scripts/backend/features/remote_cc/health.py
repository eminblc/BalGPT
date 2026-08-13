"""RCC-DIAG-1 — "bir şey çökmüş mü?" sorusunun tek çağrılık cevabı.

Uzak makinedeki Claude Code, `/root-log`'un son 5 satırına bakmak yerine tek
bir senkron çağrıyla sistemin bütün sağlık göstergelerini alabilsin diye.
HTTP/scope katmanı `routers/remote_cc/_tools_diagnostics.py`'de (bağımlılık
yönü: Router → Features).

Tasarım — **prob kaydı (OCP)**: her gösterge kendi `HealthProbe` sınıfıdır
(`name`, `async collect()`). Yeni bir gösterge eklemek = yeni sınıf +
`registry.register(...)`; `HealthService` HİÇ değişmez. `_tools.py`'nin tool
registry'si ve `guards/commands/registry.py` ile birebir aynı desen.

Probların hepsi **eşzamanlı** (`asyncio.gather`) ve **prob başına zaman
aşımlı** çalışır: yavaş/asılı bir prob (ör. Bridge yanıt vermiyor) diğerlerini
bekletemez ve tüm çağrıyı düşüremez — o prob `{"error": "timeout"}` döner,
kalanlar normal sonuç verir. Hedef bütçe <2 sn; `_PROBE_TIMEOUT` ile
`_TOTAL_TIMEOUT` bunu garanti eder.

GÜVENLİK: bu modül **hiçbir sır döndürmez**. En riskli alan hata imzalarıdır
(error.log mesajından türetilir) — onlar `log_access.py::RemoteCcLogService.
summarize_errors()` üzerinden gelir ve orada `LogRedactor`'dan geçer, yani
maskeleme tek noktada uygulanır. Kapı/kilit probları yalnızca boolean ve
süre döndürür, token/sır/şifre okumaz. `systemctl`, `sudo` GEREKTİRMEZ:
`is-active` ve `show` sorgulama komutlarıdır (2026-08-13'te doğrulandı).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import time
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

logger = logging.getLogger(__name__)

# Süreç başlangıcı — modül ilk import edildiği an ≈ uvicorn süreç başlangıcı.
_PROCESS_START = time.time()

_PROBE_TIMEOUT = 1.5      # saniye — tek bir probun azami süresi
_TOTAL_TIMEOUT = 2.5      # saniye — tüm sağlık çağrısının tavanı

SERVICES = ("personal-agent.service", "personal-agent-bridge.service")


@runtime_checkable
class HealthProbe(Protocol):
    name: str

    async def collect(self) -> dict:
        """Göstergeyi topla; JSON'a çevrilebilir bir dict döndür."""
        ...


class HealthProbeRegistry:
    """Prob kaydı — `RemoteCcToolRegistry` ile aynı OCP/isinstance deseni."""

    def __init__(self) -> None:
        self._probes: list[HealthProbe] = []

    def register(self, probe: HealthProbe) -> None:
        if not isinstance(probe, HealthProbe):
            raise TypeError(
                f"Prob {getattr(probe, 'name', probe)!r} HealthProbe Protocol'ünü karşılamıyor "
                "(name: str + async collect() zorunlu)."
            )
        self._probes.append(probe)

    def all(self) -> list[HealthProbe]:
        return list(self._probes)


registry = HealthProbeRegistry()


# ══════════════════════════════════════════════════════════════════
# services — systemctl durumu (sudo GEREKMEZ)
# ══════════════════════════════════════════════════════════════════


class ServicesProbe:
    """`systemctl is-active` + son başlangıç zamanı + restart sayısı."""

    name = "services"

    async def collect(self) -> dict:
        results = await asyncio.gather(
            *(self._one(svc) for svc in SERVICES), return_exceptions=True,
        )
        out: dict = {}
        for svc, result in zip(SERVICES, results):
            out[svc] = (
                {"state": "unknown", "error": str(result)[:120]}
                if isinstance(result, BaseException) else result
            )
        out["all_active"] = all(
            isinstance(v, dict) and v.get("state") == "active"
            for k, v in out.items() if k in SERVICES
        )
        return out

    async def _one(self, service: str) -> dict:
        state = await self._run("systemctl", "is-active", service)
        props = await self._run(
            "systemctl", "show", service,
            "-p", "ActiveState", "-p", "SubState",
            "-p", "ActiveEnterTimestamp", "-p", "NRestarts",
        )
        parsed = dict(
            line.split("=", 1) for line in props.splitlines() if "=" in line
        )
        started = parsed.get("ActiveEnterTimestamp", "").strip()
        return {
            "state":          state.strip() or "unknown",
            "sub_state":      parsed.get("SubState", "").strip() or None,
            "started_at":     started or None,
            "uptime_seconds": self._uptime(started),
            "restarts":       int(parsed.get("NRestarts", "0").strip() or 0),
        }

    @staticmethod
    def _uptime(timestamp: str) -> int | None:
        """systemd'nin `Thu 2026-08-13 02:04:38 +03` biçimini saniyeye çevirir.

        İki tuzak, ikisi de gerçek çıktı üzerinde görüldü:
          * Gün adı yerel dile göre değişir (`Thu` / `Per`) — `%a` yerel
            locale'e bağlı olduğu için o alan parse edilmez, atılır.
          * systemd saat dilimini `+03` olarak (iki haneli) yazar; `%z` ise
            `+0300`/`+03:00` bekler — dakika kısmı yoksa tamamlanır.
        """
        if not timestamp:
            return None
        parts = timestamp.strip().split()
        if len(parts) < 3:                     # gün, tarih, saat en az
            return None
        _day, date_part, time_part = parts[0], parts[1], parts[2]
        offset = parts[3] if len(parts) > 3 else "+0000"
        if re.fullmatch(r"[+-]\d{2}", offset):
            offset += "00"
        try:
            parsed = datetime.strptime(
                f"{date_part} {time_part} {offset}", "%Y-%m-%d %H:%M:%S %z",
            )
        except ValueError:
            return None
        return max(0, int((datetime.now(timezone.utc) - parsed).total_seconds()))

    @staticmethod
    async def _run(*cmd: str) -> str:
        """Salt-okunur systemctl sorgusu; `shell=False` — kabuk enjeksiyonu yüzeyi yok."""
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=_PROBE_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            raise
        # `is-active` inactive/failed için sıfır-dışı döner — çıktı yine geçerli.
        return stdout.decode("utf-8", errors="replace")


registry.register(ServicesProbe())


# ══════════════════════════════════════════════════════════════════
# bridge — Claude Code Bridge canlı mı (localhost health-check)
# ══════════════════════════════════════════════════════════════════


class BridgeProbe:
    """`BridgeMonitor` ile aynı endpoint'e tek atışlık kontrol."""

    name = "bridge"

    async def collect(self) -> dict:
        import httpx

        from ...config import settings

        url = f"{settings.claude_bridge_url}/health"
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT) as client:
                response = await client.get(url)
            return {
                "alive":       response.status_code == 200,
                "status_code": response.status_code,
                "latency_ms":  round((time.perf_counter() - started) * 1000, 1),
            }
        except Exception as exc:  # noqa: BLE001 — her ağ hatası "ölü" demektir
            return {
                "alive": False,
                "error": type(exc).__name__,
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            }


registry.register(BridgeProbe())


# ══════════════════════════════════════════════════════════════════
# errors — error.log'da son 1 saat / 24 saat
# ══════════════════════════════════════════════════════════════════


class ErrorLogProbe:
    """Son 1 saat ve 24 saatteki ERROR sayısı + imzaya göre ilk 3 (maskelenmiş)."""

    name = "errors"

    async def collect(self) -> dict:
        from .log_access import get_remote_cc_log_service

        service = get_remote_cc_log_service()
        return await asyncio.to_thread(service.summarize_errors, "error")


registry.register(ErrorLogProbe())


# ══════════════════════════════════════════════════════════════════
# jobs — remote_cc job'ları + agent run'ları + zamanlanmış görevler
# ══════════════════════════════════════════════════════════════════


class JobsProbe:
    """Aktif/kuyruktaki iş sayıları ve son başarısız iş (zaman + kısa sebep)."""

    name = "jobs"

    async def collect(self) -> dict:
        remote_jobs, agent_runs, scheduled = await asyncio.gather(
            self._remote_cc_jobs(), self._agent_runs(), self._scheduled(),
            return_exceptions=True,
        )
        return {
            "remote_cc":  self._unwrap(remote_jobs),
            "agents":     self._unwrap(agent_runs),
            "scheduled":  self._unwrap(scheduled),
        }

    @staticmethod
    def _unwrap(value) -> dict:
        if isinstance(value, BaseException):
            return {"error": type(value).__name__}
        return value

    async def _remote_cc_jobs(self) -> dict:
        from ...store.repositories import remote_cc_job_repo

        jobs = await remote_cc_job_repo.remote_cc_job_list(limit=50)
        active = [j for j in jobs if j.get("status") in ("queued", "running")]
        failed = [j for j in jobs if j.get("status") == "failed"]
        return {
            "active": len(active),
            "last_failed": self._failure(
                failed[0] if failed else None,
                time_key="updated_at", reason_key="result",
            ),
        }

    async def _agent_runs(self) -> dict:
        from ...features.orchestrator.core import AgentLifecycleManager

        manager = AgentLifecycleManager()
        active = await manager.list_active_runs()
        recent = await manager.list_runs(limit=50)
        failed = [r for r in recent if r.get("status") == "failed"]
        return {
            "active": len(active),
            "last_failed": self._failure(
                failed[0] if failed else None,
                time_key="completed_at", reason_key="error_msg",
            ),
        }

    async def _scheduled(self) -> dict:
        from ...features import scheduler

        tasks = await scheduler.list_active_tasks()
        return {"active": len(tasks)}

    @staticmethod
    def _failure(record: dict | None, *, time_key: str, reason_key: str) -> dict | None:
        """Başarısız kaydı kısa (zaman + sebep) biçime indirger — sır taşımaz.

        Sebep metni 200 karaktere kırpılır ve `LogRedactor`'dan geçirilir:
        bir traceback/komut çıktısı `error_msg` alanına düşmüş olabilir.
        """
        if not record:
            return None
        from .log_access import LogRedactor

        reason = str(record.get(reason_key) or "")[:200]
        redacted, _ = LogRedactor().redact(reason)
        return {
            "id":     record.get("id"),
            "at":     record.get(time_key) or record.get("created_at"),
            "reason": redacted or None,
        }


registry.register(JobsProbe())


# ══════════════════════════════════════════════════════════════════
# gates — kill-switch'ler ve uygulama kilidi
# ══════════════════════════════════════════════════════════════════


class GatesProbe:
    """`/cc-on`, `/public-on`, `/git-on` kapıları + `/lock` durumu.

    Yalnızca boolean + kalan süre döndürür; hiçbir token/sır okunmaz.
    """

    name = "gates"

    async def collect(self) -> dict:
        from ...config import settings
        from ...guards import runtime_state

        idle_limit = settings.remote_cc_gate_idle_minutes
        cc_idle = runtime_state.get_remote_cc_gate_idle_seconds()
        cc_open = runtime_state.is_remote_cc_gate_open()

        return {
            "remote_cc": {
                "open": cc_open,
                "idle_seconds": round(cc_idle, 1),
                "idle_limit_minutes": idle_limit,
                # 0 = idle-timeout kapalı (sürekli açık) → kalan süre kavramı yok
                "auto_close_in_seconds": (
                    max(0, round(idle_limit * 60 - cc_idle, 1))
                    if cc_open and idle_limit > 0 else None
                ),
            },
            "public": {
                "open": runtime_state.is_public_gate_open(),
                "remaining_seconds": round(runtime_state.get_public_gate_remaining_seconds(), 1),
            },
            "git": {"open": runtime_state.is_git_gate_open()},
            "app_locked": runtime_state.is_locked(),
        }


registry.register(GatesProbe())


# ══════════════════════════════════════════════════════════════════
# disk — log şişmesi ve dosya sistemi doluluğu
# ══════════════════════════════════════════════════════════════════


class DiskProbe:
    """`outputs/logs` ve `data/` için doluluk — log şişmesi gerçek bir arıza sebebi.

    BİLEREK özyinelemeli `du` YOK: `data/` altında proje ağaçları ve medya
    var, tam bir ağaç taraması 2 sn bütçesini tek başına yiyebilirdi. Bunun
    yerine dosya sistemi doluluğu (`shutil.disk_usage`, O(1)) + düz log
    dizininin toplamı + en büyük 3 log dosyası + DB dosyalarının boyutu
    (tek `stat` çağrıları) raporlanır. Sorunun gerçek göstergeleri bunlar.
    """

    name = "disk"

    async def collect(self) -> dict:
        return await asyncio.to_thread(self._collect_sync)

    def _collect_sync(self) -> dict:
        from ...config import settings
        from ...logging_config import LOG_DIR

        data_dir = settings.resolved_data_dir
        usage = shutil.disk_usage(LOG_DIR if LOG_DIR.exists() else data_dir)

        log_files: list[tuple[str, int]] = []
        log_total = 0
        try:
            with os.scandir(LOG_DIR) as entries:
                for entry in entries:
                    if entry.is_file():
                        size = entry.stat().st_size
                        log_total += size
                        log_files.append((entry.name, size))
        except OSError as exc:
            logger.debug("health disk: log dizini taranamadı: %s", exc)

        log_files.sort(key=lambda pair: pair[1], reverse=True)

        return {
            "filesystem": {
                "total_bytes": usage.total,
                "used_bytes":  usage.used,
                "free_bytes":  usage.free,
                "used_pct":    round(usage.used / usage.total * 100, 1) if usage.total else None,
            },
            "logs": {
                "path":        str(LOG_DIR),
                "total_bytes": log_total,
                "file_count":  len(log_files),
                "largest":     [{"name": n, "size_bytes": s} for n, s in log_files[:3]],
            },
            "databases": [
                {"name": name, "size_bytes": self._size(data_dir / name)}
                for name in ("personal_agent.db", "scheduler.db")
            ],
        }

    @staticmethod
    def _size(path) -> int | None:
        try:
            return path.stat().st_size
        except OSError:
            return None


registry.register(DiskProbe())


# ══════════════════════════════════════════════════════════════════
# HealthService — orkestrasyon
# ══════════════════════════════════════════════════════════════════


class HealthService:
    """Tüm probları eşzamanlı, prob-başına zaman aşımıyla toplar (SRP: orkestrasyon)."""

    def __init__(self, probe_registry: HealthProbeRegistry | None = None) -> None:
        self._registry = probe_registry or registry

    async def collect(self) -> dict:
        started = time.perf_counter()
        probes = self._registry.all()

        results = await asyncio.gather(
            *(self._guarded(p) for p in probes), return_exceptions=True,
        )

        report: dict = {
            "checked_at":         datetime.now(timezone.utc).isoformat(),
            "api_uptime_seconds": int(time.time() - _PROCESS_START),
        }
        for probe, result in zip(probes, results):
            report[probe.name] = (
                {"error": str(result)[:160]} if isinstance(result, BaseException) else result
            )

        report["ok"] = self._overall_ok(report)
        report["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
        return report

    @staticmethod
    async def _guarded(probe: HealthProbe) -> dict:
        """Tek prob — zaman aşımı ve istisna diğer probları etkilemez."""
        try:
            return await asyncio.wait_for(probe.collect(), timeout=_TOTAL_TIMEOUT)
        except asyncio.TimeoutError:
            return {"error": "timeout"}
        except Exception as exc:  # noqa: BLE001
            logger.warning("health prob %s başarısız: %s", probe.name, exc)
            return {"error": type(exc).__name__}

    @staticmethod
    def _overall_ok(report: dict) -> bool:
        """Tek bakışta cevap: her şey yolunda mı?

        Kasıtlı olarak dar tutuldu — yalnızca "gerçekten çökmüş" sinyalleri
        `ok=false` yapar. Kapıların kapalı olması normal durumdur, hata
        değildir; disk %90 üstü ve son saatte hata olması ise gerçek arızadır.
        """
        services = report.get("services", {})
        if isinstance(services, dict) and services.get("all_active") is False:
            return False
        bridge = report.get("bridge", {})
        if isinstance(bridge, dict) and bridge.get("alive") is False:
            return False
        errors = report.get("errors", {})
        if isinstance(errors, dict) and errors.get("counts", {}).get("last_60m", 0) > 0:
            return False
        disk = report.get("disk", {})
        if isinstance(disk, dict):
            used_pct = (disk.get("filesystem") or {}).get("used_pct")
            if used_pct is not None and used_pct >= 90:
                return False
        return True


_service: HealthService | None = None


def get_health_service() -> HealthService:
    """Singleton erişim — `get_remote_cc_gate_service()` ile aynı desen."""
    global _service
    if _service is None:
        _service = HealthService()
    return _service


__all__ = [
    "SERVICES",
    "BridgeProbe",
    "DiskProbe",
    "ErrorLogProbe",
    "GatesProbe",
    "HealthProbe",
    "HealthProbeRegistry",
    "HealthService",
    "JobsProbe",
    "ServicesProbe",
    "get_health_service",
    "registry",
]
