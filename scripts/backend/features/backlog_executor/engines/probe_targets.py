"""EXEC-ENGINE-PROBE-1 — bağlantı beklemesinin motora özgü yoklama hedefi (OCP).

Bağlantı beklemesi (EXEC-NET-RESILIENCE-1) Bridge'in yanında "motora giden yol açık
mı?" diye bir dış uca el sıkışır. Hangi uç olduğu motorun bilgisidir: her
`EngineDescriptor` bir `ProbeTarget` taşır (`builtin.py`); yeni hedef türü = bu
dosyada yeni sınıf, yeni motor = tanımında hedef alanı. Seçim `if/else` ile yapılmaz.

  * `TlsHostTarget` — sabit bulut ucu, TCP + TLS el sıkışması (Claude, OpenAI, Google, Cursor).
  * `SettingsUrlTarget` — ayardaki URL'den türetilen uç (yerel Ollama); `http` → yalnız
    TCP, `https` → TLS.

`CurrentEngineUpstream` yoklayıcıya "koşunun ŞU ANKİ motoru"nun ucunu verir — yedek
motora geçen koşu (EXEC-ENGINE-FALLBACK-001) sonraki yoklamada yeni motorun ucunu yoklar.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Optional, Protocol
from urllib.parse import urlsplit

from .._fault_probe import UpstreamEndpoint

if TYPE_CHECKING:
    from .catalog import EngineDescriptor

_DEFAULT_PORTS = {"https": 443, "http": 80}


class ProbeTarget(Protocol):
    """Motorun yoklama hedefi — ayarlardan somut uca."""

    def endpoint(self, settings: object) -> UpstreamEndpoint: ...


@dataclass(frozen=True)
class TlsHostTarget:
    """Sabit bulut ucu: TCP + TLS el sıkışması (HTTP isteği, kimlik yok)."""

    host: str
    port: int = 443

    def endpoint(self, settings: object) -> UpstreamEndpoint:
        return UpstreamEndpoint(self.host, self.port, tls=True)


@dataclass(frozen=True)
class SettingsUrlTarget:
    """Ayardaki URL'nin ucu (ör. `ollama_base_url`); ayar boş / bozuksa `default`."""

    setting: str
    default: str

    def endpoint(self, settings: object) -> UpstreamEndpoint:
        value = getattr(settings, self.setting, None)
        parsed = self._parse(value) if isinstance(value, str) and value.strip() else None
        return parsed or self._parse(self.default)

    @staticmethod
    def _parse(url: str) -> UpstreamEndpoint | None:
        try:
            parts = urlsplit(url.strip())
            scheme = parts.scheme.lower()
            port = parts.port or _DEFAULT_PORTS.get(scheme)
        except ValueError:   # geçersiz port
            return None
        if not parts.hostname or port is None:
            return None
        return UpstreamEndpoint(parts.hostname, port, tls=scheme == "https")


class CurrentEngineUpstream:
    """Yoklayıcının hedef kaynağı: koşunun o anki motorunun ucu (her yoklamada sorulur)."""

    def __init__(self, current: Callable[[], "EngineDescriptor"], settings: object) -> None:
        self._current = current
        self._settings = settings

    def __call__(self) -> Optional[UpstreamEndpoint]:
        return self._current().probe_endpoint(self._settings)
