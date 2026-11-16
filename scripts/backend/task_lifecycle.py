"""Arka plan görevini iptal edip bitmesini bekleme — ortak, bağımlılıksız yardımcı (SRP).

Eski desen `task.cancel(); try: await task; except asyncio.CancelledError: pass` iki ayrı
iptali ayırt edemiyordu: bekleyen görevin KENDİSİ (ör. kapanış sırasında) iptal edilirse o
`CancelledError` de yutulur ve iptal sessizce kaybolur (Sonar S7497). `asyncio.wait` alt
görevin iptalini yükseltmez ama bekleyenin iptalini yükseltir; alt görevin iptal dışı hatası
eskisi gibi çağırana döner.
"""
from __future__ import annotations

import asyncio


async def cancel_and_wait(task: asyncio.Task | None) -> None:
    """`task`'ı iptal eder ve bitmesini bekler; bitmiş ya da yoksa hiçbir şey yapmaz."""
    if task is None or task.done():
        return
    task.cancel()
    await asyncio.wait({task})
    if not task.cancelled():
        task.result()  # alt görev iptali yutup hatayla bittiyse hatayı çağırana ilet


class BackgroundTaskSet:
    """Ateşle-unut görevlerine güçlü referans tutar (Sonar S7502).

    Olay döngüsü görevlere yalnız zayıf referans tutar; `asyncio.create_task(...)` dönüşü bir
    yere saklanmazsa görev bitmeden çöp toplayıcıya gidebilir (asyncio belgesi). Görev bitince
    kümeden kendiliğinden çıkar.
    """

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task] = set()

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def __contains__(self, task: object) -> bool:
        return task in self._tasks

    def __len__(self) -> int:
        return len(self._tasks)


_BACKGROUND = BackgroundTaskSet()


def background_tasks() -> BackgroundTaskSet:
    """Süreç genelindeki ateşle-unut görev kümesi."""
    return _BACKGROUND
