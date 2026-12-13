"""İstekten kaynak IP çıkarımı — bildirim/log satırları için (RCC-DETECT-1).

`/remote-cc/*` trafiği her zaman cloudflared tünelinden geçer, yani origin'e
bağlanan ham TCP peer 127.0.0.1'dir; gerçek istemci adresi `CF-Connecting-IP`
başlığındadır. Bu başlık normalde sahtelenebilir bir kaynaktır AMA bu router'da
`cf_guard` zaten ham peer'ın loopback ya da bir Cloudflare IP aralığı olmasını
zorunlu kılar (bkz. `routers/_cf_guard.py::_check_cf_access`) — dolayısıyla
route handler'a ulaşan bir istekte başlık güvenilirdir.

Yine de ham peer loopback DEĞİLSE (yani biri origin'e doğrudan ulaşmışsa)
ikisi birden gösterilir: `"<iddia edilen> (peer <gerçek>)"`. Bu, bildirimi
okuyan owner'in "bu satırdaki IP'ye güvenebilir miyim?" sorusunu bildirimin
kendisinden yanıtlamasını sağlar.

AUDIT-019: `CF-Connecting-IP` yoksa ESKİDEN `X-Forwarded-For`'un ilk hop'una
düşülüyordu — bu başlık `cf_guard` tarafından hiç doğrulanmaz ve bildirime
"kaynak IP" olarak sahtelenebilir bir değer yazıyordu. Yedek yol kaldırıldı:
`ProxyHeadersMiddleware` (main.py, `trusted_hosts=["127.0.0.1"]`) güvenilir
bir `X-Forwarded-For`'u zaten `request.client.host`'a çeviriyor, dolayısıyla
başlığı burada ikinci kez okumanın kazandırdığı bir şey yok.

`_auth.py` lockout DB anahtarını `routers/_client_ip.py::client_ip`'ten alır
(SEC-CLIENT-IP-HELPER-1: başlık yalnız ham peer loopback iken güvenilir) —
o güvenlik kararı üretir, buradaki ise yalnızca görüntüleme metni; bilerek
ayrı tutuldular. Ham peer çözümlemesi (`raw_peer`) ortak modülden gelir.
"""
from __future__ import annotations

from .._client_ip import raw_peer  # ham peer çözümlemesinin tek kaynağı (SEC-CLIENT-IP-HELPER-1)

_LOOPBACK = ("127.0.0.1", "::1")
_UNKNOWN = "?"


def client_ip(request) -> str:
    """Bildirimlerde gösterilecek kaynak IP metni; istek yoksa `"?"`.

    `request` BİLEREK opsiyonel/duck-typed — route handler'ları testlerde
    `request=None` ile doğrudan çağrılıyor (bkz. `_chat.py` modül docstring'i).
    """
    if request is None:
        return _UNKNOWN
    headers = getattr(request, "headers", None) or {}
    claimed = headers.get("cf-connecting-ip")

    peer = raw_peer(request)
    if claimed and peer and peer not in _LOOPBACK and claimed != peer:
        return f"{claimed} (peer {peer})"
    return claimed or peer or _UNKNOWN


__all__ = ["client_ip", "raw_peer"]
