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
