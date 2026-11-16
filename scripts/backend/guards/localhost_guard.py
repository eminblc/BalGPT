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


def came_through_tunnel(request: Request) -> bool:
    """İstek bir tünel/vekil (Cloudflare, ngrok …) üzerinden mi geldi? Başlık adları büyük/küçük harf
    duyarsızdır; değeri boş olsa da başlığın VARLIĞI yeterlidir. Ham ASGI başlıkları
    okunur (ProxyHeadersMiddleware yalnız `client`/`scheme`'i değiştirir)."""
    raw_headers = request.scope.get("headers") or ()
    names = {name.decode("latin-1").lower() for name, _ in raw_headers}
    return any(header in names for header in TUNNEL_EDGE_HEADERS)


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
    """
    if came_through_tunnel(request):
        return False
    raw_client = request.scope.get("raw_client")
    if raw_client is not None:
        host = raw_client[0] if raw_client else ""
    else:
        host = request.client.host if request.client else ""
    if not host:
        return False
    try:
        addr = ip_address(host)
        if addr.is_loopback:
            return True
        # IPv4-mapped IPv6 adresleri (::ffff:127.x.x.x): Python'ın ipaddress modülü
        # bunları loopback saymaz; ipv4_mapped özelliğiyle altta yatan IPv4 kontrol edilir.
        mapped = getattr(addr, "ipv4_mapped", None)
        return bool(mapped and mapped.is_loopback)
    except ValueError:
        # BUG-COR-6: `ip_address()` fabrika fonksiyonu geçersiz girdide DÜZ
        # `ValueError` fırlatır (`AddressValueError` yalnızca IPv4Address/
        # IPv6Address sınıflarından gelir ve fabrika tarafından yutulur).
        # `except AddressValueError` bu yüzden hiçbir zaman tetiklenmiyor,
        # istisna guard'dan dışarı sızıp 500 döndürüyordu — örn. "localhost"
        # string'i veya unix-socket peer adı geldiğinde.
        # Geçersiz IP formatı — güvenli fallback: reddet
        return False
