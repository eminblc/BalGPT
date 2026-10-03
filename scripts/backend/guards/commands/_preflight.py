"""Komut argümanı ön doğrulaması — auth akışı (matematik/TOTP) başlamadan (SLEEP-1).

Sorun: `Perm.OWNER_TOTP` komutlarında `_text_router` argümana bakmadan
matematik + TOTP akışını başlatır; argüman ancak TOTP'den SONRA `execute()`
içinde doğrulanır. Hatalı bir argüman ("/sleep abc") böylece bir TOTP kodunu
boşa harcatır — kod aynı 30 sn penceresinde tekrar girilemediği için (replay
reddi) kullanıcı yeni kod beklemek zorunda kalır.

Çözüm (OCP): komut sınıfı isteğe bağlı `preflight(arg, lang)` metodu taşırsa
`_text_router` auth akışından ÖNCE onu çağırır. `ok=False` → mesaj gönderilir,
akış başlamaz. `ok=True` + mesaj → bilgi/önizleme gönderilir, akış başlar.
Metodu olmayan komutların davranışı değişmez. `execute()` yine kendi
doğrulamasını yapmalıdır (savunma derinliği).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    message: str = ""


_PASS = PreflightResult(ok=True)


@runtime_checkable
class ArgPreflight(Protocol):
    def preflight(self, arg: str, lang: str) -> PreflightResult:
        ...


def run_preflight(command: object | None, arg: str, lang: str) -> PreflightResult:
    """Komut `ArgPreflight` uyguluyorsa sonucu, uygulamıyorsa geçiş döndürür.

    Metot SINIF üzerinde aranır: test sahtelerinde (MagicMock) her öznitelik
    var göründüğü için örnek üzerinden bakmak sahte bir ön kontrol üretirdi.
    """
    if command is None or not callable(getattr(type(command), "preflight", None)):
        return _PASS
    result = command.preflight(arg, lang)  # type: ignore[attr-defined]
    return result if isinstance(result, PreflightResult) else _PASS


__all__ = ["PreflightResult", "ArgPreflight", "run_preflight"]
