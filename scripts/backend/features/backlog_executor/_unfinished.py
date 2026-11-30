"""EXEC-UNFINISHED-LEDGER-1 — zincirler arası "bitmeyenler" defteri.

Sorun (2026-11-30): otomatik devam zinciri "yalnız bu zincirde tamamlanamayan N madde kaldı — aynı
zincirde yeniden denenmez" diye bitiyordu; dışlama yalnız bellekteydi (`ChainLedger._unfinished`), bu
yüzden kullanıcının başlattığı yeni koşu aynı maddeleri (tarih tetikleyicisi gelmemiş, cihaz isteyen,
kardeş depoda yapılacak, hukuk cevabı bekleyen …) yeniden seçip her biri için boşuna bir ajan oturumu
harcıyordu.

Kapsam — yalnız "denendi ama bitmedi": ajanın `STATUS: blocked` döndürdüğü madde (EXEC-ITEM-MODEL-1).
Başarısızlık kendi mekanizmasında kalır (sayaç + `[!]` 3 vuruş kilidi; başarısız madde sonraki koşuda
yine denenir, Opus'a yükselir), birleştirilemeyen dal da öyle (EXEC-ORPHAN-1 kurtarması). Defter onlara
dokunmaz, ikinci bir sayaç tutmaz.

Kayıt (proje başına `data/backlog_unfinished_<proje>.json`, atomik yazım): kimlik → neden (`engelli` /
`öncül`), ajanın gerekçesi, BACKLOG satırının özeti, deneme sayısı, ilk/son deneme, zincir kimliği,
beklenen öncüller, yeniden deneme zamanı. Satır özeti koşu (zincir + koşu sonu not analizi) bittiğinde
alınır: executor'ın kendi yazdığı not "satır değişti" sayılmaz, sonradan yapılan düzenleme sayılır.

Madde yeni koşuda yine seçilir (serbest kalır) — sırayla bakılır:
  * açıkça dahil edildi (`include_unfinished`: hepsi ya da kimlik listesi),
  * BACKLOG satırı değişti (owner / oturum notu düzenledi),
  * beklediği öncüllerin hepsi taban dala birleşti (EXEC-ITEM-DEPS-1 ile aynı ölçüt),
  * yeniden deneme zamanı geldi: ajanın gerekçesindeki ileri tarih ("tetikleyici 2026-12-04"), yoksa
    `BACKLOG_UNFINISHED_RETRY_DAYS` gün sonra (0 = zamanla serbest kalmaz).
`[x]` olan, BACKLOG'dan kalkan ya da aktif bölümden çıkan madde defterden düşer.

SRP: bu modülde BACKLOG okuma yoktur — politika saf (açık madde metinleri ve "birleşti mi?" sorusu
dışarıdan verilir), dosya yalnız :class:`UnfinishedLedgerStore`'da. Runner bağlantısı
`_unfinished_run.py`'de.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from datetime import time as dtime
from enum import Enum
from pathlib import Path

from ._auto_continue import CarriedItem

logger = logging.getLogger(__name__)

REASON_BLOCKED = "engelli"   # ajan `STATUS: blocked` döndü (tetikleyici, el, başka depo …)
REASON_WAITING = "öncül"     # ajan engelli döndü ve beyanlı öncülü henüz birleşmedi

LEDGER_VERSION = 1
_DETAIL_MAX = 300
_DAY = 86400.0

_CHECKBOX_RE = re.compile(r"^\s*-\s*\[[ ~x!]\]\s*")
_COUNTER_RE = re.compile(r"\s*\(\d+/\d+\s*başarısız\)")
_DATE_RE = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")


def line_digest(text: str) -> str:
    """BACKLOG satırının özeti — executor'ın kendi işaretleri (kutu durumu, deneme sayacı) hariç."""
    body = _COUNTER_RE.sub("", _CHECKBOX_RE.sub("", text or ""))
    normalized = " ".join(body.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _one_line(text: str) -> str:
    return " ".join((text or "").split())[:_DETAIL_MAX]


@dataclass(frozen=True)
class UnfinishedEntry:
    """Defterin bir satırı."""

    item_id: str
    reason: str                       # REASON_BLOCKED | REASON_WAITING
    detail: str                       # ajanın gerekçesi (tek satır)
    line_hash: str                    # deftere yazıldığı andaki BACKLOG satırı özeti
    attempts: int                     # kaç kez denenip bitmedi
    first_seen: float
    last_attempt: float
    chain_id: str
    waiting_on: tuple[str, ...] = ()  # REASON_WAITING: birleşmesi beklenen öncüller
    retry_after: float | None = None  # bu andan sonra yeniden seçilir (None = zamanla serbest kalmaz)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["waiting_on"] = list(self.waiting_on)
        return data

    @classmethod
    def from_dict(cls, item_id: str, data: Mapping) -> "UnfinishedEntry":
        retry = data.get("retry_after")
        return cls(
            item_id=item_id,
            reason=str(data.get("reason") or REASON_BLOCKED),
            detail=str(data.get("detail") or ""),
            line_hash=str(data.get("line_hash") or ""),
            attempts=int(data.get("attempts") or 1),
            first_seen=float(data.get("first_seen") or 0.0),
            last_attempt=float(data.get("last_attempt") or 0.0),
            chain_id=str(data.get("chain_id") or ""),
            waiting_on=tuple(str(dep) for dep in data.get("waiting_on") or ()),
            retry_after=float(retry) if retry is not None else None,
        )


@dataclass(frozen=True)
class IncludeSpec:
    """Kullanıcının açıkça dahil ettikleri: hepsi ya da kimlik listesi."""

    everything: bool = False
    ids: frozenset[str] = frozenset()

    @classmethod
    def parse(cls, value: object) -> "IncludeSpec":
        """`true` → hepsi; liste ya da virgüllü metin → o kimlikler; `false`/boş → hiçbiri."""
        if value is True:
            return cls(everything=True)
        if isinstance(value, str):
            value = value.split(",")
        if isinstance(value, (list, tuple, set, frozenset)):
            ids = frozenset(str(v).strip().upper() for v in value if str(v).strip())
            return cls(ids=ids)
        return cls()

    @property
    def active(self) -> bool:
        return self.everything or bool(self.ids)

    def covers(self, item_id: str) -> bool:
        return self.everything or item_id in self.ids

    def to_payload(self) -> bool | list[str]:
        return True if self.everything else sorted(self.ids)


@dataclass(frozen=True)
class BlockedReport:
    """Bu koşuda engelli dönen bir madde: gerekçe + beyanlı bağımlılıkları."""

    reason: str
    dependencies: tuple[str, ...] = ()

    @classmethod
    def from_payload(cls, data: object) -> "BlockedReport":
        if isinstance(data, Mapping):
            return cls(str(data.get("reason") or ""), tuple(data.get("dependencies") or ()))
        return cls(str(data or ""))

    def to_payload(self) -> dict:
        return {"reason": self.reason, "dependencies": list(self.dependencies)}


class ReleaseReason(str, Enum):
    """Defterdeki madde neden yeniden seçilebilir."""

    INCLUDED = "açıkça dahil"
    LINE_CHANGED = "satır değişti"
    DEPENDENCY_MERGED = "öncül birleşti"
    RETRY_DUE = "yeniden deneme zamanı"


def _describe(pairs: list[tuple[str, str]], limit: int) -> str:
    shown = ", ".join(f"{item_id} ({label})" for item_id, label in pairs[:limit])
    rest = len(pairs) - limit
    return f"{shown} … +{rest}" if rest > 0 else shown


@dataclass(frozen=True)
class Deferral:
    """Değerlendirme sonucu: bu koşuda dışarıda kalanlar + serbest kalanlar (nedeniyle)."""

    deferred: Mapping[str, UnfinishedEntry] = field(default_factory=dict)
    released: Mapping[str, ReleaseReason] = field(default_factory=dict)

    @property
    def ids(self) -> frozenset[str]:
        return frozenset(self.deferred)

    def carried(self) -> dict[str, CarriedItem]:
        """Zincire verilecek biçim (`ChainLedger` dışlar, kalanlar listesinde nedeniyle gösterir)."""
        return {item_id: CarriedItem(entry.reason, entry.waiting_on) for item_id, entry in self.deferred.items()}

    def describe(self, limit: int = 15) -> str:
        """"A-1 (engelli), B-2 (öncül) … +3" — Telegram ve plan çıktısı için."""
        return _describe([(item_id, entry.reason) for item_id, entry in self.deferred.items()], limit)

    def to_list(self) -> list[dict]:
        return [
            {"item_id": e.item_id, "reason": e.reason, "detail": e.detail, "attempts": e.attempts,
             "last_attempt": e.last_attempt, "retry_after": e.retry_after, "waiting_on": list(e.waiting_on)}
            for e in self.deferred.values()
        ]


class UnfinishedPolicy:
    """Saf karar: hangi madde dışarıda kalır, koşu sonunda defter nasıl güncellenir."""

    def __init__(self, retry_days: int) -> None:
        self._retry_days = max(0, int(retry_days))

    def evaluate(
        self,
        entries: Mapping[str, UnfinishedEntry],
        open_texts: Mapping[str, str],
        is_merged: Callable[[str], bool],
        now: float,
        include: IncludeSpec,
    ) -> Deferral:
        """Açık maddelerden defterde olanları dışla; serbest kalanları nedeniyle ayır.

        `open_texts`: BACKLOG'daki açık (`- [ ]`, aktif bölüm) maddeler → satır metni.
        """
        deferred: dict[str, UnfinishedEntry] = {}
        released: dict[str, ReleaseReason] = {}
        for item_id, entry in entries.items():
            text = open_texts.get(item_id)
            if text is None:
                continue
            why = self._release_reason(entry, text, is_merged, now, include)
            if why is None:
                deferred[item_id] = entry
            else:
                released[item_id] = why
        return Deferral(deferred, released)

    @staticmethod
    def _release_reason(
        entry: UnfinishedEntry, text: str, is_merged: Callable[[str], bool], now: float, include: IncludeSpec,
    ) -> ReleaseReason | None:
        if include.covers(entry.item_id):
            return ReleaseReason.INCLUDED
        if line_digest(text) != entry.line_hash:
            return ReleaseReason.LINE_CHANGED
        if entry.waiting_on and all(is_merged(dep) for dep in entry.waiting_on):
            return ReleaseReason.DEPENDENCY_MERGED
        if entry.retry_after is not None and now >= entry.retry_after:
            return ReleaseReason.RETRY_DUE
        return None

    def settle(
        self,
        entries: Mapping[str, UnfinishedEntry],
        blocked: Mapping[str, BlockedReport],
        open_texts: Mapping[str, str],
        is_merged: Callable[[str], bool],
        now: float,
        chain_id: str,
    ) -> dict[str, UnfinishedEntry]:
        """Koşu sonu: kapanan maddeler düşer, bu koşuda engelli dönüp hâlâ açık olanlar yazılır."""
        kept = {item_id: entry for item_id, entry in entries.items() if item_id in open_texts}
        for item_id, report in blocked.items():
            text = open_texts.get(item_id)
            if text is None:
                kept.pop(item_id, None)
                continue
            previous = entries.get(item_id)
            waiting = tuple(dep for dep in report.dependencies if not is_merged(dep))
            kept[item_id] = UnfinishedEntry(
                item_id=item_id,
                reason=REASON_WAITING if waiting else REASON_BLOCKED,
                detail=_one_line(report.reason),
                line_hash=line_digest(text),
                attempts=(previous.attempts if previous else 0) + 1,
                first_seen=previous.first_seen if previous else now,
                last_attempt=now,
                chain_id=chain_id,
                waiting_on=waiting,
                retry_after=self._retry_after(report.reason, now),
            )
        return kept

    def _retry_after(self, reason: str, now: float) -> float | None:
        """Gerekçedeki en yakın ileri tarih ("tetikleyici 2026-12-04"); yoksa süre sınırı."""
        today = date.fromtimestamp(now)
        future = sorted(
            day for day in (self._parse_date(m) for m in _DATE_RE.finditer(reason or ""))
            if day is not None and day > today
        )
        if future:
            return datetime.combine(future[0], dtime.min).timestamp()
        return now + self._retry_days * _DAY if self._retry_days > 0 else None

    @staticmethod
    def _parse_date(match: re.Match) -> date | None:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None


class UnfinishedLedgerStore:
    """Defter dosyası: okunamazsa boş sayılır (uyarıyla), yazım atomik, boş defter dosya bırakmaz."""

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> dict[str, UnfinishedEntry]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.warning("Bitmeyenler defteri okunamadı (%s): %s — boş sayıldı", self._path, exc)
            return {}
        items = raw.get("items") if isinstance(raw, dict) else None
        if not isinstance(items, dict):
            return {}
        return {item_id: UnfinishedEntry.from_dict(item_id, data) for item_id, data in items.items()
                if isinstance(data, Mapping)}

    def save(self, entries: Mapping[str, UnfinishedEntry]) -> None:
        if not entries:
            self._path.unlink(missing_ok=True)
            return
        payload = {"version": LEDGER_VERSION,
                   "items": {item_id: entry.to_dict() for item_id, entry in sorted(entries.items())}}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self._path)
