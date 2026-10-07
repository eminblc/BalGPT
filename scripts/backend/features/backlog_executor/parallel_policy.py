"""Backlog executor paralel sayısı politikası (EXEC-PARALLEL-CAP-1).

Tasarım notu: paralel en çok 6 seçilebilir; 4'ün üstü (5, 6) bir
"owner misin?" onayı ister. Gerekçe: sunucu 15 GB RAM / 16 çekirdek. Her worktree
slotu kendi ajanını, kendi `pnpm install`'ını, kendi DB kopyasını ve doğrulama
adımlarını (tip denetimi 2–3 GB) taşır; test işçileri slot sayısına göre küçülür
(sampleapp `scripts/executor/test-workers.cjs`, EXEC-TEST-WORKERS-001) ama tip
denetimi gibi ağır adımlar küçülmez — 5+ slotta aynı anda gelirlerse bellek dolar.

Tek kaynak: menü (seçenek listesi + onay), rcc `backlog_run` aracı (üst sınır +
onay bayrağı) ve runner (güvenlik tavanı) bu sabitleri okur.

Saf modül — I/O yok.
"""
from __future__ import annotations

#: Menüde sunulan paralel seçenekleri.
BACKLOG_PARALLEL_OPTIONS: tuple[int, ...] = (1, 2, 3, 4, 5, 6)

#: Seçilebilir en yüksek paralel (runner da bu tavanı uygular).
BACKLOG_MAX_PARALLEL: int = 6

#: Bunun ÜSTÜ onay ister.
BACKLOG_CONFIRM_ABOVE: int = 4

#: Menüde ★ ile işaretlenen öneri.
BACKLOG_RECOMMENDED_PARALLEL: int = 3


def clamp_backlog_parallel(n: int) -> int:
    """`n`'i [1, BACKLOG_MAX_PARALLEL] aralığına çeker."""
    return max(1, min(BACKLOG_MAX_PARALLEL, int(n)))


def needs_high_parallel_confirm(n: int) -> bool:
    """`n` onay gerektiren yüksek paralel mi?"""
    return int(n) > BACKLOG_CONFIRM_ABOVE
