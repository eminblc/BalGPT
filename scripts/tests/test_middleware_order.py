"""Ara katman sırası (Sonar S8414): CORS en dış katmandır.

Starlette'te son eklenen ara katman en dışta çalışır. CORS içeride kalınca dış katmanların
ürettiği yanıtlar (ör. oturum/denetim katmanının reddi) CORS başlığı almaz ve tarayıcıda
"CORS hatası" olarak görünür; ön uçuş (OPTIONS) istekleri de gereksiz yere bütün zinciri geçer.
"""
from __future__ import annotations

from starlette.middleware.cors import CORSMiddleware


def test_cors_is_outermost_middleware():
    from backend.main import app

    assert app.user_middleware[0].cls is CORSMiddleware


def test_raw_peer_capture_still_wraps_proxy_headers():
    """REMOTE-CF-2-FIX-2 sözleşmesi korunur: ham TCP eşini ProxyHeaders'tan önce yakalar."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    from backend.main import app
    from backend.routers._cf_guard import RawPeerCaptureMiddleware

    order = [m.cls for m in app.user_middleware]
    assert order.index(RawPeerCaptureMiddleware) < order.index(ProxyHeadersMiddleware)
