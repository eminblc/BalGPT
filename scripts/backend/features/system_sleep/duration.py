"""Uyku süresi ayrıştırma — `/sleep` argümanı → dakika (SLEEP-1, SRP).

Kabul edilen biçimler (büyük/küçük harf duyarsız, boşluk serbest):
  60        → 60 dk   (birimsiz = dakika)
  30dk      → 30 dk   (dk | d | dak | dakika | m | min)
  1s        → 60 dk   (s | sa | saat | h)
  1s30dk    → 90 dk   (birden çok parça — her parça birim taşımak zorunda)

Saniye birimi bilinçli olarak YOK: "1s" owner'in kullanımında 1 saattir.
Sınırlar: `SLEEP_MIN_MINUTES`–`SLEEP_MAX_MINUTES` (1–720 dk = en çok 12 saat).

Hata, kullanıcıya gidecek metni değil i18n anahtarını taşır — metni komut
katmanı `t()` ile üretir.
"""
from __future__ import annotations

import re

SLEEP_MIN_MINUTES = 1
SLEEP_MAX_MINUTES = 720

_UNIT_MINUTES: dict[str, int] = {
    "dk": 1, "d": 1, "dak": 1, "dakika": 1, "m": 1, "min": 1,
    "s": 60, "sa": 60, "saat": 60, "h": 60,
}

# Ayrıştırmadan önceki uzunluk tavanı.
_MAX_ARG_LEN = 32
_MAX_NUMBER_DIGITS = 5

# Tek parça: "<sayı><boşluk?><birim?>". Niceleyiciler iç içe değil ve sınıfları ayrık — eşleşme
# doğrusal (S5852). Eski `^(?:\s*\d{1,5}\s*[a-z]*\s*)+$` deseni bir rakam dizisini parçalara
# bölmenin bütün yollarını deniyordu; 31 rakam + geçersiz son karakter dakikalarca sürüyordu.
_PART_RE = re.compile(r"(\d+)\s*([a-zçğıöşü]*)", re.IGNORECASE)


def _split_parts(text: str) -> list[tuple[str, str]] | None:
    """Metni ardışık "<sayı><birim?>" parçalarına böler; aralarında yalnız boşluk olabilir.

    Parçalar arasında başka karakter, 5 haneden uzun sayı ya da hiç parça yoksa None.
    """
    parts: list[tuple[str, str]] = []
    pos = 0
    for match in _PART_RE.finditer(text):
        if text[pos:match.start()].strip() or len(match.group(1)) > _MAX_NUMBER_DIGITS:
            return None
        parts.append((match.group(1), match.group(2)))
        pos = match.end()
    if text[pos:].strip():
        return None
    return parts


class SleepDurationError(Exception):
    """Geçersiz süre — `key` i18n anahtarı, `params` interpolasyon değerleri."""

    def __init__(self, key: str, params: dict | None = None) -> None:
        self.key = key
        self.params = dict(params or {})
        super().__init__(f"{key} {self.params}")


class SleepDurationParser:
    """`/sleep` argümanını dakikaya çevirir ve sınırları uygular."""

    def __init__(
        self,
        min_minutes: int = SLEEP_MIN_MINUTES,
        max_minutes: int = SLEEP_MAX_MINUTES,
    ) -> None:
        self._min = min_minutes
        self._max = max_minutes

    @property
    def min_minutes(self) -> int:
        return self._min

    @property
    def max_minutes(self) -> int:
        return self._max

    def parse(self, arg: str) -> int:
        """Dakika döndürür; biçim ya da sınır hatasında `SleepDurationError`."""
        text = (arg or "").strip()
        parts = _split_parts(text) if text and len(text) <= _MAX_ARG_LEN else None
        if not parts:
            raise self._format_error()

        total = 0
        for number, unit in parts:
            unit_key = unit.casefold()
            if not unit_key and len(parts) > 1:
                # "1 30" belirsiz — çok parçalı yazımda her parça birim taşır.
                raise self._format_error()
            factor = _UNIT_MINUTES.get(unit_key or "dk")
            if factor is None:
                raise self._format_error()
            total += int(number) * factor

        if not (self._min <= total <= self._max):
            raise SleepDurationError(
                "sleep.err_range",
                {"minutes": total, "min": self._min, "max": self._max},
            )
        return total

    def _format_error(self) -> SleepDurationError:
        return SleepDurationError("sleep.err_format", {"min": self._min, "max": self._max})
