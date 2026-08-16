/**
 * Giden bağlantı aile seçimi (IPv4/IPv6) — "Happy Eyeballs".
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN VAR — canlıda ölçülen arıza (2026-08-16)
 * ══════════════════════════════════════════════════════════════════════
 * Bu makinenin IPv6 yolu TCP/443 için GÜVENİLİR DEĞİL. Ölçüm:
 *
 *   curl -4 https://api.telegram.org/   → 302, 0.16 sn
 *   curl -6 https://api.telegram.org/   → 302, 1.22 sn  (bazen hiç dönmüyor)
 *   node fetch (varsayılan)             → UND_ERR_CONNECT_TIMEOUT, 15.4 sn
 *   node fetch + autoSelectFamily       → 200, 0.74 sn
 *
 * Node 18'in varsayılan DNS sırası `verbatim`dir: çözümleyici AAAA kaydını
 * önce döndürürse undici TEK BAŞINA o adresi dener ve takılan v6 yolunda
 * bağlantı zaman aşımına düşer. Sonuç, bu serviste doğrudan görülebilir bir
 * arızaydı: Telegram bildirimleri gitmiyordu (`notify_queue` doluyordu) ve
 * `telegram_poll_error` yağıyordu — yani kapının İKİNCİ KOLU (`/gate-open`
 * komutu) ÖLÜYDÜ. Onarım kanalının onarılması gereken tarafı burasıydı.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN `ipv4first` DEĞİL
 * ══════════════════════════════════════════════════════════════════════
 * `dns.setDefaultResultOrder("ipv4first")` arızayı gizler ama IPv6'yı KALICI
 * olarak ikinci sınıfa indirir: üst kaynaktaki router onarıldığında bile
 * makine v6 kullanmaz, ve IPv4 tarafı düşerse (CGNAT değişimi, ISP arızası)
 * elde çalışan bir yol kalmaz. Ölçüm de bunu destekliyor — v6 tamamen ölü
 * DEĞİL, 1.2 sn'de yanıt verebiliyor; yani "kapalı" değil "yavaş/kararsız".
 *
 * `net.setDefaultAutoSelectFamily(true)` (RFC 8305, curl'ün yaptığı) iki
 * aileyi PARALEL dener, ilk bağlanan kazanır:
 *   • bugün → IPv4 kazanır, bildirimler gider;
 *   • IPv6 onarıldığında → kendiliğinden yararlanır, kod değişmez;
 *   • IPv4 düşerse → v6 üstlenir, yine çalışır.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN KOD İÇİNDE, NEDEN ÇALIŞMA ZAMANINDA TESPİT
 * ══════════════════════════════════════════════════════════════════════
 * `NODE_OPTIONS=--network-family-autoselection` systemd unit'ine yazılabilirdi
 * ama unit yanlış kopyalanır/elle düzenlenirse ayar SESSİZCE kaybolur ve
 * arıza (bildirimlerin gitmemesi) tam da fark edilmesi en zor arızadır.
 * Kod içinde olması, ayarın servisle birlikte taşınmasını garanti eder.
 *
 * API'nin varlığı çalışma zamanında yoklanır: `setDefaultAutoSelectFamily`
 * Node 18.13+/19.4+ ile geldi, hedef makine 18.19.1 (VAR) — ama bu servisin
 * `engines` tabanı 18.19.0 ve daha eski bir node ile elle çalıştırılması
 * mümkün. O durumda geçici çareye düşülür ve HANGİ YOLUN SEÇİLDİĞİ başlangıçta
 * denetim kaydına yazılır: sessiz bir davranış farkı, bu kanalda kabul
 * edilemez.
 */

import net from "node:net";
import dns from "node:dns";

/** RFC 8305 — iki aile paralel denenir, ilk bağlanan kazanır (TERCİH EDİLEN). */
export const STRATEGY_HAPPY_EYEBALLS = "auto_select_family";
/** Geçici çare — IPv6 kalıcı olarak ikinci sıraya düşer. */
export const STRATEGY_IPV4_FIRST = "ipv4first";
/** Hiçbir API yok — davranış node varsayılanı (`verbatim`), arıza sürer. */
export const STRATEGY_UNAVAILABLE = "unavailable";

/** Node'un kendi varsayılanı; aileler arası bekleme süresi (ms). */
const DEFAULT_ATTEMPT_TIMEOUT_MS = 250;
/** Node `< 10` değerini reddeder; yapılandırma hatası servisi düşürmesin. */
const MIN_ATTEMPT_TIMEOUT_MS = 10;

/**
 * Giden bağlantı stratejisini süreç genelinde uygular.
 *
 * Süreçte HERHANGİ bir fetch/socket açılmadan ÖNCE çağrılmalıdır: ayar
 * `net.connect` varsayılanlarını değiştirir, açık bağlantıları değil.
 *
 * @param {object} [opts]
 * @param {typeof net} [opts.netModule]  test için enjekte edilir (DIP)
 * @param {typeof dns} [opts.dnsModule]  test için enjekte edilir (DIP)
 * @param {number} [opts.attemptTimeoutMs] aileler arası bekleme (ms)
 * @returns {{strategy: string, fallback: boolean, attemptTimeoutMs: number|null,
 *            nodeVersion: string, detail: string}}
 *          Başlangıçta denetim kaydına yazılmak üzere; ASLA fırlatmaz —
 *          ağ ayarı yapılamadı diye onarım kanalı başlamamazlık etmemeli.
 */
export function applyConnectStrategy({
  netModule = net,
  dnsModule = dns,
  attemptTimeoutMs = DEFAULT_ATTEMPT_TIMEOUT_MS,
} = {}) {
  const nodeVersion = process.version;

  // ── Tercih edilen yol: Happy Eyeballs ────────────────────────────────
  if (typeof netModule?.setDefaultAutoSelectFamily === "function") {
    try {
      netModule.setDefaultAutoSelectFamily(true);
    } catch (err) {
      return unavailable(nodeVersion, `setDefaultAutoSelectFamily başarısız: ${err?.message || err}`);
    }

    let applied = null;
    if (typeof netModule.setDefaultAutoSelectFamilyAttemptTimeout === "function") {
      const value = Math.max(MIN_ATTEMPT_TIMEOUT_MS, Number(attemptTimeoutMs) || DEFAULT_ATTEMPT_TIMEOUT_MS);
      try {
        netModule.setDefaultAutoSelectFamilyAttemptTimeout(value);
        applied = value;
      } catch { /* yalnızca bekleme süresi ayarlanamadı; strateji yine aktif */ }
    }

    return {
      strategy: STRATEGY_HAPPY_EYEBALLS,
      fallback: false,
      attemptTimeoutMs: applied,
      nodeVersion,
      detail: "IPv4 ve IPv6 paralel denenir; ilk bağlanan kazanır (RFC 8305).",
    };
  }

  // ── GEÇİCİ ÇARE ──────────────────────────────────────────────────────
  // Bu dal yalnızca `net.setDefaultAutoSelectFamily` bulunmayan (18.13
  // öncesi) node'larda çalışır. Kalıcı çözüm DEĞİLDİR: asıl arıza üst
  // kaynaktaki router'ın IPv6 TCP yoludur ve burada yalnızca gizlenir.
  // IPv6 onarıldığında bu dal onu kullanmaz; node yükseltilince yukarıdaki
  // dal kendiliğinden devreye girer.
  if (typeof dnsModule?.setDefaultResultOrder === "function") {
    try {
      dnsModule.setDefaultResultOrder("ipv4first");
      return {
        strategy: STRATEGY_IPV4_FIRST,
        fallback: true,
        attemptTimeoutMs: null,
        nodeVersion,
        detail:
          "GEÇİCİ ÇARE: net.setDefaultAutoSelectFamily bu node sürümünde yok. " +
          "IPv6 kalıcı olarak ikinci sıraya alındı; üst kaynak sorunu router'ın IPv6 TCP yolu.",
      };
    } catch (err) {
      return unavailable(nodeVersion, `setDefaultResultOrder başarısız: ${err?.message || err}`);
    }
  }

  return unavailable(nodeVersion, "Ne setDefaultAutoSelectFamily ne setDefaultResultOrder bulundu.");
}

function unavailable(nodeVersion, detail) {
  return { strategy: STRATEGY_UNAVAILABLE, fallback: true, attemptTimeoutMs: null, nodeVersion, detail };
}
