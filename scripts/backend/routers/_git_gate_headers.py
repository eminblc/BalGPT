"""Git kapısı vekili — Gitea'ya giden istek başlıklarının kurulumu (SEC-SKILL-P16A-037).

Vekil internete açık bir hostname'in arkasında durur. İstemci başlıkları olduğu
gibi iletilirse, Gitea'da ters-vekil kimlik doğrulaması
(`REVERSE_PROXY_AUTHENTICATION_*`, `X-WEBAUTH-*`) ya da `X-Forwarded-*` güveni
açıldığında istemci kimliğini/IP'sini taklit edebilir. Bu yüzden başlıklar
**izin listesiyle** kurulur: yalnız git/LFS/web/API akışının ihtiyaç duyduğu
adlar geçer, geri kalanı (kimlik, iletim, bilinmeyen) düşer; iletim başlıklarını
vekil kendi gözlemlediği değerlerle yeniden yazar.
"""
from __future__ import annotations

from collections.abc import Iterable

# Hop-by-hop + hedef client'ın yeniden hesapladığı başlıklar (hem istek hem yanıt).
HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "host", "content-length",
})

# Gitea web UI, git smart-HTTP, LFS ve REST API'nin kullandığı istemci başlıkları.
_ALLOWED_EXACT = frozenset({
    "accept", "accept-encoding", "accept-language", "accept-charset",
    "authorization", "cache-control", "content-type", "content-encoding",
    "cookie", "dnt", "git-protocol", "if-match", "if-modified-since",
    "if-none-match", "if-range", "if-unmodified-since", "origin", "pragma",
    "range", "referer", "sudo", "user-agent", "x-csrf-token", "x-requested-with",
    "upgrade-insecure-requests",
})
_ALLOWED_PREFIXES = ("x-gitea-", "sec-")

_FORWARDED_PROTOS = frozenset({"http", "https"})


def _is_allowed(name: str) -> bool:
    lowered = name.lower()
    if lowered in HOP_BY_HOP:
        return False
    return lowered in _ALLOWED_EXACT or lowered.startswith(_ALLOWED_PREFIXES)


def build_upstream_headers(
    client_headers: Iterable[tuple[str, str]],
    *,
    peer_ip: str | None,
    host: str | None,
    scheme: str,
    client_proto: str | None,
) -> list[tuple[str, str]]:
    """İzin listesindeki istemci başlıkları + vekilin kendi `X-Forwarded-*` değerleri.

    `peer_ip`: TCP eşi (istemcinin iddiası değil). `client_proto`: yalnız
    `http`/`https` ise (cloudflared'ın TLS bilgisi) korunur, aksi halde `scheme`.
    """
    headers = [(k, v) for k, v in client_headers if _is_allowed(k)]
    proto = client_proto.strip().lower() if client_proto else ""
    headers.append(("X-Forwarded-Proto", proto if proto in _FORWARDED_PROTOS else scheme))
    if peer_ip:
        headers.append(("X-Forwarded-For", peer_ip))
    if host:
        headers.append(("X-Forwarded-Host", host))
    return headers
