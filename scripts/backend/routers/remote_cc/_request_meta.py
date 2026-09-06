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

`_auth.py` kendi `_client_ip()`'sini lockout DB anahtarı için ayrıca taşır —
o fonksiyon güvenlik kararı (kilit anahtarı) üretir, buradaki ise yalnızca
görüntüleme metni; bilerek ayrı tutuldular.
"""
from __future__ import annotations

_LOOPBACK = ("127.0.0.1", "::1")
_UNKNOWN = "?"


def raw_peer(request) -> str | None:
    """`RawPeerCaptureMiddleware`'in sakladığı ham TCP peer (yoksa `request.client`).

    `_rate_limit_guard.py` de bunu kullanır (AUDIT-019) — ham peer çözümlemesi
    tek yerde dursun diye public.
    """
    scope = getattr(request, "scope", None) or {}
    raw_client = scope.get("raw_client") if isinstance(scope, dict) else None
    if raw_client:
        return raw_client[0]
    client = getattr(request, "client", None)
    return getattr(client, "host", None)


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
