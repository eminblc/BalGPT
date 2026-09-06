"""Job terminal-durum olay kaydı — long-poll'un uyanma sinyali (AUDIT-027).

`remote_cc_jobs` üzerindeki long-poll (`features/remote_cc/job_service.py::
wait_for_terminal`) eskiden yalnızca 1 sn'lik DB yeniden okumasıyla ilerliyordu.
Burası o beklemeye bellek-içi bir uyandırma kanalı ekler: bekleyen olduğu sürece
job_id başına bir `asyncio.Event` tutulur, job terminal duruma geçtiğinde
(`remote_cc_job_repo`'nun async sarmalayıcıları) set edilir. Bekleyen uyanır ve
kararı YİNE DB'den okuyarak verir — olay sadece "şimdi bak" sinyalidir, veri
kaynağı değildir.

Neden store katmanında: bildirimi tek bir noktadan (repo'nun yazma sarmalayıcısı)
tetiklemek, gelecekte eklenecek bir yazıcının sinyali unutmasını imkânsız kılar.
Kayıt Features katmanında dursaydı Store → Features ters bağımlılığı gerekirdi
(CLAUDE.md, bağımlılık yönü) ve her yazıcı call-site'ı ayrı ayrı bildirmek
zorunda kalırdı.

Kayıt YALNIZCA bekleyen varken doludur (`subscribe` refcount'lu, çıkışta siler);
bekleyeni olmayan bir job için `notify` no-op'tur — bu yüzden sınırsız büyüme
yoktur. Kilit kullanılmaz: hem `subscribe`/`unsubscribe` hem `notify` tek
event loop thread'inden çağrılır (repo'nun sync yazması thread'de çalışır ama
bildirim `await` döndükten SONRA, loop thread'inde yapılır).
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager


class JobTerminalEvents:
    """job_id → (Event, bekleyen sayısı) kaydı (SRP: yalnızca uyandırma sinyali)."""

    def __init__(self) -> None:
        self._waiters: dict[str, list] = {}

    @contextmanager
    def subscribe(self, job_id: str) -> Iterator[asyncio.Event]:
        """`job_id` için uyandırma Event'ini ödünç verir; blok bitince kaydı bırakır.

        Aynı job'ı birden fazla bekleyen olabilir (iki paralel long-poll) —
        refcount sıfırlanınca kayıt silinir.
        """
        entry = self._waiters.get(job_id)
        if entry is None:
            entry = [asyncio.Event(), 0]
            self._waiters[job_id] = entry
        entry[1] += 1
        try:
            yield entry[0]
        finally:
            entry[1] -= 1
            if entry[1] <= 0 and self._waiters.get(job_id) is entry:
                del self._waiters[job_id]

    def notify(self, job_id: str) -> None:
        """Job terminal duruma geçti — bekleyen varsa uyandır (yoksa no-op)."""
        entry = self._waiters.get(job_id)
        if entry is not None:
            entry[0].set()


_events: JobTerminalEvents | None = None


def get_job_terminal_events() -> JobTerminalEvents:
    """Modül düzeyinde singleton — repo yazıcıları ve long-poll bunu paylaşır."""
    global _events
    if _events is None:
        _events = JobTerminalEvents()
    return _events
