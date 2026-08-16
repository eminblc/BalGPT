/**
 * Break-glass — Telegram çöktüğünde kapıyı açan son çare kodu.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN VAR
 * ══════════════════════════════════════════════════════════════════════
 * Onay akışı açıkken (`CC_ADMIN_GATE_APPROVAL_REQUIRED=true`) kapıyı açmanın
 * yolu owner'in Telegram'dan "Evet"e basmasıdır. Bu, Telegram'ı TEK ARIZA
 * NOKTASI hâline getirir: Telegram (ya da bu makinenin ona giden ağ yolu)
 * çökerse onarım kanalı da kapanır — tam da onarım gereken anda.
 *
 * Break-glass o zinciri kırar: parola yöneticisinde duran uzun rastgele bir
 * kod, `POST /gate/open {"break_glass":"…"}` ile kapıyı açar.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NE YAPMAZ — bilinçli sınırlar
 * ══════════════════════════════════════════════════════════════════════
 *   • KOMUT ÇALIŞTIRMAZ. Yalnızca kapıyı açar; ajanın root komutları hâlâ
 *     BLOCK/CONFIRM onay jetonlarına tabidir. Kodu ele geçiren kişi kapıyı
 *     açar ama tehlikeli komut çalıştıramaz.
 *   • HARD (panik) KİLİDİNİ AÇMAZ. Panik kilidinin tanımı "credential sızdı";
 *     break-glass kodu da bir credential'dır. Onu hard kilidi açabilir kılmak,
 *     panik kilidinin var oluş sebebini yok ederdi. Hard kilit yalnızca
 *     Telegram'dan ya da sunucudaki bayrak dosyası silinerek açılır.
 *   • SESSİZ ÇALIŞMAZ. Her kullanım (başarılı ya da başarısız) denetim izine,
 *     Telegram'a ve bildirim kuyruğuna yüksek sesle düşer.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN HASH — env'de DÜZ METİN YOK
 * ══════════════════════════════════════════════════════════════════════
 * `/etc/cc-admin.env` bu makinede duran bir dosyadır ve ajanın kendisi root
 * yetkiyle çalışır. Kodu düz metin saklamak, "makineye erişen kapıyı açabilir"
 * demek olurdu — oysa break-glass'ın amacı UZAKTAN erişimi kurtarmaktır.
 * Doğrulayıcı yalnızca hash'i görür.
 *
 * Biçim:  scrypt$<N>$<r>$<p>$<saltHex>$<keyHex>
 * Kod parola yöneticisinden gelen yüksek entropili rastgele bir dizedir
 * (≥32 karakter zorunlu); scrypt yine de kullanılır — sızan bir hash'in
 * çevrimdışı denenmesini pahalı kılar.
 */

import { randomBytes, scryptSync, timingSafeEqual } from "node:crypto";

/** Çevrimdışı denemeyi pahalı kılan parametreler (≈16 MB bellek / deneme). */
export const SCRYPT_PARAMS = { N: 16384, r: 8, p: 1, keylen: 32 };
/** scrypt N=16384,r=8 için gereken bellek node varsayılanına (32 MB) yakın. */
const MAXMEM = 64 * 1024 * 1024;
/** Kısa bir "break-glass kodu" kaba kuvvetle denenebilir olurdu. */
export const MIN_CODE_LENGTH = 32;

export class BreakGlassError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "BreakGlassError";
    this.code = code;
  }
}

/**
 * Yeni bir break-glass kodu + saklanacak hash üretir.
 * `bin/cc-admin-break-glass.mjs` bunu çağırır; kod EKRANA BİR KEZ basılır,
 * hash `/etc/cc-admin.env`e yazılır.
 *
 * @returns {{code: string, hash: string}}
 */
export function generateBreakGlass() {
  // 32 bayt → 52 karakter base32; el ile okunabilir olması gerekmez, parola
  // yöneticisine yapıştırılır.
  const code = randomBytes(32).toString("base64url");
  return { code, hash: hashBreakGlass(code) };
}

/** @returns {string} `scrypt$N$r$p$saltHex$keyHex` */
export function hashBreakGlass(code, salt = randomBytes(16)) {
  const { N, r, p, keylen } = SCRYPT_PARAMS;
  const key = scryptSync(String(code), salt, keylen, { N, r, p, maxmem: MAXMEM });
  return `scrypt$${N}$${r}$${p}$${salt.toString("hex")}$${key.toString("hex")}`;
}

/**
 * Break-glass doğrulayıcı.
 *
 * `enabled` false ise (hash yapılandırılmamışsa) her doğrulama BAŞARISIZDIR —
 * "yapılandırılmadı" durumu asla "herkese açık" anlamına gelmez.
 */
export class BreakGlassVerifier {
  /** @param {{hash?: string}} opts `CC_ADMIN_BREAK_GLASS_HASH` */
  constructor({ hash = "" } = {}) {
    this._hash = String(hash || "").trim();
    this._parsed = this._hash ? parse(this._hash) : null;
  }

  /** Yapılandırılmış ve ayrıştırılabilir mi. */
  get enabled() {
    return Boolean(this._parsed);
  }

  /** Hash biçimi bozuksa sebebi — başlangıç uyarısında gösterilir. */
  get configError() {
    if (!this._hash) return "";
    return this._parsed ? "" : "CC_ADMIN_BREAK_GLASS_HASH biçimi geçersiz (beklenen: scrypt$N$r$p$saltHex$keyHex)";
  }

  /**
   * @param {string} code istemcinin gönderdiği kod
   * @returns {boolean} eşleşti mi — hiçbir durumda fırlatmaz
   */
  verify(code) {
    if (!this._parsed) return false;
    const candidate = String(code ?? "");
    // Uzunluk kontrolü hash'ten ÖNCE: 3 karakterlik bir tahmin için 16 MB'lık
    // scrypt çalıştırmak, ucuz bir hizmet dışı bırakma vektörü olurdu.
    if (candidate.length < MIN_CODE_LENGTH) return false;

    const { N, r, p, salt, key } = this._parsed;
    let derived;
    try {
      derived = scryptSync(candidate, salt, key.length, { N, r, p, maxmem: MAXMEM });
    } catch {
      return false;
    }
    return derived.length === key.length && timingSafeEqual(derived, key);
  }
}

function parse(raw) {
  const parts = raw.split("$");
  if (parts.length !== 6 || parts[0] !== "scrypt") return null;
  const [, nRaw, rRaw, pRaw, saltHex, keyHex] = parts;
  const N = Number(nRaw);
  const r = Number(rRaw);
  const p = Number(pRaw);
  if (!Number.isInteger(N) || !Number.isInteger(r) || !Number.isInteger(p)) return null;
  if (N < 1024 || r < 1 || p < 1) return null;
  if (!/^[0-9a-f]+$/i.test(saltHex) || !/^[0-9a-f]+$/i.test(keyHex)) return null;
  const salt = Buffer.from(saltHex, "hex");
  const key = Buffer.from(keyHex, "hex");
  if (!salt.length || key.length < 16) return null;
  return { N, r, p, salt, key };
}
