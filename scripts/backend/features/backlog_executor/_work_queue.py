"""EXEC-WT-1 — Worktree modunun paylaşılan iş kuyruğu + sıralı madde (⛔) kuralı.

Slotlar tek bir kuyruktan madde çeker (yük dengelenir). Kurallar (owner,
2026-09-28 — "hiçbir madde iki kez koşmaz"):

  * Kuyruk koşu başında BİR kez, ayrıştırılmış bekleyen maddelerden kurulur;
    aynı ID iki satırda geçiyorsa yalnız ilki alınır (uyarı loglanır).
  * `claim()` atomiktir (kuyruk kilidi altında pop); bir madde bir kez
    alındıktan sonra bir daha hiçbir slota verilmez.
  * EXEC-QUEUE-READY-SCAN-1 (2026-10-27): slot iş isterken kuyruğu BAŞTAN SONA tarar ve
    öncülü hazır olan İLK maddeyi alır; hazır olmayan madde yerinde kalır, kuyruğun başını
    tıkamaz (eski kural — "ikinci kez öne gelen hazır olmayan madde başa geri konup
    beklenir" — arkadaki hazır maddeleri de bekletiyordu: 2026-10-27 koşusunda 8 slotun 6'sı
    boşken öncülü bitmiş 4 madde dağıtılmadı). Kuyruk sırası korunur (öncüller önde).
  * Hazır madde yoksa ve koşan madde varsa slot bekler; bir madde bittiğinde (dalı
    birleştikten sonra — `finished()`) bekleyenler uyanır ve kuyruğu yeniden tarar: öncülü
    birleşen bağımlı iş aynı anda başlar.
  * Hazır madde yoksa ve HİÇBİR madde koşmuyorsa kalan maddeler bu koşuda atlanır
    (`skipped`, BACKLOG'a hiç dokunulmaz → deneme sayacına yazılmaz); öncülleri bu koşuda
    hiç bitmeyecek demektir (başarısız, atlandı ya da koşu dışında açık).

Öncül işaretinin tanınan biçimleri (EXEC-DEP-PHRASE-1, 2026-10-08 — executor ve
Claude oturumları maddelere "⛔ Önce X birleşmeli" yazıyordu; desen yalnız
"BİTMEDEN"i tanıdığı için bağımlı madde sıradan madde gibi koşuyor, öncülü
bulamayıp "1/3 başarısız" yazıyordu):

  * `⛔ <ID> BİTMEDEN BAŞLAMA`, `⛔ <ID1> ve <ID2> BİTMEDEN`
  * `⛔ Önce <ID> birleşmeli` (+ `birleşsin`, `bitmeli`, `bitsin`,
    `tamamlanmalı`), `⛔ Önce <ID1> + <ID2> + <ID3> birleşmeli`
  * `⛔ <ID1> ve <ID2> sonrası`

EXEC-ITEM-MODEL-1 (2026-10-26) — açık bağımlılık satırları da öncül sayılır:

  * `Bağımlılık: <ID>` (`**Bağımlılık:** …`, `Bağımlılıklar: …`, `Bağımlı: …`)
  * `depends on <ID>` / `Depends-On: <ID>`

Bu biçimlerde anahtar sözcüğün HEMEN ardından kimlik listesi gelmelidir ("Bağımlılık: yok"
öncül üretmez).

Yeni iki biçimde ⛔ ile fiil arasında YALNIZ kimlik listesi bulunabilir
(ayraç `,` `+` `/` `&` `ve`); "⛔ X kararı … deploy sonrası" gibi serbest
cümleler öncül sayılmaz.

Kuyruk kurulmadan önce madde listesi öncül sırasına konur
(`order_by_predecessors`): aynı koşudaki öncül bağımlısından önce dağıtılır,
diğer maddelerin sırası değişmez.

Öncülün hazır olup olmadığı ANA BACKLOG dosyasından okunur: `[x]` → hazır;
`[ ]` / `[~]` / `[!]` / "⏸ birleştirme bekliyor" → hazır değil; öncül dosyada
hiç yoksa (arşivlenmiş/silinmiş) hazır sayılır.
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ._formats import (
    BacklogItem,
    _TABLE_ROW_RE,
    _find_id,
    _has_digit,
    _ITEM_ID_RE,
    has_merge_marker,
)

logger = logging.getLogger(__name__)

# Kimlik listesi: "A-1", "**A-1** ve `B-2`", "A-1 + B-2 + C-3", "A-1, B-2"
_ID_TOKEN = r"[`*]*[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+[`*]*"
_ID_LIST = rf"{_ID_TOKEN}(?:\s*(?:,|\+|/|&|\bve\b)\s*{_ID_TOKEN})*"

_DEPENDENCY_PATTERNS: tuple[re.Pattern[str], ...] = (
    # "⛔ A-1 BİTMEDEN", "⛔ A-1 ve B-2 BİTMEDEN BAŞLAMA", "⛔ **A-1** BITMEDEN"
    re.compile(r"⛔\s*(?P<ids>[^⛔\n]+?)\s*B[İI]TMEDEN"),
    # "⛔ Önce A-1 birleşmeli", "⛔ **Önce A-1 + B-2 birleşmeli**"
    re.compile(
        rf"⛔\s*[`*]*\s*[ÖO]nce\s+(?P<ids>{_ID_LIST})\s+"
        r"(?:birle[şs]meli|birle[şs]sin|bitmeli|bitsin|tamamlanmal[ıi])",
        re.IGNORECASE,
    ),
    # "⛔ A-1 ve B-2 sonrası"
    re.compile(rf"⛔\s*[`*]*\s*(?P<ids>{_ID_LIST})\s+sonras[ıi]", re.IGNORECASE),
    # EXEC-ITEM-MODEL-1: "Bağımlılık: A-1", "**Bağımlı:** A-1 + B-2", "depends on A-1", "Depends-On: A-1"
    re.compile(
        r"(?:\bBa[ğg][ıi]ml[ıi]l[ıi]k(?:lar[ıi]?)?|\bBa[ğg][ıi]ml[ıi]|\bdepends[- ]on)"
        rf"\s*[`*]*\s*:?\s*[`*]*\s*(?P<ids>{_ID_LIST})",
        re.IGNORECASE,
    ),
)


def required_predecessors(text: str, own_id: str) -> list[str]:
    """Madde metnindeki ⛔ bloklarının andığı öncül ID'leri (sıralı, tekrarsız)."""
    spans: list[tuple[int, str]] = []
    for pattern in _DEPENDENCY_PATTERNS:
        spans.extend((m.start(), m.group("ids")) for m in pattern.finditer(text))
    found: list[str] = []
    for _, ids in sorted(spans):
        for id_match in _ITEM_ID_RE.finditer(ids):
            candidate = id_match.group(1)
            if _has_digit(candidate) and candidate != own_id and candidate not in found:
                found.append(candidate)
    return found


def order_by_predecessors(items: list[BacklogItem]) -> list[BacklogItem]:
    """Aynı listedeki öncülü bağımlısından önceye al; geri kalan sıra korunur.

    Kararlı topolojik sıra: maddeler sırayla gezilir, bir madde yazılmadan önce
    listede bulunan (henüz yazılmamış) öncülleri yazılır. Döngüde (A ⛔ B,
    B ⛔ A) ziyaret işareti sonsuz özyinelemeyi keser; sıra o zaman listedeki
    sıraya düşer. Listede olmayan öncül sırayı etkilemez (hazırlığı kuyrukta
    ve sıralı yolda ayrıca sorulur).
    """
    by_id = {item["item_id"]: item for item in items}
    ordered: list[BacklogItem] = []
    emitted: set[str] = set()
    visiting: set[str] = set()

    def emit(item: BacklogItem) -> None:
        item_id = item["item_id"]
        if item_id in emitted or item_id in visiting:
            return
        visiting.add(item_id)
        for pred in required_predecessors(item["text"], item_id):
            if pred in by_id:
                emit(by_id[pred])
        visiting.discard(item_id)
        emitted.add(item_id)
        ordered.append(item)

    for item in items:
        emit(item)
    return ordered


def predecessor_done(backlog_path: Path, predecessor: str) -> bool:
    """Öncül ana BACKLOG'da tamamlanmış mı? (Bulunamazsa → tamamlanmış sayılır.)"""
    try:
        lines = backlog_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        if line.startswith("- [") and _find_id(line) == predecessor:
            return line.startswith("- [x]") and not has_merge_marker(line)
        table = _TABLE_ROW_RE.match(line)
        if table and table.group(2) == predecessor:
            return False   # tablo formatında tamamlanan satır silinir
    return True


def dedupe_items(items: list[BacklogItem]) -> list[BacklogItem]:
    """Aynı item_id'nin yalnız ilk geçtiği satırı tut (uyarıyla)."""
    seen: set[str] = set()
    unique: list[BacklogItem] = []
    for item in items:
        if item["item_id"] in seen:
            logger.warning(
                "Backlog executor: %s BACKLOG'da birden çok kez geçiyor (satır %d) — "
                "yalnız ilk satır işlenecek",
                item["item_id"], item["line_no"] + 1,
            )
            continue
        seen.add(item["item_id"])
        unique.append(item)
    return unique


@dataclass
class ClaimResult:
    """`claim()` sonucu: dağıtılacak madde (yoksa None) + bu çağrıda atlananlar."""

    item: BacklogItem | None
    skipped: list[BacklogItem] = field(default_factory=list)


class WorkQueue:
    """Slotların paylaştığı tek kuyruk — madde başına en çok bir dağıtım."""

    def __init__(
        self, items: list[BacklogItem], is_ready: Callable[[BacklogItem], bool],
    ) -> None:
        self._pending: deque[BacklogItem] = deque(dedupe_items(items))
        self._is_ready = is_ready
        self._claimed: set[str] = set()
        self._waiting_logged: set[str] = set()
        self._in_flight = 0
        self._cond = asyncio.Condition()

    @property
    def claimed(self) -> frozenset[str]:
        return frozenset(self._claimed)

    def _ready(self, item: BacklogItem) -> bool:
        try:
            return bool(self._is_ready(item))
        except Exception as exc:  # noqa: BLE001
            logger.warning("WorkQueue: %s hazırlık kontrolü başarısız — %s", item["item_id"], exc)
            return False

    def _take_first_ready(self) -> BacklogItem | None:
        """Kuyruktaki öncülü hazır İLK maddeyi çıkarıp döndürür; sıra korunur."""
        for index, item in enumerate(self._pending):
            if item["item_id"] in self._claimed:
                continue
            if self._ready(item):
                del self._pending[index]
                return item
            if item["item_id"] not in self._waiting_logged:
                self._waiting_logged.add(item["item_id"])
                logger.info("WorkQueue: %s öncülü bitmedi — öncülü birleşince alınacak", item["item_id"])
        return None

    def _drop_claimed(self) -> None:
        """Savunma: kuyrukta zaten dağıtılmış kimlik kalmışsa temizle."""
        self._pending = deque(i for i in self._pending if i["item_id"] not in self._claimed)

    async def claim(self, stop: Callable[[], bool] = lambda: False) -> ClaimResult:
        """Öncülü hazır sıradaki maddeyi atomik olarak al.

        Kilit (koşul değişkeni) altında tara → hazır olanı çıkar → sahiplen tek adımdır;
        iki slot aynı maddeyi asla alamaz. Hazır madde yoksa ve bir madde koşuyorsa
        biri bitene kadar beklenir ve kuyruk yeniden taranır; hiçbir şey koşmuyorsa
        kalan maddeler bu koşuda atlanır.

        Args:
            stop: True dönerse (iptal / koşu iptali) yeni madde verilmez.
        """
        async with self._cond:
            skipped: list[BacklogItem] = []
            while not stop():
                self._drop_claimed()
                if not self._pending:
                    break
                item = self._take_first_ready()
                if item is not None:
                    self._claimed.add(item["item_id"])
                    self._in_flight += 1
                    return ClaimResult(item, skipped)
                if self._in_flight > 0:
                    await self._cond.wait()
                    continue
                while self._pending:
                    left = self._pending.popleft()
                    self._claimed.add(left["item_id"])   # bir daha dağıtılmaz
                    skipped.append(left)
                    logger.info("WorkQueue: %s öncülü bu koşuda bitmedi — atlandı", left["item_id"])
            return ClaimResult(None, skipped)

    async def finished(self, item_id: str) -> None:
        """Dağıtılan madde bitti — bekleyen slotları uyandır."""
        async with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            self._cond.notify_all()
