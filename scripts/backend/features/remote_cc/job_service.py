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
import json
import time
from typing import Any

_POLL_INTERVAL_SECONDS = 1.0
# AUDIT-001: Bir `running` job en fazla Bridge istemci zaman aşımı kadar
# sürebilir; bunun üstüne emniyet payı eklenip hâlâ terminal değilse iş
# fiilen ölmüştür (süreç çökmesi, task iptali). Aksi halde `rcc job <id>`
# sonsuz poll'a girer.
_STALE_GRACE_SECONDS = 300.0
_STALE_RESULT = json.dumps({"error": "job_stale_timeout"}, ensure_ascii=False)
# RCC-JOBCANCEL-1: "cancelled" de terminal — aksi halde `POST /cancel`
# sonrası bir `wait_seconds`/`?wait=` long-poll hiç durmadan zaman aşımına
# kadar beklerdi (bkz. `store/repositories/remote_cc_job_repo.py`'nin aynı
# adı taşıyan kümesi — ikisi kasıtlı olarak senkronize tutulur).
_TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled"})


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

    @staticmethod
    def _stale_failed(job: dict) -> dict | None:
        """`running` job zaman aşımını geçtiyse `failed` görünümünü döndürür, aksi halde None.

        Bu servis SRP gereği yalnızca okur — DB'ye yazmaz; kalıcı temizlik
        `main.py` startup bloğunun işidir (AUDIT-001). Buradaki dönüşüm
        yalnızca long-poll'un terminal duruma ulaşmasını sağlar.
        """
        if job.get("status") != "running":
            return None
        created_at = job.get("created_at")
        if not created_at:
            return None
        from ...config import settings  # noqa: PLC0415 — lazy (DIP, test'te patch'lenebilir)
        deadline = created_at + settings.bridge_client_timeout + _STALE_GRACE_SECONDS
        if time.time() < deadline:
            return None
        return {**job, "status": "failed", "result": _STALE_RESULT, "finished_at": time.time()}

    async def get(self, job_id: str, *, client_id: str) -> dict | None:
        """Tek job kaydını döndürür (bekleme yapmaz); yalnızca `client_id`'nin kendi job'ı."""
        repo = self._get_repo()
        return await repo.remote_cc_job_get(job_id, client_id=client_id)

    async def list_recent(self, *, client_id: str, limit: int = 20) -> list[dict]:
        """`client_id`'nin son N job kaydını döndürür (en yeni önce)."""
        repo = self._get_repo()
        return await repo.remote_cc_job_list(limit=limit, client_id=client_id)

    async def wait_for_terminal(
        self, job_id: str, wait_seconds: float, *, client_id: str
    ) -> dict | None:
        """Job `done`/`failed` olana ya da `wait_seconds` dolana kadar bekler (long-poll).

        `client_id` BİLEREK zorunlu keyword (RCC-JOBOWN-1): bu servisin tüm
        okuma yolları HTTP yüzeyinden besleniyor, sahiplik filtresini unutmak
        başka bir istemcinin job sonuçlarını sızdırırdı. Sahibi olmayan
        job "yok" gibi davranır (None) — çağıran 404 döner.

        AUDIT-001: Bridge istemci zaman aşımı + emniyet payını geçmiş `running`
        job `failed` sayılır (bkz. `_stale_failed`); aksi halde süreç çökmesiyle
        yarıda kalmış bir kayıt istemciyi sonsuz poll'da tutardı.

        Args:
            job_id:       Beklenecek job'ın ID'si.
            wait_seconds: Maksimum bekleme süresi (saniye); 0 → tek anlık okuma.
            client_id:    Çağıran JWT'nin `sub`'ı — sahiplik filtresi.

        Returns:
            Son bilinen job dict'i; job yoksa ya da başkasınınsa None.
        """
        repo = self._get_repo()
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            job = await repo.remote_cc_job_get(job_id, client_id=client_id)
            if job is None or job["status"] in _TERMINAL_STATUSES:
                return job
            stale = self._stale_failed(job)
            if stale is not None:
                return stale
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
