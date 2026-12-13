"""EXEC-LIMIT-DETECT-002 — Claude kotası dolunca koşu iptal olmaz, sıfırlanmayı bekleyip sürer.

Olay (2026-10-15/16 gecesi, my-project koşusu f5dec450): 5 saatlik kota doldu; CLI token
harcamadan "You've hit your 5-hour limit · resets …" diye çıktı, Bridge bunu
`502 empty_cli_response` döndü, executor "altyapı hatası" deyip koşuyu iptal etti —
87/147 madde bitmişti, 48'i denenmedi, 12 dal birleşemedi.

Yeni davranış (karar burada, saf — I/O yok; bekleme `FaultGate` içinde koşar):

  * Kota hatasının metninden sıfırlanma anı okunur (`parse_reset_at`): "resets 3am",
    "resets 7:30pm (Europe/Istanbul)", "resets Oct 18 at 7pm (Europe/Istanbul)".
    Bekleme = sıfırlanma − şimdi + küçük pay.
  * Saat okunamazsa `poll_seconds` (15 dk) beklenir, sonra madde yeniden denenir;
    kota sürüyorsa yeni bir bekleme açılır.
  * Toplam kota beklemesi `BACKLOG_QUOTA_WAIT_MAX_SECONDS`'i (varsayılan 6 sa) aşacaksa
    beklenmez — koşu eskisi gibi iptal edilir ve gerekçe "ne zaman yeniden başlatılabilir"i
    yazar (haftalık kota böyle davranır). 0 → bekleme yok (özellikten önceki davranış).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1,
)}

#: "resets 3am" · "resets 7:30pm" · "resets at 19:00" · "resets Oct 18 at 7pm" · "(Europe/Istanbul)"
_RESET_RE = re.compile(
    r"resets?\s+(?:at\s+)?"
    r"(?:(?P<mon>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:,?\s+at)?\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?"
    r"(?:\s*\((?P<tz>[A-Za-z_]+/[A-Za-z_/]+|UTC)\))?",
    re.IGNORECASE,
)


def parse_reset_at(text: str, now: datetime) -> datetime | None:
    """Kota iletisindeki sıfırlanma anı (`now` ile aynı saat diliminde); okunamazsa None.

    `now` saat dilimi taşımalı (aware). İletide saat dilimi yazıyorsa o kullanılır.
    Tarih yazmıyorsa `now`'dan sonraki ilk o saat alınır.
    """
    match = _RESET_RE.search(text or "")
    if match is None or now.tzinfo is None:
        return None
    hour = int(match["hour"])
    minute = int(match["minute"] or 0)
    ampm = (match["ampm"] or "").lower()
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    zone: tzinfo = now.tzinfo
    if match["tz"]:
        try:
            zone = ZoneInfo(match["tz"])
        except ZoneInfoNotFoundError:
            pass
    local_now = now.astimezone(zone)
    if match["mon"]:
        month = _MONTHS.get(match["mon"][:3].lower())
        if month is None:
            return None
        try:
            reset = local_now.replace(month=month, day=int(match["day"]), hour=hour, minute=minute, second=0, microsecond=0)
        except ValueError:
            return None
        if reset < local_now - timedelta(days=1):  # yıl dönümü: "resets Jan 2" Aralık'ta
            reset = reset.replace(year=reset.year + 1)
    else:
        reset = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if reset <= local_now:
            reset += timedelta(days=1)
    return reset.astimezone(now.tzinfo)


@dataclass(frozen=True)
class QuotaWaitConfig:
    """Kota beklemesi sınırları. Yalnız tavan ayardan gelir."""

    max_wait_seconds: float = 0.0   # 0 → bekleme yok (özellikten önceki davranış)
    poll_seconds: float = 900.0     # saat okunamazsa yeniden deneme aralığı
    margin_seconds: float = 120.0   # sıfırlanmadan sonra pay (saat yuvarlaması, saat kayması)

    @property
    def enabled(self) -> bool:
        return self.max_wait_seconds > 0

    @classmethod
    def from_settings(cls, settings: object) -> "QuotaWaitConfig":
        """`BACKLOG_QUOTA_WAIT_MAX_SECONDS`'i oku; alan yoksa / sayı değilse 0 (kapalı)."""
        raw = getattr(settings, "backlog_quota_wait_max_seconds", 0)
        valid = isinstance(raw, int) and not isinstance(raw, bool) and raw > 0
        return cls(max_wait_seconds=float(raw) if valid else 0.0)


@dataclass(frozen=True)
class QuotaPlan:
    """Kararın sonucu. `seconds` yalnız beklenecekse anlamlıdır."""

    wait: bool
    seconds: float = 0.0
    reset_at: datetime | None = None
    reason: str = ""   # iptalde gerekçeye eklenir; beklemede bildirimde gösterilir


class QuotaWaitPolicy:
    """Kota dolunca beklensin mi, ne kadar? (saf)"""

    def __init__(self, config: QuotaWaitConfig) -> None:
        self._config = config

    @property
    def config(self) -> QuotaWaitConfig:
        return self._config

    def plan(self, detail: str, now: datetime, waited_seconds: float) -> QuotaPlan:
        """Args:
            detail:         kota hatasının metni (`FailureVerdict.detail`).
            now:            şimdiki an (aware).
            waited_seconds: koşuda şimdiye dek kota için beklenen toplam süre.
        """
        cfg = self._config
        if not cfg.enabled:
            return QuotaPlan(False)
        reset_at = parse_reset_at(detail, now)
        if reset_at is not None:
            seconds = max(0.0, (reset_at - now).total_seconds()) + cfg.margin_seconds
        else:
            seconds = cfg.poll_seconds
        if waited_seconds + seconds > cfg.max_wait_seconds:
            limit = _hours(cfg.max_wait_seconds)
            when = f"{reset_at:%d.%m %H:%M}'de sıfırlanıyor" if reset_at else "ne zaman açılacağı okunamadı"
            return QuotaPlan(
                False, reset_at=reset_at,
                reason=f"Claude kotası {when} — kota beklemesi sınırını ({limit}) aşıyor; "
                       + (f"{reset_at:%d.%m %H:%M}'den sonra yeniden başlat" if reset_at else "sonra yeniden başlat"),
            )
        return QuotaPlan(True, seconds=seconds, reset_at=reset_at)


def _hours(seconds: float) -> str:
    hours = seconds / 3600
    return f"{hours:g} sa" if hours >= 1 else f"{int(round(seconds / 60))} dk"
