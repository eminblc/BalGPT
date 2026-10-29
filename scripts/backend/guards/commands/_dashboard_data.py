"""Dashboard veri toplayıcı — yalnızca I/O (SRP), render yok.

`DashboardDataCollector.collect()` her kaynağı savunmacı okur: erişilemeyen
kaynak kendi bölümünde "erişilemiyor / boşta" görünür, dashboard'ın tamamını
düşürmez. Render işi `_dashboard_sections.py`'de, orkestrasyon
`dashboard_cmd.py`'dedir.

Kaynaklar:
  • Scanner pipeline durumu   GET /internal/scanner/status  (+ son scan meta.json)
  • Backlog executor durumu   GET /internal/backlog/status  (CONC-PROJ-1 şekli:
                              {"active": [...], "last": ...}) + son run (agent_runs)
  • Aktif agent run'lar       agent_run_repo.agent_run_list_active
  • Zamanlanmış görevler      features.scheduler.list_cron_jobs (next_run_time dahil)
  • Kapılar                   runtime_state (public / remote-cc / git) + uygulama kilidi
  • Aktif proje               active_context.json (_root_project_helpers)
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

import httpx

log = logging.getLogger(__name__)

BACKLOG_AGENT_TYPE = "backlog_executor"


@dataclass
class DashboardData:
    """Tek bir dashboard çizimi için toplanan ham veri (render'a girdi)."""

    now: float
    root_project: dict | None = None
    scanner: dict = field(default_factory=dict)
    last_scan: dict | None = None
    backlog_active: list[dict] = field(default_factory=list)
    last_backlog_run: dict | None = None
    active_runs: list[dict] = field(default_factory=list)
    jobs: list[dict] | None = None      # None → scheduler erişilemiyor
    gates: dict | None = None           # None → kapı durumu okunamadı
    app_locked: bool = False


class DashboardDataCollector:
    """Tüm kaynakları toplayıp `DashboardData` üretir.

    DIP: HTTP tabanı ve zaman aşımı constructor'dan gelir; testler
    `_fetch_json`/`_last_backlog_run` gibi tek noktaları patch'ler.
    """

    def __init__(self, base_url: str = "http://localhost:8010", timeout: float = 3.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    async def collect(self) -> DashboardData:
        data = DashboardData(now=time.time())
        data.root_project = self._root_project()

        from ...features.scan_feature_gate import scan_enabled

        scan_on = scan_enabled()  # SCAN-SUSPEND-1: askıdayken tarama durumu okunmaz
        scanner, backlog, last_run, active_runs = await asyncio.gather(
            self._fetch_json("/internal/scanner/status") if scan_on else self._empty(),
            self._fetch_json("/internal/backlog/status"),
            self._last_backlog_run(),
            self._active_runs(),
        )
        data.scanner = scanner
        data.backlog_active = [
            entry for entry in (backlog.get("active") or []) if isinstance(entry, dict)
        ]
        data.last_backlog_run = last_run
        data.active_runs = active_runs
        data.last_scan = self._last_scan() if scan_on else None
        data.jobs = self._jobs()
        data.gates = self._gates()
        data.app_locked = self._app_locked()
        return data

    # ── Kaynaklar (her biri savunmacı) ───────────────────────────────

    async def _fetch_json(self, path: str) -> dict:
        url = f"{self._base_url}{path}"
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    payload = resp.json()
                    return payload if isinstance(payload, dict) else {}
                log.warning("dashboard: %s HTTP %d", url, resp.status_code)
        except Exception as exc:  # noqa: BLE001
            log.warning("dashboard: %s erişilemedi — %s", url, exc)
        return {}

    @staticmethod
    def _root_project() -> dict | None:
        try:
            from ._root_project_helpers import get_active_root_project

            return get_active_root_project()
        except Exception as exc:  # noqa: BLE001
            log.warning("dashboard: aktif proje okunamadı — %s", exc)
            return None

    @staticmethod
    async def _empty() -> dict:
        return {}

    @staticmethod
    def _last_scan() -> dict | None:
        """En son scan run'ının meta.json içeriği (scan_cmd ile aynı yükleyici)."""
        try:
            from .scan_cmd import ScanCommand

            runs = ScanCommand._load_recent_runs(1)
            return runs[0] if runs else None
        except Exception as exc:  # noqa: BLE001
            log.warning("dashboard: son scan okunamadı — %s", exc)
            return None

    @staticmethod
    async def _last_backlog_run() -> dict | None:
        try:
            from ...store.repositories import agent_run_repo

            rows = await agent_run_repo.agent_run_list_by_type(BACKLOG_AGENT_TYPE, limit=1)
            return rows[0] if rows else None
        except Exception as exc:  # noqa: BLE001
            log.warning("dashboard: son backlog run okunamadı — %s", exc)
            return None

    @staticmethod
    async def _active_runs() -> list[dict]:
        try:
            from ...store.repositories import agent_run_repo

            return await agent_run_repo.agent_run_list_active()
        except Exception as exc:  # noqa: BLE001
            log.warning("dashboard: aktif agent run'lar okunamadı — %s", exc)
            return []

    @classmethod
    def _jobs(cls) -> list[dict] | None:
        try:
            from ...features.scheduler import list_cron_jobs

            jobs = list_cron_jobs() or []
        except Exception as exc:  # noqa: BLE001
            log.warning("dashboard: scheduler erişilemedi — %s", exc)
            return None
        for job in jobs:
            if not job.get("next_run_time") and job.get("cron_expr") and job.get("active"):
                job["next_run_time"] = cls._next_cron_iso(job["cron_expr"])
        return jobs

    @staticmethod
    def _next_cron_iso(cron_expr: str) -> str | None:
        """APScheduler job'u (henüz) yüklü değilse cron ifadesinden sonraki çalışmayı hesapla.

        `list_cron_jobs` next_run_time'ı canlı APScheduler job'undan okur; job
        store'da yoksa (scheduler kapalı, RESTRICT_SCHEDULER, yeniden yükleme
        sırası) None gelir — CronTrigger ile aynı hesap burada tekrarlanır.
        """
        try:
            import datetime as _dt
            from zoneinfo import ZoneInfo

            from apscheduler.triggers.cron import CronTrigger

            from ...config import settings

            tz = ZoneInfo(settings.timezone)
            now = _dt.datetime.now(tz)
            nxt = CronTrigger.from_crontab(cron_expr, timezone=tz).get_next_fire_time(None, now)
            return nxt.isoformat() if nxt else None
        except Exception as exc:  # noqa: BLE001 — bozuk cron ifadesi vb.
            log.debug("dashboard: cron hesaplanamadı (%r) — %s", cron_expr, exc)
            return None

    @staticmethod
    def _gates() -> dict | None:
        """Kapı durumları — remote_cc/health.py GatesProbe ile aynı hesap."""
        try:
            from ...config import settings
            from ...guards import runtime_state

            idle_limit = int(settings.remote_cc_gate_idle_minutes or 0)
            cc_open = runtime_state.is_remote_cc_gate_open()
            cc_idle = runtime_state.get_remote_cc_gate_idle_seconds()
            pub_open = runtime_state.is_public_gate_open()
            return {
                "public": {
                    "open": pub_open,
                    "remaining_seconds": (
                        runtime_state.get_public_gate_remaining_seconds() if pub_open else None
                    ),
                },
                "remote_cc": {
                    "open": cc_open,
                    # 0 = idle-timeout kapalı → kalan süre kavramı yok (None)
                    "auto_close_in_seconds": (
                        max(0.0, idle_limit * 60 - cc_idle)
                        if cc_open and idle_limit > 0 else None
                    ),
                },
                "git": {"open": runtime_state.is_git_gate_open()},
            }
        except Exception as exc:  # noqa: BLE001
            log.warning("dashboard: kapı durumu okunamadı — %s", exc)
            return None

    @staticmethod
    def _app_locked() -> bool:
        try:
            from ...guards import runtime_state

            return bool(runtime_state.is_locked())
        except Exception:  # noqa: BLE001
            return False
