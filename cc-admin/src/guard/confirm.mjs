/**
 * Onay jetonu servisi — BLOCK/CONFIRM kademelerinin uygulanma mekanizması.
 *
 * ══════════════════════════════════════════════════════════════════════
 * JETON = HMAC(secret, normalize(tool_name+tool_input) ‖ session_id ‖ nonce)
 * ══════════════════════════════════════════════════════════════════════
 * Jeton, onayladığı KOMUTA bağlıdır. owner "cloudflared'i durdur" isteğini
 * onayladığında, ajan onayı alıp başka bir komut çalıştıramaz: parmak izi
 * (fingerprint) tutmazsa onay kaydı bulunamaz. `session_id` de karışıma
 * girer — bir oturumda alınan onay başka oturumda kullanılamaz.
 *
 * İki bileşenli tasarım (bilinçli):
 *   1. **Jeton kendi başına doğrulanabilir** (stateless HMAC) — sunucu
 *      yeniden başlasa da elde duran jeton geçerliliğini korur.
 *   2. **Onay kaydı durumsaldır** (`ApprovalStore`, dosya) — TEK KULLANIMLIK
 *      olması ve BLOCK'ta İKİ ayrı jetonun sayılması için bir yerde iz
 *      tutmak şart. Stateless jetonun tek başına tekrar kullanılabilir
 *      olması (replay) tam da istemediğimiz şey.
 *
 * ══════════════════════════════════════════════════════════════════════
 * KADEME FARKI (Tasarım notu — "seçenek C")
 * ══════════════════════════════════════════════════════════════════════
 *   CONFIRM → 1 jeton. Telegram'a **ve** çağırana gider (`caller_token`).
 *             Gerekçe: onay tek kanala bağımlı olmamalı — Telegram
 *             ulaşılamazken de terminalden onaylanabilsin. Telegram bildirimi
 *             yine gider (görünürlük). Bu, jetonu ajanın da görmesi demektir;
 *             kabul edilebilir olmasının sebebi, jetonun tek başına yetmemesi:
 *             `/confirm/{token}` Cloudflare Access kapısının ARKASINDADIR,
 *             makinenin içinden (`127.0.0.1:8014`) çağrılırsa 403 alır.
 *   BLOCK   → 2 bağımsız jeton. Birincisi API yanıtında çağırana döner,
 *             İKİNCİSİ YALNIZ Telegram'a gider ve komutun tam metnini
 *             taşır. İkisi de kullanılmadan komut çalışmaz: iki ayrı
 *             kanalın (uzak makine + owner'in telefonu) aynı anda ele
 *             geçirilmesi gerekir.
 *
 * TTL 300 sn: onay penceresi kısa. Süre dolarsa kayıt çöpe gider ve ajan
 * baştan istemek zorunda kalır — "sabahtan kalma" bir onayın gece yarısı
 * kullanılmasını engeller.
 */

import { createHmac, createHash, randomBytes, timingSafeEqual } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";

export const DEFAULT_TTL_SECONDS = 300;

export class ConfirmError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "ConfirmError";
    this.code = code;
  }
}

// ══════════════════════════════════════════════════════════════════════
// RequestFingerprint — "hangi komut onaylandı" sorusunun tek cevabı (SRP)
// ══════════════════════════════════════════════════════════════════════

export class RequestFingerprint {
  /**
   * Tool çağrısını kanonik bir dizeye indirger ve sha256'sını alır.
   *
   * Kanoniklik şart: `{"command":"ls","x":1}` ile `{"x":1,"command":"ls"}`
   * aynı çağrıdır; anahtar sırası JSON.stringify'da girdi sırasına bağlıdır.
   * Boşluk normalleştirmesi ise `systemctl  stop x` ile `systemctl stop x`in
   * ayrı onay gerektirmesini önler.
   */
  static of(toolName, toolInput) {
    return createHash("sha256").update(RequestFingerprint.canonical(toolName, toolInput)).digest("hex");
  }

  static canonical(toolName, toolInput) {
    return `${String(toolName ?? "")}\u0000${stableStringify(normalizeWhitespace(toolInput))}`;
  }
}

function normalizeWhitespace(value) {
  if (typeof value === "string") return value.replace(/\s+/g, " ").trim();
  if (Array.isArray(value)) return value.map(normalizeWhitespace);
  if (value && typeof value === "object") {
    const out = {};
    for (const k of Object.keys(value)) out[k] = normalizeWhitespace(value[k]);
    return out;
  }
  return value;
}

function stableStringify(value) {
  if (value === null || typeof value !== "object") return JSON.stringify(value) ?? "null";
  if (Array.isArray(value)) return `[${value.map(stableStringify).join(",")}]`;
  const keys = Object.keys(value).sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${stableStringify(value[k])}`).join(",")}}`;
}

// ══════════════════════════════════════════════════════════════════════
// ConfirmTicketService — jeton üretimi/doğrulaması (SRP: yalnızca kripto)
// ══════════════════════════════════════════════════════════════════════

export class ConfirmTicketService {
  /**
   * @param {object} opts
   * @param {string} opts.secret      HMAC anahtarı (CC_ADMIN_CONFIRM_SECRET)
   * @param {number} [opts.ttlSeconds]
   * @param {string} [opts.publicUrl] Onay bağlantısı üretmek için (https://cc-admin…)
   * @param {() => number} [opts.now] Test için saat enjeksiyonu
   */
  constructor({ secret, ttlSeconds = DEFAULT_TTL_SECONDS, publicUrl = "", now = () => Date.now() }) {
    if (!secret || secret.length < 16) {
      throw new Error("ConfirmTicketService: CC_ADMIN_CONFIRM_SECRET en az 16 karakter olmalı");
    }
    this._secret = secret;
    this._ttl = ttlSeconds;
    this._publicUrl = publicUrl.replace(/\/+$/, "");
    this._now = now;
  }

  get ttlSeconds() {
    return this._ttl;
  }

  /**
   * @param {{fingerprint: string, sessionId: string, tier: string, index: number}} spec
   * @returns {{token: string, nonce: string, expiresAt: number, url: string}}
   */
  mint({ fingerprint, sessionId, tier, index }) {
    const nonce = randomBytes(12).toString("hex");
    const expiresAt = Math.floor(this._now() / 1000) + this._ttl;
    const payload = { fp: fingerprint, sid: sessionId, n: nonce, t: tier, i: index, exp: expiresAt };
    const body = b64url(JSON.stringify(payload));
    const token = `${body}.${b64url(this.#sign(body))}`;
    return { token, nonce, expiresAt, url: this._publicUrl ? `${this._publicUrl}/confirm/${token}` : "" };
  }

  /** @returns {{fp,sid,n,t,i,exp}} — imza/süre geçersizse ConfirmError. */
  verify(token) {
    const parts = String(token ?? "").split(".");
    if (parts.length !== 2) throw new ConfirmError("malformed_token", "Jeton biçimi geçersiz.");
    const [body, signature] = parts;

    const expected = b64url(this.#sign(body));
    const a = Buffer.from(signature);
    const b = Buffer.from(expected);
    if (a.length !== b.length || !timingSafeEqual(a, b)) {
      throw new ConfirmError("bad_signature", "Jeton imzası doğrulanamadı.");
    }

    let payload;
    try {
      payload = JSON.parse(Buffer.from(body.replace(/-/g, "+").replace(/_/g, "/"), "base64").toString("utf-8"));
    } catch {
      throw new ConfirmError("malformed_token", "Jeton içeriği çözülemedi.");
    }
    if (!payload?.exp || payload.exp * 1000 < this._now()) {
      throw new ConfirmError("expired", "Jetonun süresi doldu (onay penceresi 5 dakikadır).");
    }
    return payload;
  }

  #sign(body) {
    return createHmac("sha256", this._secret).update(body).digest();
  }
}

function b64url(value) {
  return Buffer.from(value).toString("base64").replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

// ══════════════════════════════════════════════════════════════════════
// ApprovalStore — tek kullanımlık onay kaydı (SRP: yalnızca kalıcılık)
// ══════════════════════════════════════════════════════════════════════

/**
 * Onay kayıtları dosya sisteminde tutulur — bellekte DEĞİL.
 *
 * Gerekçe: onayı İSTEYEN süreç (PreToolUse hook'u, kısa ömürlü) ile onayı
 * ALAN süreç (HTTP servisi, uzun ömürlü) farklı süreçlerdir. Paylaşılan tek
 * yer disktir. Ayrıca servis yeniden başlasa bile bekleyen onay kaybolmaz.
 */
export class ApprovalStore {
  constructor({ dir, ttlSeconds = DEFAULT_TTL_SECONDS, now = () => Date.now() }) {
    this._dir = dir;
    this._ttl = ttlSeconds;
    this._now = now;
  }

  /**
   * Bekleyen onay kaydı oluşturur (varsa üzerine yazar — yeni istek, yeni pencere).
   *
   * `callerToken` YALNIZCA CONFIRM kademesinde doldurulur ve `caller_token`
   * alanı olarak saklanır; BLOCK'ta alan hiç yazılmaz. Jetonu kayda yazmak,
   * `pendingForSession()`in onu istemciye gösterebilmesi için gereklidir —
   * jeton stateless HMAC olduğundan nonce'tan yeniden üretilemez. Ek sızıntı
   * yüzeyi değil: CONFIRM jetonu zaten ret gerekçesiyle ajana veriliyor ve
   * onay dizini 0700'dür.
   */
  createPending({ fingerprint, sessionId, tier, required, nonces, toolName, commandPreview, callerToken = "" }) {
    const record = {
      fingerprint,
      session_id: sessionId,
      tier,
      required,
      nonces,
      redeemed: [],
      tool_name: toolName,
      command_preview: commandPreview,
      created_at: this._now(),
      expires_at: this._now() + this._ttl * 1000,
    };
    if (callerToken) record.caller_token = callerToken;
    this.#write(fingerprint, record);
    return record;
  }

  /** Jeton payload'ını kayda işler. @returns {{record, satisfied: boolean}} */
  redeem(payload) {
    const record = this.#read(payload.fp);
    if (!record) throw new ConfirmError("no_pending_request", "Bu jetona ait bekleyen bir istek yok (süresi dolmuş olabilir).");
    if (record.expires_at < this._now()) {
      this.#remove(payload.fp);
      throw new ConfirmError("expired", "İstek penceresi kapandı; ajan komutu yeniden istemeli.");
    }
    if (record.session_id !== payload.sid) throw new ConfirmError("session_mismatch", "Jeton başka bir oturuma ait.");
    if (!record.nonces.includes(payload.n)) throw new ConfirmError("unknown_nonce", "Jeton bu istek için üretilmemiş.");
    if (record.redeemed.includes(payload.n)) throw new ConfirmError("already_redeemed", "Bu jeton zaten kullanıldı.");

    record.redeemed.push(payload.n);
    this.#write(payload.fp, record);
    return { record, satisfied: record.redeemed.length >= record.required };
  }

  /**
   * Onay tamamlandıysa kaydı TÜKETİR (siler) ve döndürür; aksi hâlde null.
   * Hook, komutu çalıştırmadan hemen önce bunu çağırır — tek kullanımlık
   * olmasının uygulandığı yer burasıdır.
   */
  consume(fingerprint, sessionId) {
    const record = this.#read(fingerprint);
    if (!record) return null;
    if (record.expires_at < this._now()) { this.#remove(fingerprint); return null; }
    if (record.session_id !== sessionId) return null;
    if (record.redeemed.length < record.required) return null;
    this.#remove(fingerprint);
    return record;
  }

  /** Bekleyen kaydı (tüketmeden) okur — hook'un "zaten istedim mi?" kontrolü. */
  peek(fingerprint) {
    const record = this.#read(fingerprint);
    if (record && record.expires_at < this._now()) { this.#remove(fingerprint); return null; }
    return record;
  }

  /**
   * Bir oturumda onay bekleyen istekler — `/chat` yanıtının `confirm_pending`
   * alanı için. Uzaktaki istemci "ajan neden duraksadı?" sorusunu polling
   * yaparken cevaplayabilsin diye var.
   *
   * **Sözleşme (istemci buna göre yazıldı):** `token` alanı YALNIZCA CONFIRM
   * girdilerinde bulunur. BLOCK'ta alan `null` DEĞİL, hiç YOKTUR — istemci
   * ikisini `has()` ile ayırt ediyor, `null` göndermek o ayrımı bozardı.
   */
  pendingForSession(sessionId) {
    const out = [];
    try {
      if (!existsSync(this._dir)) return out;
      for (const name of readdirSync(this._dir)) {
        if (!name.endsWith(".json")) continue;
        const record = this.#readPath(join(this._dir, name));
        if (!record || record.session_id !== sessionId) continue;
        if (record.expires_at < this._now()) continue;
        if (record.redeemed.length >= record.required) continue;
        const entry = {
          fingerprint: record.fingerprint,
          tier: record.tier,
          command_preview: record.command_preview,
          redeemed: record.redeemed.length,
          required: record.required,
          expires_at: record.expires_at,
        };
        if (record.caller_token) entry.token = record.caller_token;
        out.push(entry);
      }
    } catch { /* teşhis alanı — hata akışı bozmasın */ }
    return out;
  }

  /** Süresi dolmuş kayıtları temizler; silinen sayısını döndürür. */
  purgeExpired() {
    let removed = 0;
    try {
      if (!existsSync(this._dir)) return 0;
      for (const name of readdirSync(this._dir)) {
        if (!name.endsWith(".json")) continue;
        const record = this.#readPath(join(this._dir, name));
        if (!record || record.expires_at < this._now()) {
          rmSync(join(this._dir, name), { force: true });
          removed++;
        }
      }
    } catch { /* temizlik best-effort */ }
    return removed;
  }

  #path(fingerprint) {
    if (!/^[0-9a-f]{64}$/.test(String(fingerprint))) throw new ConfirmError("bad_fingerprint", "Geçersiz parmak izi.");
    return join(this._dir, `${fingerprint}.json`);
  }

  #read(fingerprint) {
    return this.#readPath(this.#path(fingerprint));
  }

  #readPath(path) {
    try {
      if (!existsSync(path)) return null;
      return JSON.parse(readFileSync(path, "utf-8"));
    } catch {
      return null;
    }
  }

  #write(fingerprint, record) {
    mkdirSync(this._dir, { recursive: true, mode: 0o700 });
    writeFileSync(this.#path(fingerprint), JSON.stringify(record), { mode: 0o600 });
  }

  #remove(fingerprint) {
    try { rmSync(this.#path(fingerprint), { force: true }); } catch { /* yok sayılır */ }
  }
}

/** Kademeye göre kaç bağımsız jeton gerekir. */
export function requiredTokens(tier) {
  if (tier === "BLOCK") return 2;
  if (tier === "CONFIRM") return 1;
  return 0;
}
