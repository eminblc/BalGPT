/**
 * Onay jetonu servisi — BLOCK/CONFIRM kademelerinin uygulanma mekanizması.
 *
 * ══════════════════════════════════════════════════════════════════════
 * JETON = HMAC(secret, normalize(tool_name+tool_input) ‖ nonce)
 * ══════════════════════════════════════════════════════════════════════
 * Jeton, onayladığı KOMUTA bağlıdır. owner "cloudflared'i durdur" isteğini
 * onayladığında, ajan onayı alıp başka bir komut çalıştıramaz: parmak izi
 * (fingerprint) tutmazsa onay kaydı bulunamaz.
 *
 * ══════════════════════════════════════════════════════════════════════
 * OTURUM BAĞI NEDEN KALDIRILDI (2026-08-16, yaşanmış arıza)
 * ══════════════════════════════════════════════════════════════════════
 * Önceki sürümde `session_id` de eşleşme şartıydı: bir oturumda alınan onay
 * başka oturumda kullanılamıyordu. Canlıda şu oldu — owner aynı komutu farklı
 * bir `-c` (conversation) ile tekrarladı, oturum kimliği değişti, İLK turda
 * verdiği onaylar sayılmadı, kayıt sıfırdan başladı ve sistem "1/2" dedi.
 * Sebebi ekranda görünmüyordu; onay veren taraf için bu, kırık bir sistemden
 * ayırt edilemez.
 *
 * Artık ilerleme YALNIZCA parmak izine bağlıdır: aynı komut hangi oturumdan
 * tekrarlanırsa tekrarlansın aynı kaydı bulur.
 *
 * KAYBEDİLEN KORUMA VE YERİNE KONANLAR. Oturum bağı bir şeyi engelliyordu:
 * B oturumunun, A oturumu için verilmiş bir onayı "çalması". Bu, parmak izi
 * eşitliği demek olduğu için ancak İKİ oturum AYNI komutu çalıştırmak
 * isterken mümkündür — yani çalınan şey, zaten aynı eylemin onayıdır. Yine de
 * savunma tek katmana bırakılmadı:
 *   1. **Kısa ömür** — kayıt `confirmTtlSeconds` (varsayılan 300 sn) sonra
 *      düşer. Onaylanmış bir parmak izi saatlerce ortada durmaz.
 *   2. **Tek kullanımlık** — `consume()` kaydı SİLER. İkinci oturum aynı
 *      onayla ikinci kez çalıştıramaz; yeni tur, yeni onay.
 *   3. **Köken izi** — kaydın hangi oturumda ÜRETİLDİĞİ (`origin_session`) ve
 *      hangi oturumun TÜKETTİĞİ audit'e yazılır. Farklıysa iz bırakır;
 *      görünmez bir devralma yoktur.
 *   4. ~~**Eşzamanlılık 1**~~ — BU DAYANAK ARTIK YOK. `maxConcurrentJobs`
 *      varsayılanı 3'tür (config.mjs, acil ikinci isteğin 429 busy yememesi
 *      için). Yani "başka oturum" artık yalnızca "aynı ajanın sonraki
 *      denemesi" değil, GERÇEKTEN eşzamanlı ikinci bir oturum olabilir.
 *      Kalan 1-3 geçerliliğini korur ve savunmanın tamamı odur: aynı parmak
 *      izini isteyen iki eşzamanlı oturum TEK onay turunu paylaşır (decision.mjs
 *      `peek` → `attachSession`), onayı hangisi önce `consume()` ederse o
 *      çalıştırır, diğeri yeni tur açmak zorunda kalır. Paylaşılan şey aynı
 *      komutun onayı olduğu için bu kabul edilebilir; ama artık "zaten tek
 *      oturum var" diye değil, BİLİNÇLİ bir kabul olarak.
 *
 * Jeton payload'ında `sid` alanı KALIR ama artık bir ŞART değil, bir KAYITTIR:
 * doğrulamada karşılaştırılmaz, yalnızca denetim satırına yazılır.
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
 *
 * BEKLEME KİPİ (CCA-CONFIRM-WAIT): hook aynı çağrıda beklediği için TUR
 * penceresi bekleme süresidir (vars. 30 dk) — owner'in bağlantıya basması için.
 * "Kısa ömür" savunması korunur: onay TAMAMLANDIĞI anda kaydın ömrü
 * `CC_ADMIN_CONFIRM_TTL_SECONDS`e (300 sn) indirilir (redeem) ve bekleyen hook
 * onu ~1 sn içinde tüketir; tüketim atomiktir (rename), yazım atomiktir.
 */

import { createHmac, createHash, randomBytes, timingSafeEqual } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, readdirSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { trimTrailingChar } from "../text.mjs";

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

  /**
   * Ayraç NUL (U+0000): araç adı ile girdi arasına, ikisinde de geçemeyecek
   * bir bayt girer — yoksa `("ab", …)` ile `("a", "b…")` aynı kanonik dizeyi
   * üretip aynı onaya bağlanabilirdi.
   *
   * Kaynakta KAÇIŞ DİZİSİ olarak yazılır, ham 0x00 baytı olarak DEĞİL. Sebep
   * araçsal: ham bayt bu dosyayı git için ikili (binary) yapıyordu; onay
   * ZORLAMASININ yapıldığı dosyanın yaması ne gözden geçirilebiliyor ne
   * birleştirilebiliyordu — gözden geçirilemeyen guard, guard değildir.
   * Çalışma zamanında dize aynıdır; parmak izleri değişmez (confirm.test.mjs
   * bunu sabit vektörle doğrular).
   */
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

/**
 * UTF-16 kod birimi sırası — `Array#sort`'un varsayılanıyla aynı, ama açık (Sonar S2871).
 * Parmak izi yerel ayardan bağımsız olmalı; `localeCompare` bu yüzden BİLEREK kullanılmaz.
 */
function byCodeUnit(a, b) {
  if (a < b) return -1;
  return a > b ? 1 : 0;
}

function stableStringify(value) {
  if (value === null || typeof value !== "object") return JSON.stringify(value) ?? "null";
  if (Array.isArray(value)) return `[${value.map(stableStringify).join(",")}]`;
  const keys = Object.keys(value).sort(byCodeUnit);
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
    this._publicUrl = trimTrailingChar(publicUrl, "/");
    this._now = now;
  }

  get ttlSeconds() {
    return this._ttl;
  }

  /**
   * @param {{fingerprint: string, sessionId: string, tier: string, index: number}} spec
   * @returns {{token: string, nonce: string, expiresAt: number, url: string}}
   *
   * `sid` payload'da KALIR ama doğrulamada karşılaştırılmaz (modül
   * docstring'i, "oturum bağı neden kaldırıldı") — köken izidir.
   */
  mint({ fingerprint, sessionId, tier, index, ttlSeconds = this._ttl }) {
    const nonce = randomBytes(12).toString("hex");
    // `ttlSeconds`: bekleyen hook'ta (CCA-CONFIRM-WAIT) jeton, onay turu kadar
    // yaşar (varsayılan 30 dk) — owner'in bağlantıya basması için pencere.
    // Onaydan SONRAKİ pencere ayrıdır ve kısadır (ApprovalStore.redeem).
    const expiresAt = Math.ceil(this._now() / 1000 + ttlSeconds);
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
      throw new ConfirmError("expired", "Jetonun süresi doldu (onay penceresi kapandı).");
    }
    return payload;
  }

  #sign(body) {
    return createHmac("sha256", this._secret).update(body).digest();
  }
}

function b64url(value) {
  // Node'un yerleşik base64url'i: `+/` → `-_`, dolgu yok — eski replace zinciriyle aynı çıktı,
  // geri izlemeli `/=+$/` olmadan (S8786).
  return Buffer.from(value).toString("base64url");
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
   *
   * `commandFull` ve `rules` KAYDA yazılır çünkü onay sayfası (`/confirm/…`)
   * onları gösterir ve sayfayı çizen süreç (HTTP servisi) kalıp dosyasını
   * yeniden değerlendirmez — kararı VEREN taraf hook'tur, gösterilen gerekçe
   * de o kararın gerekçesi olmalıdır.
   */
  createPending({
    fingerprint, sessionId, tier, required, nonces, toolName,
    commandPreview, commandFull = "", commandTruncated = false, rules = [], requester = null, callerToken = "",
    callerUrl = "", ttlSeconds = this._ttl,
  }) {
    const record = {
      fingerprint,
      // Kaydın ÜRETİLDİĞİ oturum. Artık bir ŞART değil (modül docstring'i);
      // denetim satırında "kim istemişti / kim çalıştırdı" ayrımı için durur.
      origin_session: sessionId,
      // Bu parmak izini isteyen TÜM oturumlar — `/chat` yanıtındaki
      // `confirm_pending` listesi buna bakar, `origin_session`a değil.
      sessions: sessionId ? [sessionId] : [],
      tier,
      required,
      nonces,
      redeemed: [],
      tool_name: toolName,
      command_preview: commandPreview,
      command_full: commandFull || commandPreview,
      // true → `command_full` üst sınırda kırpıldı; sayfa kör onaya karşı uyarır.
      command_truncated: Boolean(commandTruncated),
      rules,
      requester: requester || null,
      created_at: this._now(),
      expires_at: this._now() + ttlSeconds * 1000,
    };
    if (callerToken) record.caller_token = callerToken;
    // BİRİNCİ jetonun bağlantısı — iki kademede de. Bekleyen hook'ta ajan
    // jetonu hiç görmez; çağıran onu iş durumundan (`GET /jobs/{id}` →
    // `pending_confirm.url`, yalnız job sahibine) alır. İKİNCİ jeton (owner'in)
    // burada YOKTUR: kayıtta yalnız nonce'u durur, jetonun kendisi yalnız
    // Telegram'a gider.
    if (callerUrl) record.caller_url = callerUrl;
    this.#write(fingerprint, record);
    return record;
  }

  /**
   * Aynı parmak izini BAŞKA bir oturum da isterse o oturumu kayda ekler.
   * Böylece ikinci oturumun `/chat` yanıtı da `confirm_pending` görür —
   * "ajan neden duraksadı?" sorusu her iki oturumda da cevaplanabilir.
   */
  attachSession(fingerprint, sessionId) {
    const record = this.peek(fingerprint);
    if (!record || !sessionId) return record;
    if (!Array.isArray(record.sessions)) record.sessions = [];
    if (record.sessions.includes(sessionId)) return record;
    record.sessions.push(sessionId);
    this.#write(fingerprint, record);
    return record;
  }

  /** Jeton payload'ını kayda işler. @returns {{record, satisfied: boolean}} */
  redeem(payload) {
    const record = this.#readActive(payload.fp);
    if (record.rejected) throw new ConfirmError("rejected", "Bu istek reddedildi; onaylanamaz.");
    if (!record.nonces.includes(payload.n)) throw new ConfirmError("unknown_nonce", "Jeton bu istek için üretilmemiş.");
    if (record.redeemed.includes(payload.n)) throw new ConfirmError("already_redeemed", "Bu jeton zaten kullanıldı.");

    record.redeemed.push(payload.n);
    const satisfied = record.redeemed.length >= record.required;
    // Onay tamamlandı: tur penceresi (bekleyen hook'ta 30 dk) artık gereksiz.
    // Tüketilmemiş, ONAYLANMIŞ bir parmak izi en çok `_ttl` (servis tarafında
    // CC_ADMIN_CONFIRM_TTL_SECONDS, 300 sn) ortada durur — eski "kısa ömür"
    // savunması (modül docstring'i, madde 1) bekleme kipinde de geçerli kalır.
    if (satisfied) {
      record.satisfied_at = this._now();
      record.expires_at = Math.min(record.expires_at, this._now() + this._ttl * 1000);
    }
    this.#write(payload.fp, record);
    return { record, satisfied };
  }

  /**
   * AÇIK RET — zaman aşımını beklemeden isteği düşürür.
   *
   * Kayıt SİLİNMEZ, **mezar taşına** (tombstone) çevrilir. Gerekçe: silseydik
   * ajanın gördüğü şey "kayıt yok"tur ve bu, zaman aşımından ayırt edilemez.
   * owner'in "hayır" demesi ile "cevap vermemesi" farklı bilgilerdir; ajan
   * birincisinde beklemeyi bırakıp yoluna devam etmeli, ikincisinde
   * bekleyebilir. Mezar taşını hook `takeRejection()` ile bir kez okur ve
   * siler; aynı komut sonra tekrar denenirse SIFIRDAN yeni bir onay turu
   * başlar — ret, o turun kararıdır, kalıcı bir yasak değil.
   */
  reject(payload, { identity = "", ip = "" } = {}) {
    const record = this.#readActive(payload.fp);
    if (record.rejected) throw new ConfirmError("already_rejected", "Bu istek zaten reddedildi.");
    if (!record.nonces.includes(payload.n)) throw new ConfirmError("unknown_nonce", "Jeton bu istek için üretilmemiş.");

    record.rejected = { at: this._now(), identity, ip };
    // Kalan jetonlar geçersiz: reddedilen bir istek, ikinci jetonla
    // "yine de" onaylanamamalı.
    record.nonces = [];
    this.#write(payload.fp, record);
    return record;
  }

  /**
   * Reddedilmiş kaydı okur ve SİLER (tek kullanımlık sinyal).
   * Hook, komutu değerlendirmeden önce bunu çağırır.
   */
  takeRejection(fingerprint) {
    const record = this.#read(fingerprint);
    if (!record || !record.rejected) return null;
    if (record.expires_at < this._now()) { this.#remove(fingerprint); return null; }
    this.#remove(fingerprint);
    return record;
  }

  /**
   * Onay tamamlandıysa kaydı TÜKETİR (siler) ve döndürür; aksi hâlde null.
   * Hook, komutu çalıştırmadan hemen önce bunu çağırır — tek kullanımlık
   * olmasının uygulandığı yer burasıdır.
   *
   * `sessionId` yalnızca denetim satırına yazılmak üzere kayda iliştirilir;
   * eşleşme ŞARTI değildir (modül docstring'i).
   */
  consume(fingerprint, sessionId = "") {
    const record = this.#read(fingerprint);
    if (!record) return null;
    if (record.expires_at < this._now()) { this.#remove(fingerprint); return null; }
    if (record.rejected) return null;
    if (record.redeemed.length < record.required) return null;
    // ATOMİK sahiplenme (CCA-CONFIRM-WAIT): bekleyen hook'ta aynı parmak izini
    // bekleyen İKİ süreç onayı aynı saniyede görür. Oku-sonra-sil iki tarafın
    // da "tükettim" demesine izin verirdi — tek onayla komut iki kez çalışırdı.
    // `rename` aynı dosya sisteminde atomiktir: yalnız biri kazanır, diğeri
    // ENOENT alır ve null döner.
    const path = this.#path(fingerprint);
    const claimed = `${path}.consumed-${process.pid}-${randomBytes(4).toString("hex")}`;
    try {
      renameSync(path, claimed);
    } catch {
      return null;
    }
    let owned = record;
    try { owned = JSON.parse(readFileSync(claimed, "utf-8")); } catch { /* okunan kayıtla devam */ }
    try { rmSync(claimed, { force: true }); } catch { /* yok sayılır */ }
    if (owned.rejected || owned.redeemed.length < owned.required) return null;
    // Tüketim işareti: aynı turu bekleyen DİĞER hook "kayıt kayboldu"yu
    // "iptal/kapandı"dan ayırabilsin (bkz. consumedMarker). Jeton/komut taşımaz.
    try {
      writeFileSync(`${path}.done`, JSON.stringify({
        created_at: owned.created_at ?? 0, consumed_at: this._now(), consumed_by_session: sessionId,
      }), { mode: 0o600 });
    } catch { /* teşhis amaçlı — karar akışını bozmaz */ }
    return { ...owned, consumed_by_session: sessionId };
  }

  /**
   * Bir turun TÜKETİLDİĞİNİ söyleyen işaret (consume yazar). `createdAt`
   * verilirse yalnız AYNI tura ait işaret döner — aynı parmak izi için sonradan
   * açılan yeni turun kapanışı eski tüketimle karışmasın.
   */
  consumedMarker(fingerprint, createdAt = null) {
    try {
      const marker = JSON.parse(readFileSync(`${this.#path(fingerprint)}.done`, "utf-8"));
      if (createdAt !== null && marker.created_at !== createdAt) return null;
      return marker;
    } catch {
      return null;
    }
  }

  /**
   * Bir oturumu turdan çıkarır; tur başka oturumca paylaşılmıyorsa KAPATIR
   * (kaydı siler). Bekleyen hook'un süresi dolduğunda, iş iptal edildiğinde ya
   * da iş bittiğinde çağrılır — sahipsiz kalan tur owner'in telefonunda
   * "onaylanabilir" görünmesin; geç basılan bağlantı "bekleyen istek yok" der.
   * @returns {boolean} tur kapandı mı
   */
  releaseSession(fingerprint, sessionId) {
    const record = this.#read(fingerprint);
    if (!record) return false;
    const sessions = (record.sessions ?? []).filter((s) => s !== sessionId);
    if (sessions.length) {
      if (sessions.length !== (record.sessions ?? []).length) {
        record.sessions = sessions;
        this.#write(fingerprint, record);
      }
      return false;
    }
    this.#remove(fingerprint);
    return true;
  }

  /** Oturumun tüm turlarını bırakır. @returns {number} kapanan tur sayısı */
  closeForSession(sessionId) {
    let closed = 0;
    for (const record of this.#records()) {
      if (!(record.sessions ?? []).includes(sessionId)) continue;
      if (this.releaseSession(record.fingerprint, sessionId)) closed++;
    }
    return closed;
  }

  /** Bekleyen kaydı (tüketmeden) okur — hook'un "zaten istedim mi?" kontrolü. */
  peek(fingerprint) {
    const record = this.#read(fingerprint);
    if (record && record.expires_at < this._now()) { this.#remove(fingerprint); return null; }
    return record;
  }

  /**
   * Süre/varlık kontrollerinin TEK yeri — `redeem()` ve `reject()` aynı
   * hataları aynı sırayla vermeli, yoksa ret yolu onay yolundan farklı
   * teşhis üretirdi.
   */
  #readActive(fingerprint) {
    const record = this.#read(fingerprint);
    if (!record) throw new ConfirmError("no_pending_request", "Bu jetona ait bekleyen bir istek yok (süresi dolmuş olabilir).");
    if (record.expires_at < this._now()) {
      this.#remove(fingerprint);
      throw new ConfirmError("expired", "İstek penceresi kapandı; ajan komutu yeniden istemeli.");
    }
    return record;
  }

  /** Onay sayfasının okuduğu salt-okunur görünüm (yan etkisi yoktur). */
  view(fingerprint) {
    return this.peek(fingerprint);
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
    return this.pendingRecordsForSession(sessionId).map((record) => {
      const entry = {
        fingerprint: record.fingerprint,
        tier: record.tier,
        command_preview: record.command_preview,
        redeemed: record.redeemed.length,
        required: record.required,
        expires_at: record.expires_at,
      };
      if (record.caller_token) entry.token = record.caller_token;
      return entry;
    });
  }

  /**
   * Bir oturumda onay bekleyen HAM kayıtlar (en eskisi önce) — çağıranın iş
   * görünümü (`jobs/pending_confirm.mjs`) buradan üretilir. Süresi dolmuş,
   * reddedilmiş ya da tamamlanmış kayıt dönmez.
   */
  pendingRecordsForSession(sessionId) {
    return this.#records()
      // Oturum eşleşmesi `sessions` LİSTESİNE bakar: aynı parmak izini ikinci
      // bir oturum da istediyse ikisi de görür (bkz. attachSession).
      .filter((record) => (record.sessions ?? []).includes(sessionId))
      .filter((record) => record.expires_at >= this._now() && !record.rejected)
      .filter((record) => record.redeemed.length < record.required)
      .sort((a, b) => (a.created_at ?? 0) - (b.created_at ?? 0));
  }

  /** Dizindeki tüm okunabilir kayıtlar — teşhis yolları, hata akışı bozmaz. */
  #records() {
    const out = [];
    try {
      if (!existsSync(this._dir)) return out;
      for (const name of readdirSync(this._dir)) {
        if (!name.endsWith(".json")) continue;
        const record = this.#readPath(join(this._dir, name));
        if (record) out.push(record);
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
        // Çökmüş bir yazım/tüketimden kalan geçici dosya ya da tüketim işareti
        // (bkz. #write, consume): bir dakikadan eskiyse artıktır — işareti
        // okuyan hook'lar saniyede bir yokladığı için o süre fazlasıyla yeter.
        if (/\.json\.(?:tmp-|consumed-|done$)/.test(name)) {
          const path = join(this._dir, name);
          try {
            if (statSync(path).mtimeMs < this._now() - 60_000) { rmSync(path, { force: true }); removed++; }
          } catch { /* yarışta silinmiş olabilir */ }
          continue;
        }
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

  /**
   * ATOMİK yazım (geçici dosya + rename). Bekleyen hook kaydı saniyede bir
   * okur; servis aynı anda onayı işlerken yarım yazılmış bir dosyayı okuyan
   * hook onu "kayıt yok" sanıp turu kapanmış sayardı. Geçici adın `.json`
   * ile bitmemesi bilinçli: dizin taramaları onu kayıt sanmaz.
   */
  #write(fingerprint, record) {
    mkdirSync(this._dir, { recursive: true, mode: 0o700 });
    const path = this.#path(fingerprint);
    const tmp = `${path}.tmp-${process.pid}-${randomBytes(4).toString("hex")}`;
    writeFileSync(tmp, JSON.stringify(record), { mode: 0o600 });
    renameSync(tmp, path);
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
