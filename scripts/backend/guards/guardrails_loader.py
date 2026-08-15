"""GUARDRAILS.md okuyucu — yasak komut token'ları ve kategori özetleri.

Modül, proje kökündeki GUARDRAILS.md dosyasını ayrıştırarak iki yardımcı çıktı üretir:

  - load_hint_words()       : bash bloklarındaki ilk token'lar (ön filtre için)
  - load_category_summaries(): KATEGORİ başlıklarının kısa listesi (LLM prompt'a eklemek için)

Her iki fonksiyon try/except ile sarılıdır; dosya okunamazsa
sırasıyla frozenset() ve "" döner — çağıran kodu kırmaz.

Sonuçlar `_GuardrailsCache` içinde dosya damgasına göre saklanır (IMP-5):
`features/terminal.py::is_dangerous` her shell komutunda `load_hint_words()`
çağırıyor ve her çağrıda ~90 KB'lık dosya baştan okunup ayrıştırılıyordu.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable, TypeVar, cast

logger = logging.getLogger(__name__)

# GUARDRAILS.md proje kökünde: scripts/backend/guards/ → ../../.. → proje kökü
_GUARDRAILS_PATH = Path(__file__).parents[3] / "GUARDRAILS.md"

_T = TypeVar("_T")

# Dosya kimliği: (yol, mtime_ns, boyut) — bu üçlü değişmediyse içerik de aynıdır.
_Stamp = tuple[str, int, int]


class _GuardrailsCache:
    """GUARDRAILS.md ayrıştırma sonuçlarını dosya damgasına göre saklar (IMP-5).

    Her `resolve()` çağrısında yalnızca ucuz bir `stat()` yapılır; damga
    (yol + mtime_ns + boyut) değişmediyse bellekteki sonuç döner. Damga
    değiştiğinde dosya yeniden okunur ve tüm ayrıştırma sonuçları düşer —
    böylece GUARDRAILS.md servisi yeniden başlatmadan güncellenebilir,
    yasak listesi bayatlamaz.

    Ayrıştırıcılar dışarıdan verilir (`parser` argümanı): yeni bir türetilmiş
    çıktı eklemek bu sınıfı değiştirmeyi gerektirmez (OCP).

    Kilit kullanılmaz: eşzamanlı iki çağrı en fazla aynı metni iki kez
    ayrıştırır; dict ataması CPython'da atomik olduğu için sonuç bozulmaz.
    """

    def __init__(self) -> None:
        self._stamp: _Stamp | None = None
        self._text: str = ""
        self._parsed: dict[str, object] = {}

    def resolve(self, path: Path, key: str, parser: Callable[[str], _T]) -> _T:
        """`key` adlı ayrıştırma sonucunu döndürür; gerekiyorsa dosyayı okur.

        Raises:
            OSError: dosya yoksa/okunamıyorsa — çağıran fallback uygular.
        """
        st = path.stat()
        stamp: _Stamp = (str(path), st.st_mtime_ns, st.st_size)
        if stamp != self._stamp:
            self._text = path.read_text(encoding="utf-8")
            self._stamp = stamp
            self._parsed.clear()
            logger.debug("GUARDRAILS.md yeniden okundu: %s", path)
        if key not in self._parsed:
            self._parsed[key] = parser(self._text)
        return cast(_T, self._parsed[key])


_CACHE = _GuardrailsCache()


def _parse_hint_words(text: str) -> frozenset[str]:
    """```bash bloklarındaki satırların ilk token'larını çıkarır."""
    words: set[str] = set()
    in_bash = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "```bash":
            in_bash = True
            continue
        if in_bash and stripped == "```":
            in_bash = False
            continue
        if in_bash and stripped and not stripped.startswith("#"):
            first_token = stripped.split()[0].lower()
            if first_token:
                words.add(first_token)
    logger.debug("GUARDRAILS hint words yüklendi: %d token", len(words))
    return frozenset(words)


def _parse_category_summaries(text: str) -> str:
    """`## KATEGORİ` başlıklarını satır listesine dönüştürür."""
    lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("## KATEGORİ") and " — " in line:
            summary = line.removeprefix("## KATEGORİ").strip()
            lines.append(summary)
    logger.debug("GUARDRAILS kategori özetleri yüklendi: %d kategori", len(lines))
    return "\n".join(lines)


def load_hint_words() -> frozenset[str]:
    """GUARDRAILS.md içindeki ```bash blokları ilk token'larını döndürür.

    Her bash bloğundaki her satırın ilk kelimesi (# ile başlayanlar atlanır)
    küçük harfe çevrilip frozenset'e eklenir. LLM API çağrısı öncesi hızlı
    ön filtre ve `is_dangerous()` denetimi olarak kullanılır.

    Sonuç önbelleklidir; dosya diskte değiştiğinde otomatik tazelenir.
    """
    try:
        return _CACHE.resolve(_GUARDRAILS_PATH, "hint_words", _parse_hint_words)
    except Exception as exc:
        logger.warning("GUARDRAILS.md hint words yüklenemedi: %s", exc)
        return frozenset()


def load_category_summaries() -> str:
    """GUARDRAILS.md'deki KATEGORİ başlıklarını satır listesi olarak döndürür.

    Örnek çıktı:
        1 — Sistem Kapatma / Yeniden Başlatma
        2 — Dosya Sistemi Silme / Üzerine Yazma
        ...

    LLM sistem prompt'una bağlam olarak eklenir.
    Sonuç önbelleklidir; dosya diskte değiştiğinde otomatik tazelenir.
    """
    try:
        return _CACHE.resolve(_GUARDRAILS_PATH, "categories", _parse_category_summaries)
    except Exception as exc:
        logger.warning("GUARDRAILS.md kategori özetleri yüklenemedi: %s", exc)
        return ""
