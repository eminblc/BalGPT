/**
 * Cloudflare Access JWT doğrulaması — kenar (edge) kimlik katmanı.
 *
 * 99-root'un `routers/_cf_guard.py`'siyle aynı üç kontrol, aynı gerekçelerle:
 *   1. `CF-Ray` başlığı — Cloudflare'den geçmeyen istek bu başlığa sahip olmaz.
 *   2. Ham TCP kaynağı loopback olmalı — süreç zaten 127.0.0.1'i dinler,
 *      trafiğin tek meşru kaynağı aynı makinedeki `cloudflared`'dir.
 *   3. `Cf-Access-Jwt-Assertion` — takım domain'inin JWKS'i ile RS256 imza +
 *      `iss` / `aud` / `nbf` / `exp` doğrulaması.
 *
 * **AYRI AUD (owner'in şartı):** cc-admin kendi Cloudflare Access
 * Application'ını kullanır (`CC_ADMIN_CF_AUD`). `/remote/*` ya da
 * `/remote-cc/*` için basılmış bir Access jetonu buraya GEÇMEZ — aksi hâlde
 * o yüzeylerden birine erişimi olan, root yetkili admin kanalına da erişmiş
 * olurdu. Bu, RCC-CF-AUD-1'de 99-root için verilen kararın cc_admin'e
 * uygulanmış hâlidir.
 *
 * **ISS (AUDIT-020):** `aud` tek başına yeterli değil — jetonu KİMİN bastığı
 * da bağlanmalı. `iss` beklenen değere (`https://<takım domain'i>`) eşit
 * olmalı: JWKS'i başka bir takım domain'inden çekmeyiz, ama `iss` kontrolü
 * yapılandırmanın yanlışlıkla başka bir takıma kaydığı (ya da bir gün birden
 * çok anahtar kaynağının devreye girdiği) durumda jetonun kaynağını açıkça
 * doğrular. **NBF (AUDIT-020):** henüz geçerli olmayan bir jeton kabul
 * edilmez; küçük saat kayması için 60 sn tolerans tanınır.
 *
 * JWKS önbelleği: anahtarlar `cacheTtlMs` boyunca saklanır. Yenileme
 * başarısız olursa ÖNCEKİ anahtarlar kullanılmaya devam eder (Cloudflare
 * anahtarları nadiren döner; ağ hıçkırığında kapıyı kilitlemek, bayat anahtar
 * kullanmaktan daha kötü bir varsayılandır). Hiç anahtar yüklenememişse
 * fail-closed: doğrulama başarısız olur.
 */

import { createPublicKey, verify as cryptoVerify } from "node:crypto";
import { trimTrailingChar } from "../text.mjs";

/** `nbf` için tanınan saat kayması payı (ms) — kenar ile yerel saat arası. */
const CLOCK_SKEW_MS = 60_000;

export class CfAccessError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "CfAccessError";
    this.code = code;
  }
}

export class CloudflareAccessVerifier {
  constructor({ teamDomain, aud, fetchImpl = globalThis.fetch, cacheTtlMs = 3_600_000, now = () => Date.now(), timeoutMs = 10_000 }) {
    this._team = trimTrailingChar(String(teamDomain || "").replace(/^https?:\/\//, ""), "/");
    this._aud = String(aud || "");
    this._fetch = fetchImpl;
    this._cacheTtl = cacheTtlMs;
    this._now = now;
    this._timeoutMs = timeoutMs;
    this._keys = new Map();       // kid → KeyObject
    this._loadedAt = 0;
  }

  /**
   * @param {string} token `Cf-Access-Jwt-Assertion` başlığının değeri
   * @returns {Promise<{sub: string, email?: string, aud: string[]}>}
   */
  async verify(token) {
    if (!this._team || !this._aud) throw new CfAccessError("not_configured", "Cloudflare Access yapılandırılmamış.");

    const parts = String(token ?? "").split(".");
    if (parts.length !== 3) throw new CfAccessError("malformed", "Access jetonu biçimi geçersiz.");
    const [head, body, signature] = parts;

    let header;
    let claims;
    try {
      header = JSON.parse(fromB64url(head));
      claims = JSON.parse(fromB64url(body));
    } catch {
      throw new CfAccessError("malformed", "Access jetonu çözülemedi.");
    }
    if (header?.alg !== "RS256") throw new CfAccessError("bad_alg", "Yalnızca RS256 kabul edilir.");

    const key = await this.#keyFor(header.kid);
    const valid = cryptoVerify(
      "RSA-SHA256",
      Buffer.from(`${head}.${body}`),
      key,
      Buffer.from(signature.replace(/-/g, "+").replace(/_/g, "/"), "base64"),
    );
    if (!valid) throw new CfAccessError("bad_signature", "Access jetonu imzası doğrulanamadı.");

    const issuer = trimTrailingChar(String(claims.iss ?? ""), "/");
    if (issuer !== `https://${this._team}`) throw new CfAccessError("bad_iss", "Access jetonu bu takım domain'inden değil.");

    const audience = Array.isArray(claims.aud) ? claims.aud : [claims.aud].filter(Boolean);
    if (!audience.includes(this._aud)) throw new CfAccessError("bad_aud", "Access jetonu bu uygulama için değil.");
    if (claims.nbf && claims.nbf * 1000 > this._now() + CLOCK_SKEW_MS) {
      throw new CfAccessError("not_yet_valid", "Access jetonu henüz geçerli değil.");
    }
    if (!claims.exp || claims.exp * 1000 < this._now()) throw new CfAccessError("expired", "Access jetonunun süresi doldu.");

    return { sub: claims.sub ?? "", email: claims.email, aud: audience };
  }

  async #keyFor(kid) {
    if (this.#stale()) await this.#refresh();
    let key = this._keys.get(kid);
    if (!key) {
      // Bilinmeyen kid: anahtar dönmüş olabilir — bir kez zorla yenile.
      await this.#refresh(true);
      key = this._keys.get(kid);
    }
    if (!key) throw new CfAccessError("unknown_kid", "Access imzalama anahtarı bulunamadı.");
    return key;
  }

  #stale() {
    return this._keys.size === 0 || this._now() - this._loadedAt > this._cacheTtl;
  }

  async #refresh(force = false) {
    if (!force && !this.#stale()) return;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), this._timeoutMs);
    try {
      const resp = await this._fetch(`https://${this._team}/cdn-cgi/access/certs`, { signal: controller.signal });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const doc = await resp.json();
      const keys = new Map();
      for (const jwk of doc?.keys ?? []) {
        if (!jwk?.kid || jwk.kty !== "RSA") continue;
        try {
          keys.set(jwk.kid, createPublicKey({ key: jwk, format: "jwk" }));
        } catch { /* tek bozuk anahtar tümünü düşürmesin */ }
      }
      if (keys.size) {
        this._keys = keys;
        this._loadedAt = this._now();
      }
    } catch (err) {
      // Eski anahtarlar duruyorsa onlarla devam (modül docstring'i).
      if (this._keys.size === 0) throw new CfAccessError("jwks_unavailable", `Access anahtarları alınamadı: ${err.message}`);
    } finally {
      clearTimeout(timer);
    }
  }
}

/**
 * İstek başlıklarını + ham TCP kaynağını denetleyen kapı.
 * `bypass=true` YALNIZCA yerel geliştirme içindir.
 */
export class CfAccessGuard {
  constructor({ verifier, bypass = false }) {
    this._verifier = verifier;
    this._bypass = bypass;
  }

  /**
   * @returns {Promise<{ok: true, identity: object} | {ok: false, reason: string}>}
   */
  async check(req) {
    if (this._bypass) return { ok: true, identity: { sub: "bypass", email: "dev@local" } };

    if (!req.headers["cf-ray"]) return { ok: false, reason: "cf_ray_missing" };

    const peer = req.socket?.remoteAddress ?? "";
    if (!isLoopback(peer)) return { ok: false, reason: "non_loopback_peer" };

    const assertion = req.headers["cf-access-jwt-assertion"];
    if (!assertion) return { ok: false, reason: "assertion_missing" };

    try {
      const identity = await this._verifier.verify(assertion);
      return { ok: true, identity };
    } catch (err) {
      return { ok: false, reason: err.code || "invalid_assertion" };
    }
  }
}

export function isLoopback(address) {
  const addr = String(address || "").replace(/^::ffff:/, "");
  return addr === "127.0.0.1" || addr === "::1" || addr.startsWith("127.");
}

function fromB64url(value) {
  return Buffer.from(String(value).replace(/-/g, "+").replace(/_/g, "/"), "base64").toString("utf-8");
}
