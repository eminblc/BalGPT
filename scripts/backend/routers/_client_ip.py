"""İstemci IP'si çözümlemesinin TEK kaynağı (SEC-CLIENT-IP-HELPER-1).

Kural (SEC-SKILL-P16A-015 / security): `CF-Connecting-IP` başlığı yalnız ham TCP
peer loopback iken — yani istek yerel `cloudflared` tünelinden geliyorsa —
güvenilirdir. Origin'e doğrudan ulaşan bir istemci (servis 0.0.0.0'a bağlanabilir,
guard sırası `cf_guard`'dan önce olabilir) başlığı kendisi yazabilir; bu durumda
başlık yok sayılır ve anahtar ham peer'ın kendisidir. Böylece sahte başlıkla başka
bir IP (sahibin IP'si dahil) ban/limit tablosuna düşürülemez ya da kendi IP'si
limitten gizlenemez.

Ham peer, `RawPeerCaptureMiddleware`'in (`_cf_guard.py`) `ProxyHeadersMiddleware`
mutasyonundan ÖNCE `scope["raw_client"]`'a kopyaladığı değerdir; middleware'siz
(test/standalone) kurulumda `request.client.host`'a düşülür.

Bu modül rate-limit/ban/kilit ANAHTARI üreten çağıranlar içindir. Yalnız
görüntüleme metni üreten `remote_cc/_request_meta.py::client_ip` bilerek ayrıdır.
"""
from __future__ import annotations

from ..guards.localhost_guard import _is_loopback_ip

_UNKNOWN = "?"
_CF_HEADER = "cf-connecting-ip"


def raw_peer(request) -> str | None:
    """Ham TCP peer; `scope["raw_client"]` yoksa `request.client.host`, o da yoksa `None`."""
    scope = getattr(request, "scope", None)
    raw_client = scope.get("raw_client") if isinstance(scope, dict) else None
    if raw_client:
        return raw_client[0]
    client = getattr(request, "client", None)
    return getattr(client, "host", None)


def is_trusted_edge_peer(peer: str | None) -> bool:
    """Ham peer yerel tünel (loopback) mü? Yalnız o zaman CF başlıklarına güvenilir."""
    return bool(peer) and _is_loopback_ip(peer)


def edge_headers_trusted(request) -> bool:
    """Bu istekte Cloudflare'in eklediği başlıklara (`CF-Connecting-IP`, `CF-IPCountry`) güvenilir mi?"""
    return is_trusted_edge_peer(raw_peer(request))


def trusted_client_ip(headers, peer: str | None) -> str:
    """Ham `peer` ve başlıklardan anahtar IP'si (HTTP ve WebSocket çağıranlar için ortak çekirdek)."""
    if not peer:
        return _UNKNOWN
    if is_trusted_edge_peer(peer):
        return headers.get(_CF_HEADER) or peer
    return peer


def client_ip(request) -> str:
    """İstekten güvenilir istemci IP'si; çözülemezse `"?"`."""
    return trusted_client_ip(getattr(request, "headers", None) or {}, raw_peer(request))


__all__ = ["client_ip", "edge_headers_trusted", "is_trusted_edge_peer", "raw_peer", "trusted_client_ip"]
