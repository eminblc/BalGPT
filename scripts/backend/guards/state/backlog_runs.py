"""Backlog executor çalışma zamanı durumu — AUDIT-024.

Proje bazlı iptal bayrağı + kuyruk sayacı (CONC-PROJ-1). İki state aynı
sorumluluğun parçası: `enter_run()`'ın döndürdüğü "ilk mi?" kararı doğrudan
`clear_cancel()` yetkisini belirler, dolayısıyla tek kilit altında tutulurlar
— ama artık `runtime_state`'in diğer state'leriyle kilit paylaşmazlar.
"""
from __future__ import annotations

import threading


class BacklogRunState:
    """Proje bazlı backlog executor iptal bayrakları ve kuyruk sayaçları.

    CONC-PROJ-1: eskiden tek global bool'du — tek bir projenin iptali tüm
    projelerin executor'unu durduruyordu. Artık her proje kendi bayrağını ve
    kendi sayacını taşır; projeler birbirini bloklamaz.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel_requested: dict[str, bool] = {}
        # proje_id → aktif+bekleyen run sayısı.
        self._active_runs: dict[str, int] = {}
        # EXEC-FORCE-CANCEL-1: zorla iptal bayrağı + koşu görevleri (iptal edilebilsin diye).
        self._force_cancel: dict[str, bool] = {}
        self._tasks: dict[str, set] = {}

    # ── İptal bayrağı ───────────────────────────────────────────────────────
    def request_cancel(self, project_id: str) -> None:
        """Belirtilen projenin aktif backlog executor'ının iptalini iste."""
        with self._lock:
            self._cancel_requested[project_id] = True

    def clear_cancel(self, project_id: str) -> None:
        """İptal (ve zorla iptal) bayrağını sıfırla; yeni bir executor başlamadan önce çağrılmalı."""
        with self._lock:
            self._cancel_requested[project_id] = False
            self._force_cancel[project_id] = False

    # ── Zorla iptal (EXEC-FORCE-CANCEL-1) ───────────────────────────────────
    def request_force_cancel(self, project_id: str) -> None:
        """Zorla iptal: normal iptal bayrağını da kaldırır (yeni madde başlamaz)."""
        with self._lock:
            self._cancel_requested[project_id] = True
            self._force_cancel[project_id] = True

    def is_force_cancel_requested(self, project_id: str) -> bool:
        with self._lock:
            return self._force_cancel.get(project_id, False)

    def register_task(self, project_id: str, task: object) -> None:
        """Koşan `run()` görevini kaydet — zorla iptal onu `cancel()` edebilsin."""
        with self._lock:
            self._tasks.setdefault(project_id, set()).add(task)

    def unregister_task(self, project_id: str, task: object) -> None:
        with self._lock:
            self._tasks.get(project_id, set()).discard(task)

    def tasks(self, project_id: str) -> list:
        with self._lock:
            return list(self._tasks.get(project_id, set()))

    def is_cancel_requested(self, project_id: str) -> bool:
        with self._lock:
            return self._cancel_requested.get(project_id, False)

    # ── Kuyruk sayacı ───────────────────────────────────────────────────────
    def enter_run(self, project_id: str) -> bool:
        """Projenin kuyruğuna yeni bir run kaydet; bu run kuyruğa giren ilk mi?

        Returns:
            True → bu projenin kuyruğu boştu; run ``clear_cancel(project_id)``
            çağırma yetkisine sahiptir (taze başlangıç). False → run aynı
            projenin kuyruğuna bağlı; önceki cancel state'ini miras alır.
        """
        with self._lock:
            current = self._active_runs.get(project_id, 0)
            was_empty = (current == 0)
            self._active_runs[project_id] = current + 1
            return was_empty

    def exit_run(self, project_id: str) -> None:
        """run() exit'inde projenin kuyruk sayacını azalt."""
        with self._lock:
            current = self._active_runs.get(project_id, 0)
            if current > 0:
                self._active_runs[project_id] = current - 1

    def queue_size(self, project_id: str) -> int:
        """Projenin aktif + bekleyen backlog run sayısı (0 → idle)."""
        with self._lock:
            return self._active_runs.get(project_id, 0)

    def active_project_ids(self) -> list[str]:
        """Kuyruğu boş olmayan proje ID'leri."""
        with self._lock:
            return [pid for pid, n in self._active_runs.items() if n > 0]

    # ── Test/geriye uyumluluk seam'leri ─────────────────────────────────────
    # `runtime_state` bu canlı nesneleri eski modül düzeyindeki isimlerle
    # yeniden dışa aktarır (testler `.clear()` ile state sıfırlıyor).
    @property
    def cancel_flags(self) -> dict[str, bool]:
        return self._cancel_requested

    @property
    def run_counters(self) -> dict[str, int]:
        return self._active_runs


backlog_run_state = BacklogRunState()
