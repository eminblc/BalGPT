"""EXEC-ITEM-DEPS-1 — bağımlı maddelerin beyanı ve çözümü (saf; I/O yok).

Sorun: worktree kipi maddeleri paralel dağıtır; bir madde başka bir maddenin kodunu bekliyorsa
ve o kod taban dala henüz girmediyse ajan aradığını bulamaz, `STATUS: blocked` döner — ajan
boşa harcanır. Çözüm: bağımlılığı beyanlı madde, bağımlı olduğu madde taban dala BİRLEŞENE dek
slot almaz. "Bitti" yetmez; sorun kodun dalda olmamasıdır (`[x]` birleşmeden yazılmaz).

Beyan biçimleri (`declared_dependencies`):

  * Etiket: `[after:A-1,B-2]` — sözdizimi `_after_tag.py`, `BacklogItem["after"]`.
  * Kalıp: "Ön koşul: `A-1`" / "Depends on: `A-1`" — ters tırnaklı, biçimi geçerli kimlik.
    Serbest metin tahmini yapılmaz: "Ön koşul: owner'in onayı" bağımlılık üretmez (o metin
    `routing/triggers.py` ipucuna kalır, karar ajanındır).
  * Eski biçimler (`required_predecessors`): `⛔ X BİTMEDEN`, `⛔ Önce X birleşmeli`,
    `⛔ X sonrası`, `Bağımlılık: X`, `depends on X` (EXEC-DEP-PHRASE-1, EXEC-ITEM-MODEL-1).

Çözüm tablosu (`DependencyResolver.verdict`) — bağımlı olunan kimlik:

  | durum                                         | sonuç                           |
  |-----------------------------------------------|---------------------------------|
  | `[x]` ya da dosyada yok (arşivlenmiş)          | engel değil                     |
  | aynı koşuda seçilmiş, henüz birleşmemiş        | bekle (slot almaz)              |
  | açık ama bu koşuda seçilmemiş                  | ajan başlatmadan engelli        |
  | aynı koşuda başarısız / engelli / birleşmemiş  | ajan başlatmadan engelli (geçişli) |
  | döngü (kendine bağımlılık dahil)               | koşu başında engelli, koşu sürer |

Bu modül seri ve worktree kiplerinin ORTAK çözücüsüdür. Birleşme durumu dışarıdan çağrılabilir
olarak verilir (`is_merged`); dosya okuma `_work_queue.BacklogMergeState`, kayıt ve ilerleme
`_dependency_run.DependencyRun`'dadır.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass

from ._formats import _ITEM_ID_RE, BacklogItem, _has_digit

# Kimlik listesi: "A-1", "**A-1** ve `B-2`", "A-1 + B-2 + C-3", "A-1, B-2"
_ID_TOKEN = r"[`*]*[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+[`*]*"
_ID_LIST = rf"{_ID_TOKEN}(?:\s*(?:,|\+|/|&|\bve\b)\s*{_ID_TOKEN})*"

_DEPENDENCY_PATTERNS: tuple[re.Pattern[str], ...] = (
    # "⛔ A-1 BİTMEDEN", "⛔ A-1 ve B-2 BİTMEDEN BAŞLAMA", "⛔ **A-1** BITMEDEN"
    # Kimlikler `_ids_in` ile ayıklanır; çevredeki boşluk desende değil orada elenir — eski
    # `⛔\s*(?P<ids>[^⛔\n]+?)\s*BİTMEDEN` üç belirsiz niceleyiciyle kübik süreye giriyordu (S8786).
    re.compile(r"⛔(?P<ids>[^⛔\n]*?)B[İI]TMEDEN"),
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

# EXEC-ITEM-DEPS-1: "Ön koşul: `A-1`", "**Ön koşullar:** `A-1` ve `B-2`", "Depends on: `A-1`".
# Anahtar büyük/küçük harf duyarsız; kimlik duyarlı ve ters tırnak ZORUNLU.
_TICKED_ID = r"`[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+`"
_PREREQUISITE_RE = re.compile(
    r"(?i:(?<!\w)(?:[ÖO]n\s*ko[şs]ul(?:lar[ıi]?)?|depends[- ]on))\*{0,2}\s*:\s*\*{0,2}\s*"
    rf"(?P<ids>{_TICKED_ID}(?:\s*(?:,|\+|/|&|(?i:\b(?:ve|and)\b))\s*{_TICKED_ID})*)"
)


def _ids_in(fragment: str) -> list[str]:
    return [m.group(1) for m in _ITEM_ID_RE.finditer(fragment) if _has_digit(m.group(1))]


def required_predecessors(text: str, own_id: str) -> list[str]:
    """Madde metnindeki ⛔ bloklarının ve `Bağımlılık:` satırlarının andığı öncüller (sıralı, tekrarsız)."""
    spans: list[tuple[int, str]] = []
    for pattern in _DEPENDENCY_PATTERNS:
        spans.extend((m.start(), m.group("ids")) for m in pattern.finditer(text))
    found: list[str] = []
    for _, ids in sorted(spans):
        for candidate in _ids_in(ids):
            if candidate != own_id and candidate not in found:
                found.append(candidate)
    return found


def prerequisite_ids(text: str) -> list[str]:
    """`Ön koşul:` / `Depends on:` kalıbının ters tırnakla andığı kimlikler (kendisi dahil)."""
    found: list[str] = []
    for match in _PREREQUISITE_RE.finditer(text):
        found.extend(i for i in _ids_in(match.group("ids")) if i not in found)
    return found


def declared_dependencies(item: BacklogItem) -> list[str]:
    """Maddenin bütün beyanlı bağımlılıkları (sıralı, tekrarsız).

    Etiket ve `Ön koşul:` kalıbında madde kendini anarsa liste onu da içerir: kendine bağımlılık
    döngüdür (`find_cycles`). Eski biçimler kendini saymaz (bugünkü davranış).
    """
    text = item["text"]
    merged = [*item.get("after", ()), *prerequisite_ids(text), *required_predecessors(text, item["item_id"])]
    return list(dict.fromkeys(merged))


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
        for pred in declared_dependencies(item):
            if pred in by_id:
                emit(by_id[pred])
        visiting.discard(item_id)
        emitted.add(item_id)
        ordered.append(item)

    for item in items:
        emit(item)
    return ordered


def find_cycles(graph: Mapping[str, Sequence[str]]) -> dict[str, tuple[str, ...]]:
    """Döngüye giren her düğüm → döngünün yolu (`("A", "B", "A")`). Kendine kenar da döngüdür.

    Tarjan'ın güçlü bağlı bileşenleri: bir düğüm ancak kendisine dönen bir yol varsa işaretlenir;
    döngüye yalnız BAĞIMLI olan madde döngüde sayılmaz (o, geçişli engel olur).
    """
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    cycles: dict[str, tuple[str, ...]] = {}

    def component_path(component: list[str]) -> tuple[str, ...]:
        members = set(component)
        path = [component[-1]]
        while True:
            options = [d for d in graph.get(path[-1], ()) if d in members]
            step = next((d for d in options if d not in path), path[0])
            path.append(step)
            if step == path[0]:
                return tuple(path)

    def visit(node: str) -> None:
        index[node] = low[node] = len(index)
        stack.append(node)
        on_stack.add(node)
        for dep in graph.get(node, ()):
            if dep not in graph:
                continue
            if dep not in index:
                visit(dep)
                low[node] = min(low[node], low[dep])
            elif dep in on_stack:
                low[node] = min(low[node], index[dep])
        if low[node] != index[node]:
            return
        component: list[str] = []
        while True:
            member = stack.pop()
            on_stack.discard(member)
            component.append(member)
            if member == node:
                break
        if len(component) > 1 or node in graph.get(node, ()):
            path = component_path(component)
            cycles.update(dict.fromkeys(component, path))

    for node in graph:
        if node not in index:
            visit(node)
    return cycles


@dataclass(frozen=True)
class DependencyVerdict:
    """Bir maddenin o anki durumu: engelli (`blocked` dolu), bekliyor ya da hazır."""

    waiting_on: tuple[str, ...] = ()
    blocked: str = ""

    @property
    def ready(self) -> bool:
        return not self.blocked and not self.waiting_on


class DependencyResolver:
    """Koşunun bağımlılık çözücüsü — modül başındaki tablonun tek uygulaması.

    Args:
        items:     Koşuda seçilen maddeler.
        is_merged: Kimlik taban dala birleşmiş mi (`[x]` ya da dosyada yok)?
        in_run:    Madde listesinde olmayıp bu koşuda birleşmesi beklenen kimlikler
                   (sahiplenilen dallar, EXEC-ORPHAN-1).
        unmerged:  Koşu başlamadan "birleşmedi" sayılanlar (zincirde denenip bitmeyenler).
    """

    def __init__(
        self,
        items: Iterable[BacklogItem],
        is_merged: Callable[[str], bool],
        *,
        in_run: Iterable[str] = (),
        unmerged: Iterable[str] = (),
    ) -> None:
        items = list(items)
        self._deps: dict[str, tuple[str, ...]] = {
            item["item_id"]: tuple(declared_dependencies(item)) for item in items
        }
        self._invalid: dict[str, tuple[str, ...]] = {
            item["item_id"]: tuple(item["after_invalid"]) for item in items if item.get("after_invalid")
        }
        self._is_merged = is_merged
        self._in_run = set(self._deps) | set(in_run)
        self._unmerged = set(unmerged)
        self._cycles = find_cycles({i: [d for d in deps if d in self._deps] for i, deps in self._deps.items()})
        self._waited: set[str] = set()

    @property
    def has_dependencies(self) -> bool:
        return any(self._deps.values()) or bool(self._invalid)

    @property
    def waited(self) -> frozenset[str]:
        """Şimdiye dek bağımlılığını beklemek zorunda kalmış maddeler."""
        return frozenset(self._waited)

    def dependencies_of(self, item_id: str) -> tuple[str, ...]:
        return self._deps.get(item_id, ())

    def mark_unmerged(self, item_id: str) -> None:
        """Madde bu koşuda taban dala girmeyecek (başarısız / engelli / atlandı / birleşemedi)."""
        self._unmerged.add(item_id)

    def verdict(self, item_id: str) -> DependencyVerdict:
        reason = self._block_reason(item_id)
        if reason:
            return DependencyVerdict(blocked=reason)
        waiting = tuple(dep for dep in self.dependencies_of(item_id) if not self._is_merged(dep))
        if waiting:
            self._waited.add(item_id)
        return DependencyVerdict(waiting_on=waiting)

    def waiting_map(self, item_ids: Iterable[str]) -> dict[str, list[str]]:
        """Beklemedeki maddeler → bekledikleri kimlikler (ilerleme dosyasının `waiting_on`'u)."""
        waiting: dict[str, list[str]] = {}
        for item_id in item_ids:
            on = self.verdict(item_id).waiting_on
            if on:
                waiting[item_id] = list(on)
        return waiting

    def _block_reason(self, item_id: str) -> str:
        """Madde bu koşuda çalışamayacaksa neden; yoksa "". Döngü üyeleri önce elenir, özyineleme biter."""
        cycle = self._cycles.get(item_id)
        if cycle:
            return f"bağımlılık döngüsü: {' → '.join(cycle)}"
        invalid = self._invalid.get(item_id)
        if invalid:
            return f"[after] etiketinde geçersiz kimlik: {', '.join(invalid)}"
        for dep in self.dependencies_of(item_id):
            if self._is_merged(dep):
                continue
            if dep in self._unmerged:
                return f"{dep} birleşmedi"
            if dep not in self._in_run:
                return f"{dep} açık ama bu koşuda seçilmedi (prefix süzgeci, ertelenmiş bölüm ya da adet sınırı)"
            upstream = self._block_reason(dep)
            if upstream:
                return f"{dep} birleşmedi ← {upstream}"
        return ""


def limit_items(
    items: list[BacklogItem],
    max_items: int,
    is_merged: Callable[[str], bool],
    unmerged: Collection[str] = (),
) -> list[BacklogItem]:
    """Adet sınırı: ajan alacak maddeleri sayar, ajan harcamayacak engelli madde sınırı yemez.

    Sıra `order_by_predecessors`'tan geçtiği için öncül bağımlısından önce gelir: sınır, seçilen
    bir maddenin öncülünü kesip atamaz.
    """
    resolver = DependencyResolver(items, is_merged, unmerged=unmerged)
    if not resolver.has_dependencies:
        return items[:max_items]
    limited: list[BacklogItem] = []
    taken = 0
    for item in items:
        if not resolver.verdict(item["item_id"]).blocked:
            if taken >= max_items:
                break
            taken += 1
        limited.append(item)
    return limited
