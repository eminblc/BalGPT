"""Dashboard ve backlog geçmişi için ortak biçimlendirme yardımcıları (SRP).

Saf fonksiyonlar — I/O yok, paylaşılan state yok. "Sayıyı/zamanı insan okunur
metne çevir" işleri (süre, ETA, ilerleme çubuğu, yerel saat, Markdown-güvenli
etiket) burada toplanır; komut ve bölüm modülleri yalnızca birleştirir.

Telegram Markdown v1 notu: eşleşmeyen `_`, `*`, `` ` `` karakterleri mesajı
düz metne düşürür (telegram_messenger fallback). `md_label`/`md_code`/`md_plain`
bu yüzden tanımlayıcıları (proje ID, dosya adı, agent tipi) güvenli biçimde sarar.
"""
from __future__ import annotations

import datetime as _dt
import time
from zoneinfo import ZoneInfo

_MD_SPECIALS = ("_", "*", "`", "[", "]")


def _unit(key: str, lang: str) -> str:
    from ...i18n import t

    return t(f"time.{key}", lang)


def fmt_duration(seconds: float | None, lang: str = "tr", *, coarse: bool = False) -> str:
    """Saniyeyi 'X sa Y dk' biçimine çevirir.

    coarse=True → bir dakikadan uzun sürelerde saniye gösterilmez (ETA / geri sayım
    için; '1sa 48dk 13sn' yerine '1sa 48dk').
    """
    if seconds is None:
        return "?"
    secs = max(0, int(seconds))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, s = divmod(rem, 60)
    if days:
        return f"{days}{_unit('d', lang)} {hours}{_unit('h', lang)}"
    if hours:
        return f"{hours}{_unit('h', lang)} {mins}{_unit('m', lang)}"
    if mins:
        if coarse:
            return f"{mins}{_unit('m', lang)}"
        return f"{mins}{_unit('m', lang)} {s}{_unit('s', lang)}"
    return f"{s}{_unit('s', lang)}"


def fmt_elapsed(started_at: float | None, lang: str = "tr", *, now: float | None = None) -> str:
    """Başlangıç timestamp'inden bu yana geçen süre."""
    if not started_at:
        return "?"
    return fmt_duration((now if now is not None else time.time()) - started_at, lang)


def eta_seconds(
    started_at: float | None, done: int, total: int, *, now: float | None = None
) -> float | None:
    """Doğrusal ETA: geçen süre / tamamlanan × kalan.

    None → henüz hesaplanamıyor (başlangıç yok ya da hiç iş bitmedi).
    total'e ulaşılmışsa 0.0 döner.
    """
    if not started_at or total <= 0 or done <= 0:
        return None
    if done >= total:
        return 0.0
    elapsed = (now if now is not None else time.time()) - started_at
    if elapsed <= 0:
        return None
    return elapsed / done * (total - done)


def progress_bar(done: int, total: int, width: int = 10) -> str:
    """'▓▓▓░░░░░░░ %30' — done > total ise %100'de kırpılır."""
    if total <= 0:
        return "░" * width + " %0"
    pct = max(0, min(100, int(done / total * 100)))
    filled = min(width, pct * width // 100)
    return "▓" * filled + "░" * (width - filled) + f" %{pct}"


def _tz() -> _dt.tzinfo:
    from ...config import settings

    try:
        return ZoneInfo(settings.timezone)
    except Exception:  # noqa: BLE001 — geçersiz TIMEZONE → UTC'ye düş
        return _dt.timezone.utc


def fmt_clock(ts: float | None) -> str:
    """Yerel saat 'HH:MM' (settings.timezone)."""
    if not ts:
        return "?"
    return _dt.datetime.fromtimestamp(ts, _tz()).strftime("%H:%M")


def fmt_when(ts: float | None) -> str:
    """Yerel tarih-saat 'dd.MM HH:MM' — kısa liste satırları için."""
    if not ts:
        return "?"
    return _dt.datetime.fromtimestamp(ts, _tz()).strftime("%d.%m %H:%M")


def fmt_datetime(ts: float | None) -> str:
    """Yerel tam tarih-saat 'YYYY-MM-DD HH:MM' — raporlar için."""
    if not ts:
        return "?"
    return _dt.datetime.fromtimestamp(ts, _tz()).strftime("%Y-%m-%d %H:%M")


def fmt_utc_offset(ts: float | None) -> str:
    """Yerel saat diliminin o andaki UTC farkı: '+03', '+05:30', '-04' (SLEEP-1)."""
    if not ts:
        return "?"
    raw = _dt.datetime.fromtimestamp(ts, _tz()).strftime("%z")  # '+0300'
    if len(raw) != 5:
        return raw or "?"
    return raw[:3] if raw.endswith("00") else f"{raw[:3]}:{raw[3:]}"


def tz_name() -> str:
    from ...config import settings

    return settings.timezone


def parse_iso_ts(value: object) -> float | None:
    """ISO-8601 metnini Unix timestamp'e çevirir; tz yoksa settings.timezone varsayılır."""
    if not value:
        return None
    try:
        dt = _dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz())
    return dt.timestamp()


def short_id(value: str | None, n: int = 6) -> str:
    return (value or "")[:n] or "?" * n


def truncate(text: str | None, n: int) -> str:
    s = (text or "").strip()
    return s if len(s) <= n else s[: max(1, n - 1)] + "…"


def fmt_tokens(n: int | None) -> str:
    """123456 → '123k', 1234567 → '1.2M'."""
    if n is None:
        return "?"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n // 1_000}k"
    return str(n)


def md_plain(text: object) -> str:
    """Serbest metinden Markdown v1 özel karakterlerini temizler."""
    s = str(text if text is not None else "")
    for ch in _MD_SPECIALS:
        s = s.replace(ch, "")
    return s


def md_code(text: object) -> str:
    """Kod span — her tanımlayıcı için güvenli (` karakteri ' ile değiştirilir)."""
    s = str(text if text not in (None, "") else "?").replace("`", "'")
    return f"`{s}`"


def md_label(text: object) -> str:
    """Vurgulu etiket: özel karakter yoksa *kalın*, varsa kod span."""
    s = str(text if text not in (None, "") else "?")
    if any(ch in s for ch in _MD_SPECIALS):
        return md_code(s)
    return f"*{s}*"
