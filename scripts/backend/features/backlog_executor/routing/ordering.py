"""EXEC-ITEM-MODEL-1 — uzun maddeler önce: bölüm içinde ağırlığa göre kararlı sıralama.

Kurallar:
  * Bölüm sırası (`## 🔴 Kritik` > `## 🟠 Yüksek` > …) değişmez — maddeler yalnız KENDİ
    bölümleri içinde yer değiştirir.
  * Bölüm içinde tahmini ağırlığı (katman sırası, sonra effort sırası; `ItemRoute.weight`)
    yüksek olan önce başlar; eşit ağırlıkta dosya sırası korunur (kararlı sıralama).
  * Bağımlılıklar korunur: bu sıralamadan SONRA `order_by_predecessors` uygulanır; öncül
    (⛔ / `Bağımlılık:` / `depends on`) bağımlısından önce gelir, hazır olmayan öncülün
    bağımlısı kuyrukta bekler (`_work_queue.py`).

Paralel koşuda ağır maddelerin önce başlaması, koşunun sonunda tek uzun maddenin tek
başına koştuğu "kuyruk" süresini kısaltır.
"""
from __future__ import annotations

import bisect
import logging
from pathlib import Path
from typing import Callable

from .._formats import BacklogItem

logger = logging.getLogger(__name__)

Weight = tuple[int, int]


def heading_lines(path: Path) -> list[int]:
    """`## ` bölüm başlıklarının satır numaraları (0 tabanlı, artan)."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [i for i, line in enumerate(lines) if line.startswith("## ")]


def order_by_weight(
    items: list[BacklogItem], weight: Callable[[BacklogItem], Weight], backlog_path: Path,
) -> list[BacklogItem]:
    """Bölüm içinde ağır madde önce; bölümler ve eşit ağırlıklı maddeler dosya sırasında."""
    if len(items) < 2:
        return list(items)
    headings = heading_lines(backlog_path)

    def section(item: BacklogItem) -> int:
        return bisect.bisect_right(headings, item["line_no"])

    position = {item["item_id"]: index for index, item in enumerate(items)}
    weights = {item["item_id"]: weight(item) for item in items}
    ordered = sorted(
        items,
        key=lambda it: (section(it), tuple(-w for w in weights[it["item_id"]]), position[it["item_id"]]),
    )
    if [it["item_id"] for it in ordered] != [it["item_id"] for it in items]:
        logger.info(
            "Backlog sıralama (bölüm içinde ağır madde önce): %s",
            ", ".join(f"{it['item_id']}{list(weights[it['item_id']])}" for it in ordered),
        )
    return ordered
