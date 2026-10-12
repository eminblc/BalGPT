"""AUDIT-025 — Backlog executor ilerleme dosyası için tek sorumluluk sınıfı.

Eskiden `runner.py` içinde beş ayrı noktada aynı üçlü tekrarlanıyordu:
`progress` dict'ini elle güncelle → `progress_file.write_text(json.dumps(...))`
→ `except Exception: pass`. Bu hem SRP ihlaliydi (runner aynı anda hem
orchestration hem dosya serialization yapıyordu) hem de iki gerçek riski
taşıyordu:

* **Atomik olmayan yazım:** `write_text` dosyayı truncate edip yeniden yazar;
  okuyucular (`internal_router` `/internal/backlog-status`, remote-cc
  `backlog_status` tool'u) tam o anda okursa yarım JSON görür.
* **Sessiz yutulan hata:** `except: pass` disk dolu / izin hatası durumunda hiçbir
  iz bırakmıyordu.

`ProgressStore` her ikisini de tek yerde çözer: tek `asyncio.Lock`, tmp dosyaya
yazıp `os.replace` ile atomik takas, hata durumunda `logger.warning`. Yazım
best-effort kalır — ilerleme dosyası bir *rapor* yüzeyidir, koşuyu bloklamaz.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)


class ProgressStore:
    """Projeye özel `backlog_progress_{id}.json` dosyasının tek yazma noktası.

    Paylaşılan sayaç dict'ini ve onu diske yazan kilidi birlikte tutar; runner
    artık `(progress, progress_file, progress_lock)` üçlüsünü metotlar arasında
    taşımaz.
    """

    def __init__(self, path: Path, initial: dict) -> None:
        self._path = path
        self._data = dict(initial)
        self._lock = asyncio.Lock()

    @classmethod
    def reopen(cls, path: Path) -> "ProgressStore | None":
        """EXEC-AUTO-CONTINUE-1: var olan ilerleme dosyasını içeriğiyle yükle.

        Koşu kapandıktan sonra (koşular arasında / zincir bitişinde) kayda alan
        eklemek içindir; içerik korunur. Dosya yoksa ya da bozuksa None — çağıran
        yazmayı atlar (kurucu ise dosyayı baştan yazardı).
        """
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return cls(path, data) if isinstance(data, dict) else None

    def snapshot(self) -> dict:
        """Okuyucular için sığ kopya (sesli ilerleme bildirimi vb.)."""
        return dict(self._data)

    async def update(self, **fields) -> None:
        """Alanları güncelle ve dosyayı yaz."""
        async with self._lock:
            self._data.update(fields)
            self._flush()

    async def bump(self, field: str, *, finished_item: str | None = None, **fields) -> None:
        """`field` sayacını 1 artır, varsa ek alanları uygula ve dosyayı yaz.

        finished_item: DASH-2 — verilen item ID'si `in_progress` listesinden
        düşürülür (item bitti: completed/failed/skipped hepsi bump ile kapanır).
        """
        async with self._lock:
            self._data[field] = self._data.get(field, 0) + 1
            if finished_item is not None:
                self._data["in_progress"] = [
                    i for i in self._data.get("in_progress", []) if i != finished_item
                ]
            self._data.update(fields)
            self._flush()

    async def item_started(self, item_id: str) -> None:
        """DASH-2: item Bridge'e gönderilmeden hemen önce `in_progress` listesine ekle.

        /dashboard ve /backlog durum bu listeden "şu an: X, Y" satırını üretir.
        """
        async with self._lock:
            current = list(self._data.get("in_progress", []))
            if item_id not in current:
                current.append(item_id)
            self._data["in_progress"] = current
            self._flush()

    async def mutate(self, fn: Callable[[dict], None]) -> None:
        """EXEC-WT-1: veri üzerinde serbest bir değişiklik (liste taşıma vb.) + yaz.

        `fn` kilit altında, veri dict'inin kendisiyle çağrılır; await içermemeli.
        Worktree modunun `slots` / `merged` / `pending_merge` / `merge_failed`
        alanları bu yolla güncellenir — her alan için ayrı metot açmak yerine (OCP).
        """
        async with self._lock:
            fn(self._data)
            self._flush()

    def _flush(self) -> None:
        """Atomik yazım: tmp dosya + `os.replace`. Hata koşuyu bozmaz, loglanır."""
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._path)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "ProgressStore: ilerleme dosyası yazılamadı (%s) — %s", self._path, exc,
            )
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
