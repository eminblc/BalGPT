"""Takvim tekrar kuralları — bir sonraki oluşum zamanının hesabı (SRP).

BUG-DATA-2: `recurring` alanı DB'ye yazılıyordu ama hiçbir yerde okunmuyordu.
Hatırlatma gönderildikten sonra etkinlik `notified=1` ile sabitleniyor,
`event_time` geçmişte kaldığı için bir daha asla tetiklenmiyordu.

Bu modül yalnızca *ne zaman* sorusunu yanıtlar; kalıcılaştırma store
katmanının (`event_reschedule`), tetikleme ise `calendar.py`'nin işidir.

Yeni tekrar tipi eklemek için (OCP): kuralı uygulayan bir sınıf yaz ve
`register_recurrence("yearly", YearlyRecurrence())` ile kaydet — buradaki
mevcut sınıfları veya registry'yi değiştirme.
"""
from __future__ import annotations

import calendar as _calendar
import datetime
import logging
import time
from typing import Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from ..config import get_settings

logger = logging.getLogger(__name__)

# Aynı etkinliği sonsuz döngüde ilerletmemek için üst sınır. Normal akışta
# tek adım yeter; bu sınır yalnızca bozuk veriye karşı emniyet kemeridir.
_MAX_ADVANCE_STEPS = 500


@runtime_checkable
class RecurrenceRule(Protocol):
    """Bir tekrar tipinin 'bundan sonraki ilk oluşum' kuralı."""

    def next_after(
        self, moment: datetime.datetime, anchor_day: int | None = None,
    ) -> datetime.datetime:
        """Verilen (timezone-aware) andan sonraki ilk oluşumu döndürür.

        `anchor_day`: etkinliğin asıl ayın günü (yalnız aylık kural kullanır;
        diğerleri yok sayar). None ise `moment.day` esas alınır.
        """
        ...


class FixedDaysRecurrence:
    """Sabit gün aralıklı tekrar (günlük, haftalık).

    Aritmetik timezone-aware datetime üzerinde yapılır; Python bunu duvar
    saati (wall clock) üzerinden uygular. Böylece DST geçişlerinde etkinlik
    "her gün 09:00" olarak kalır, saat kaymaz.
    """

    def __init__(self, days: int) -> None:
        self._days = days

    def next_after(
        self, moment: datetime.datetime, anchor_day: int | None = None,
    ) -> datetime.datetime:
        return moment + datetime.timedelta(days=self._days)


class MonthlyRecurrence:
    """Aylık tekrar — asıl gün (`anchor_day`) korunur, kısa aylarda son güne kırpılır.

    31 Ocak → 28 Şubat (artık yılda 29) → 31 Mart: kırpma yalnız o ayın oluşumunu
    etkiler, asıl gün `calendar_events.anchor_day` kolonundan gelir. Kolon boşsa
    (eski satır) `moment.day` kullanılır — eski davranış.
    """

    def next_after(
        self, moment: datetime.datetime, anchor_day: int | None = None,
    ) -> datetime.datetime:
        year = moment.year + moment.month // 12
        month = moment.month % 12 + 1
        wanted = anchor_day if anchor_day else moment.day
        day = min(wanted, _calendar.monthrange(year, month)[1])
        return moment.replace(year=year, month=month, day=day)


_RULES: dict[str, RecurrenceRule] = {
    "daily": FixedDaysRecurrence(1),
    "weekly": FixedDaysRecurrence(7),
    "monthly": MonthlyRecurrence(),
}


def register_recurrence(key: str, rule: RecurrenceRule) -> None:
    """Yeni tekrar tipini registry'ye ekle (OCP giriş noktası)."""
    _RULES[key.strip().lower()] = rule


def is_recurring(recurring: str | None) -> bool:
    """`recurring` değeri tanınan bir tekrar tipi mi?"""
    return (recurring or "").strip().lower() in _RULES


def _tz() -> datetime.tzinfo:
    """Yapılandırılmış saat dilimi; okunamazsa UTC'ye düş (hatırlatıcı akışı çökmesin)."""
    name = get_settings().timezone
    try:
        return ZoneInfo(name)
    except Exception as e:
        logger.warning("Geçersiz TIMEZONE (%s), UTC'ye düşülüyor: %s", name, e)
        return datetime.timezone.utc


def anchor_day_of(event_time: float) -> int:
    """Etkinliğin yapılandırılmış saat dilimindeki ayın günü (aylık tekrar çıpası)."""
    return datetime.datetime.fromtimestamp(event_time, _tz()).day


def next_occurrence(
    event_time: float,
    recurring: str | None,
    remind_before_minutes: int = 0,
    now: float | None = None,
    anchor_day: int | None = None,
) -> float | None:
    """`event_time`'dan sonraki ilk geçerli tekrarın Unix timestamp'i.

    Etkinlik, *hatırlatma anı* (`event_time - remind_before`) geleceğe düşene
    kadar ilerletilir. Sadece `event_time > now` kontrolü yetmez: hatırlatma
    süresi tekrar aralığından uzunsa (örn. günlük etkinlik + 2 gün önce
    hatırlat) etkinlik her dakika yeniden tetiklenirdi.

    Tanınmayan veya boş `recurring` için None döner — çağıran bunu
    "tek seferlik etkinlik" olarak yorumlar.
    """
    rule = _RULES.get((recurring or "").strip().lower())
    if rule is None:
        return None

    moment = datetime.datetime.fromtimestamp(event_time, _tz())
    now_ts = time.time() if now is None else now
    lead = max(0, remind_before_minutes) * 60

    for _ in range(_MAX_ADVANCE_STEPS):
        moment = rule.next_after(moment, anchor_day)
        ts = moment.timestamp()
        if ts - lead > now_ts:
            return ts

    logger.error(
        "Tekrar hesabı %d adımda geleceğe ulaşamadı (recurring=%s, event_time=%s)",
        _MAX_ADVANCE_STEPS, recurring, event_time,
    )
    return None


def fast_forward(
    event_time: float,
    recurring: str | None,
    now: float | None = None,
    anchor_day: int | None = None,
    grace_seconds: int = 60,
) -> tuple[float, int] | None:
    """Servis kapalıyken geçmişte kalan oluşumları atlayıp ilk güncel oluşuma sar.

    CAL-RECUR-MISSED-1: `events_due_for_reminder` yalnız `event_time > now-60`
    olanları döndürür; pencere kaçırılınca etkinlik takılıyordu. Burada
    `event_time > now - grace_seconds` olan ilk oluşuma gidilir — hatırlatma anı
    gelmiş ama etkinliği geçmemiş bir oluşum atlanmaz, olağan tarama bildirir.

    Döner: (sonraki_oluşum_ts, atlanan_oluşum_sayısı); tanınmayan tür veya
    adım sınırı aşımında None. Zaten güncel ise (ts, 0).
    """
    rule = _RULES.get((recurring or "").strip().lower())
    if rule is None:
        return None

    threshold = (time.time() if now is None else now) - grace_seconds
    moment = datetime.datetime.fromtimestamp(event_time, _tz())
    skipped = 0

    for _ in range(_MAX_ADVANCE_STEPS):
        ts = moment.timestamp()
        if ts > threshold:
            return ts, skipped
        skipped += 1
        moment = rule.next_after(moment, anchor_day)

    logger.error(
        "İleri sarma %d adımda güncele ulaşamadı (recurring=%s, event_time=%s)",
        _MAX_ADVANCE_STEPS, recurring, event_time,
    )
    return None
