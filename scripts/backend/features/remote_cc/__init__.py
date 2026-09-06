"""`/remote-cc/*` erişimini aç/kapat paketi (RCC-2) — facade.

Alt modüller:
  service      — RemoteCcGateService (durum makinesi + idle-watcher) + get_remote_cc_gate_service()
  job_service  — RemoteCcJobService (remote_cc_jobs sorgu + long-poll, RCC-3) + get_remote_cc_job_service()
  config_check — RemoteCcConfigValidator (AUDIT-018: eksik sırları startup'ta loglar)

`lifecycle_startup`/`lifecycle_shutdown`, `features/_registry.py`'deki
`remote_cc` manifest girdisinin startup/shutdown hook'larıdır — yalnızca
`settings.remote_cc_enabled` iken registry tarafından çağrılır; main.py'ye
dokunulmaz.
"""
from .config_check import RemoteCcConfigValidator
from .job_service import RemoteCcJobService, get_remote_cc_job_service
from .service import RemoteCcGateService, get_remote_cc_gate_service

__all__ = [
    "RemoteCcConfigValidator",
    "RemoteCcGateService",
    "get_remote_cc_gate_service",
    "RemoteCcJobService",
    "get_remote_cc_job_service",
    "lifecycle_startup",
    "lifecycle_shutdown",
]


async def lifecycle_startup() -> None:
    # AUDIT-018: idle-watcher'dan ÖNCE — eksik sır varsa uyarı, ilk 401'den
    # önce logda görünsün. Doğrulama bilerek exception fırlatmaz.
    RemoteCcConfigValidator().log_report()
    await get_remote_cc_gate_service().start_idle_watcher()


async def lifecycle_shutdown() -> None:
    await get_remote_cc_gate_service().stop_idle_watcher()
