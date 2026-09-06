"""Remote Claude Code (`/remote-cc/*`) kapısı ve job iptal işaretleri — AUDIT-024.

RCC-2 kapısı ile RCC-JOBCANCEL-1 iptal seti aynı yüzeyin (remote-cc API)
çalışma zamanı durumudur; kendi kilitleri altında, `runtime_state`'in geri
kalanından bağımsız tutulur.
"""
from __future__ import annotations

import threading
import time


class RemoteCcGateState:
    """`/remote-cc/*` kapısının durumu + queued→cancelled yarışı işaretleri.

    RCC-2: git_gate ile aynı fail-closed felsefe (restart sonrası her zaman
    kapalı, kalıcı tutulmaz) + public_gate'in activity-idle-timeout izleme
    deseni (`remote_cc_gate_idle_minutes`, `features/remote_cc/service.py`
    idle-watcher'ı tarafından kontrol edilir).

    RCC-JOBCANCEL-1: `POST /remote-cc/jobs/{id}/cancel` bir job'ı DB'de
    `queued`dan `cancelled`a atomik çevirdiğinde aynı job_id burada da
    işaretlenir. Arka plan görevi `running`a geçmeden HEMEN önce işareti bir
    kez tüketir — DB'yi tekrar okumadan "ben zaten iptal edildim" der.
    `consume_job_cancel` tüketince kaydı siler; set aynı anda bekleyen az
    sayıda job_id'nin ötesine büyümez.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open: bool = False
        self._last_activity: float = 0.0
        self._cancelled_jobs: set[str] = set()

    # ── Kapı durumu ─────────────────────────────────────────────────────────
    def is_open(self) -> bool:
        with self._lock:
            return self._open

    def set_open(self, value: bool) -> None:
        """Kapı durumunu değiştirir; açılışta activity zamanlayıcısını sıfırlar."""
        with self._lock:
            self._open = value
            self._last_activity = time.time() if value else 0.0

    def touch_activity(self) -> None:
        """Kapı açıkken her `/remote-cc/*` isteğinde çağrılır — idle sayacını sıfırlar."""
        with self._lock:
            if self._open:
                self._last_activity = time.time()

    def idle_seconds(self) -> float:
        """Kapı açıldığından/son aktiviteden bu yana geçen saniye; kapalıysa 0.0."""
        with self._lock:
            if not self._open:
                return 0.0
            return time.time() - self._last_activity

    @property
    def last_activity(self) -> float:
        """Son aktivite epoch'u — idle senaryolarını kurgulayan testler için seam."""
        with self._lock:
            return self._last_activity

    @last_activity.setter
    def last_activity(self, value: float) -> None:
        with self._lock:
            self._last_activity = value

    # ── Job iptal işaretleri ────────────────────────────────────────────────
    def mark_job_cancelled(self, job_id: str) -> None:
        """Job_id'yi "queued iken iptal edildi" olarak işaretle."""
        with self._lock:
            self._cancelled_jobs.add(job_id)

    def consume_job_cancel(self, job_id: str) -> bool:
        """Job_id işaretliyse True döner ve işareti temizler (tek seferlik tüketim)."""
        with self._lock:
            if job_id in self._cancelled_jobs:
                self._cancelled_jobs.discard(job_id)
                return True
            return False

    @property
    def cancelled_jobs(self) -> set[str]:
        """Canlı işaret seti — `runtime_state`'in geriye uyumlu alias'ı için."""
        return self._cancelled_jobs


remote_cc_gate_state = RemoteCcGateState()
