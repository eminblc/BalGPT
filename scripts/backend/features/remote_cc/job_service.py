"""RemoteCcJobService — remote_cc_jobs sorgu ve long-poll iş mantığı (RCC-3).

`service.py`'deki `RemoteCcGateService` ile aynı SRP ayrımı: kapı yaşam
döngüsü orada, job sorgu/bekleme mantığı burada. Repo bağımlılığı
`AgentLifecycleManager` (`features/orchestrator/core.py`) ile aynı gerekçeyle
lazy import edilir — circular import riski yoktur (DIP).

Long-poll DB'yi kısa aralıklarla yeniden okuyarak çalışır (in-memory event bus
yok) — WAL modunda ayrı bir bağlantıdan/süreçten yapılan commit'ler bir sonraki
okumada görülür, bu yüzden job'ı fiilen tamamlayan taraf (Bridge, backlog
executor, ...) ayrı bir süreç olsa da doğru çalışır.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

_POLL_INTERVAL_SECONDS = 1.0
_TERMINAL_STATUSES = frozenset({"done", "failed"})


class RemoteCcJobService:
    """`remote_cc_jobs` sorgu + long-poll erişimi (SRP: yalnızca okuma/bekleme)."""

    def __init__(self) -> None:
        # Bağımlılık lazy import ile çözülür (DIP — concrete modüle doğrudan bağlanmaz)
        self._repo: Any = None

    def _get_repo(self) -> Any:
        """remote_cc_job_repo modülünü lazy import et ve döndür."""
        if self._repo is None:
            from ...store.repositories import remote_cc_job_repo as _job_repo  # noqa: PLC0415
            self._repo = _job_repo
        return self._repo

    async def get(self, job_id: str) -> dict | None:
        """Tek job kaydını döndürür (bekleme yapmaz)."""
        repo = self._get_repo()
        return await repo.remote_cc_job_get(job_id)

    async def list_recent(self, *, limit: int = 20) -> list[dict]:
        """Son N job kaydını döndürür (en yeni önce)."""
        repo = self._get_repo()
        return await repo.remote_cc_job_list(limit=limit)

    async def wait_for_terminal(self, job_id: str, wait_seconds: float) -> dict | None:
        """Job `done`/`failed` olana ya da `wait_seconds` dolana kadar bekler (long-poll).

        Args:
            job_id:       Beklenecek job'ın ID'si.
            wait_seconds: Maksimum bekleme süresi (saniye); 0 → tek anlık okuma.

        Returns:
            Son bilinen job dict'i; job hiç bulunamadıysa None.
        """
        repo = self._get_repo()
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            job = await repo.remote_cc_job_get(job_id)
            if job is None or job["status"] in _TERMINAL_STATUSES:
                return job
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return job
            await asyncio.sleep(min(_POLL_INTERVAL_SECONDS, remaining))


_service: RemoteCcJobService | None = None


def get_remote_cc_job_service() -> RemoteCcJobService:
    """Modül düzeyinde singleton — router bu fonksiyonla erişir."""
    global _service
    if _service is None:
        _service = RemoteCcJobService()
    return _service
