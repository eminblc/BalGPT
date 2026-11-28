"""Ortak localhost erişim kontrolü — internal/terminal/browser/desktop/schedule
router'ları ve api_key guard'ı tarafından kullanılır (SRP: tek sorumluluk =
gelen isteğin loopback adresinden gelip gelmediğini belirlemek).
"""

from ipaddress import ip_address

from starlette.requests import Request

# SEC-TUNNEL-LOOPBACK-1: aynı makinedeki tünel/vekil ajanlarının (cloudflared, ngrok) her
# isteğe eklediği başlıklar. Ajan arka uçla aynı makinede koştuğu için tünelden gelen
# isteğin ham TCP peer'ı da 127.0.0.1'dir; bu başlıklardan biri varsa istek dışarıdan
# gelmiştir ve yerel sayılmaz. Yerel çağıranlar (Bridge, CLI, sunucu içi betikler) bunları
# eklemez. Yeni bir tünel/vekil başlığı gerekirse yalnız bu demete eklenir.
TUNNEL_EDGE_HEADERS: tuple[str, ...] = (
    # Cloudflare kenarı (cloudflared tüneli)
    "cf-ray", "cf-connecting-ip", "cf-ipcountry", "cf-visitor",
    # Genel vekil başlıkları — ngrok ajanı cf-* eklemez, X-Forwarded-* ekler
    "x-forwarded-for", "x-forwarded-host", "forwarded", "x-real-ip",
)


# SEC-SKILL-P16A-001: yerel çağıranların Host başlığında kullandığı loopback adları. IP
# değişmezleri (127.x, ::1, IPv4-mapped) ayrıca `ip_address` ile tanınır.
LOOPBACK_HOST_NAMES: frozenset[str] = frozenset({"localhost"})

# SEC-SKILL-P16A-001: `Sec-Fetch-Site`'ın tarayıcıyı başka bir siteden (ya da aynı makinenin başka
# portundan — port site sayılmaz) gelen istek olarak ele veren değerleri. "none" kullanıcının adres
# çubuğuna yazdığı URL'dir, "same-origin" arka ucun kendi sayfasıdır; ikisi de saldırgan kökeni değildir.
FOREIGN_FETCH_SITES: frozenset[str] = frozenset({"cross-site", "same-site"})


def _raw_headers(request: Request) -> dict[str, str]:
    """Ham ASGI başlıkları — adlar küçük harf. ProxyHeadersMiddleware yalnız `client`/`scheme`'i
    değiştirdiği için ham başlıklar vekil mutasyonundan etkilenmez."""
    raw_headers = request.scope.get("headers") or ()
    return {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in raw_headers}


def _is_loopback_ip(host: str) -> bool:
    """Loopback IP değişmezi mi? SEC-SCAN2-R18: `ip_address(...).is_loopback` tüm IPv4/IPv6
    loopback yazımlarını kapsar."""
    try:
        addr = ip_address(host)
    except ValueError:
        # BUG-COR-6: `ip_address()` fabrika fonksiyonu geçersiz girdide DÜZ
        # `ValueError` fırlatır (`AddressValueError` yalnızca IPv4Address/
        # IPv6Address sınıflarından gelir ve fabrika tarafından yutulur).
        # `except AddressValueError` bu yüzden hiçbir zaman tetiklenmiyor,
        # istisna guard'dan dışarı sızıp 500 döndürüyordu — örn. "localhost"
        # string'i veya unix-socket peer adı geldiğinde.
        # Geçersiz IP formatı — güvenli fallback: reddet
        return False
    if addr.is_loopback:
        return True
    # IPv4-mapped IPv6 adresleri (::ffff:127.x.x.x): Python'ın ipaddress modülü
    # bunları loopback saymaz; ipv4_mapped özelliğiyle altta yatan IPv4 kontrol edilir.
    mapped = getattr(addr, "ipv4_mapped", None)
    return bool(mapped and mapped.is_loopback)


def _is_loopback_name(host: str) -> bool:
    """Host/Origin'deki ad `localhost` ya da loopback IP mi? Sondaki nokta yok sayılır."""
    host = host.strip().rstrip(".").lower()
    return host in LOOPBACK_HOST_NAMES or _is_loopback_ip(host)


def _host_without_port(authority: str) -> str:
    """`host[:port]` / `[v6][:port]` biçimli değerden ana makine adını ayıklar."""
    authority = authority.strip()
    if authority.startswith("["):
        return authority[1:].split("]", 1)[0]
    if authority.count(":") == 1:
        return authority.rsplit(":", 1)[0]
    return authority  # portsuz ad ya da köşeli parantezsiz çıplak IPv6


def came_through_tunnel(request: Request) -> bool:
    """İstek bir tünel/vekil (Cloudflare, ngrok …) üzerinden mi geldi? Başlık adları büyük/küçük harf
    duyarsızdır; değeri boş olsa da başlığın VARLIĞI yeterlidir."""
    names = _raw_headers(request)
    return any(header in names for header in TUNNEL_EDGE_HEADERS)


def has_foreign_host(request: Request) -> bool:
    """SEC-SKILL-P16A-001: Host başlığı loopback dışı bir ad mı? Tünel istemcisi kamuya açık alan
    adını (Host'u) olduğu gibi iletir; DNS yeniden bağlama (rebinding) yapan bir sayfa da kendi
    alan adını taşır. Yerel çağıranlar `localhost`/`127.0.0.1` kullanır. Host'u hiç olmayan istek
    (HTTP/1.0 ham istemci) bu sinyali tetiklemez — tünel ve tarayıcı her zaman Host gönderir."""
    host = _raw_headers(request).get("host")
    if host is None:
        return False
    return not _is_loopback_name(_host_without_port(host))


def came_from_browser_cross_origin(request: Request) -> bool:
    """SEC-SKILL-P16A-001: aynı makinedeki tarayıcıda açık bir sayfanın `http://localhost:8010`'a
    attığı istek (CSRF) mi? Tarayıcı çapraz köken isteğe `Origin`, her isteğe `Sec-Fetch-Site`
    ekler; Bridge'in Node `fetch`'i, curl ve httpx bunları eklemez. Loopback dışı (ya da `null`)
    Origin veya başka siteyi gösteren `Sec-Fetch-Site` istek yerel sayılmaz."""
    headers = _raw_headers(request)
    origin = headers.get("origin")
    if origin is not None:
        _, sep, authority = origin.strip().partition("://")
        if not sep or not _is_loopback_name(_host_without_port(authority.split("/", 1)[0])):
            return True
    return headers.get("sec-fetch-site", "").strip().lower() in FOREIGN_FETCH_SITES


# Ham peer loopback olsa da isteği dışarıdan gelmiş sayan sinyaller. Yeni sinyal = yeni yüklem +
# bu demete bir öğe (is_localhost değişmez).
NON_LOCAL_SIGNALS = (came_through_tunnel, has_foreign_host, came_from_browser_cross_origin)


def is_localhost(request: Request) -> bool:
    """Gelen isteğin yalnızca localhost'tan gelip gelmediğini kontrol eder.

    SEC-SCAN2-R18: ipaddress modülü ile tüm IPv4/IPv6 loopback varyantları
    otomatik olarak kapsanır. Önceki string karşılaştırması aşağıdaki
    varyantları kaçırıyordu:
      - 0:0:0:0:0:0:0:1  (tam IPv6 loopback yazımı)
      - 0:0:0:0:0:ffff:7f00:1  (IPv4-mapped loopback)
      - localhost (string olarak gelse de nadiren görülür)

    ip_address(host).is_loopback tüm RFC-varyantlarını Python standart
    kütüphanesi ile doğrular; yeni varyantlar için güncelleme gerekmez.

    BUG-BE-002: `request.client.host` KULLANILMAZ — `main.py`'de eklenen
    `ProxyHeadersMiddleware(trusted_hosts=["127.0.0.1"])` (SEC-H2), ham TCP
    peer 127.0.0.1 olduğunda `request.client.host`'u `X-Forwarded-For`
    header değeriyle DEĞİŞTİRİR. Eğer önüne (cloudflared/nginx gibi) yerelde
    çalışan bir proxy eklenirse, dıştan gelen bir istemci `X-Forwarded-For:
    127.0.0.1` header'ı göndererek bu kontrolü atlatıp `/internal/*`
    (terminal/browser/desktop) endpoint'lerine yetkisiz erişim sağlayabilir
    (bkz. routers/_cf_guard.py REMOTE-CF-2-FIX-2 aynı sınıf mutasyon
    sorununu `scope["raw_client"]` ile çözer). Bu yüzden karar,
    `RawPeerCaptureMiddleware`'in mutasyondan ÖNCE kopyaladığı ham TCP
    peer'a (`scope["raw_client"]`) dayanır; middleware her nedenle devre
    dışı kalırsa (örn. test ortamı) `request.client`'a fail-safe düşülür.

    SEC-TUNNEL-LOOPBACK-1: ham peer yetmez — cloudflared ve ngrok aynı makinede olduğu
    için tünelden gelen her istek de 127.0.0.1 görünür. Tünel/vekil başlığı taşıyan
    istek (`came_through_tunnel`) peer'dan bağımsız olarak yerel sayılmaz.

    SEC-SKILL-P16A-001: aynı gerekçeyle loopback dışı Host (`has_foreign_host` — tünelin ilettiği
    kamuya açık alan adı, DNS rebinding) ve aynı makinedeki tarayıcıdan gelen çapraz köken istek
    (`came_from_browser_cross_origin` — CSRF) de reddedilir; tümü `NON_LOCAL_SIGNALS`'tadır.
    """
    if any(signal(request) for signal in NON_LOCAL_SIGNALS):
        return False
    raw_client = request.scope.get("raw_client")
    if raw_client is not None:
        host = raw_client[0] if raw_client else ""
    else:
        host = request.client.host if request.client else ""
    if not host:
        return False
    return _is_loopback_ip(host)
