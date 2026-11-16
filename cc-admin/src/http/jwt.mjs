/**
 * HS256 JWT üretimi/doğrulaması — bağımlılıksız (node:crypto).
 *
 * 99-root'un `guards/remote_cc_auth.py::RemoteCcTokenService`'iyle aynı
 * sözleşme: `client_credentials` → kısa ömürlü, scope'lu, `jti` taşıyan
 * HS256 jetonu. Aynı sözleşmenin burada yeniden yazılmasının sebebi,
 * cc_admin'in 99-root'a HİÇBİR bağımlılığının olmaması gerektiğidir
 * (99-root düştüğünde çalışması gereken kanal odur).
 *
 * `pyjwt` yerine elle yazılmasının sebebi: cc-admin'in tek npm bağımlılığı
 * Claude Code CLI'dir. Kurulum yüzeyi ne kadar darsa, `npm install`ın
 * bozulup servisi başlatamaz hâle getirme olasılığı o kadar düşüktür.
 */

import { createHmac, randomBytes, timingSafeEqual } from "node:crypto";

export class JwtError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "JwtError";
    this.code = code;
  }
}

export class JwtService {
  constructor({ secret, ttlMinutes = 30, issuer = "cc-admin", now = () => Date.now() }) {
    if (!secret || secret.length < 32) throw new Error("JwtService: secret en az 32 karakter olmalı");
    this._secret = secret;
    this._ttl = ttlMinutes * 60;
    this._issuer = issuer;
    this._now = now;
  }

  get ttlSeconds() {
    return this._ttl;
  }

  /** @returns {{token: string, expiresIn: number, scope: string[], jti: string}} */
  issue(subject, scope = []) {
    const issuedAt = Math.floor(this._now() / 1000);
    const jti = randomBytes(8).toString("hex");
    const claims = {
      iss: this._issuer,
      sub: String(subject),
      scope: [...scope],
      jti,
      iat: issuedAt,
      exp: issuedAt + this._ttl,
    };
    const head = b64url(JSON.stringify({ alg: "HS256", typ: "JWT" }));
    const body = b64url(JSON.stringify(claims));
    const signature = b64url(this.#sign(`${head}.${body}`));
    return { token: `${head}.${body}.${signature}`, expiresIn: this._ttl, scope: claims.scope, jti };
  }

  /** @returns {{sub: string, scope: string[], jti: string, exp: number}} */
  verify(token) {
    const parts = String(token ?? "").split(".");
    if (parts.length !== 3) throw new JwtError("malformed", "Jeton biçimi geçersiz.");
    const [head, body, signature] = parts;

    let header;
    try {
      header = JSON.parse(fromB64url(head));
    } catch {
      throw new JwtError("malformed", "Başlık çözülemedi.");
    }
    // `alg: none` / algoritma karıştırma saldırısına kapalı: yalnızca HS256.
    if (header?.alg !== "HS256") throw new JwtError("bad_alg", "Yalnızca HS256 kabul edilir.");

    const expected = b64url(this.#sign(`${head}.${body}`));
    const a = Buffer.from(signature);
    const b = Buffer.from(expected);
    if (a.length !== b.length || !timingSafeEqual(a, b)) throw new JwtError("bad_signature", "İmza doğrulanamadı.");

    let claims;
    try {
      claims = JSON.parse(fromB64url(body));
    } catch {
      throw new JwtError("malformed", "Gövde çözülemedi.");
    }
    if (claims.iss !== this._issuer) throw new JwtError("bad_issuer", "Jeton bu servise ait değil.");
    if (!claims.exp || claims.exp * 1000 < this._now()) throw new JwtError("expired", "Jetonun süresi doldu.");
    return { ...claims, scope: Array.isArray(claims.scope) ? claims.scope : [] };
  }

  #sign(input) {
    return createHmac("sha256", this._secret).update(input).digest();
  }
}

/**
 * `client_credentials` doğrulayıcı — sabit tek istemci (RCC-1 ile aynı model).
 * Karşılaştırma sabit zamanlıdır: sır uzunluğu/önek bilgisi zamanlama üzerinden sızmasın.
 */
export class ClientCredentialsVerifier {
  constructor({ clientId, clientSecret }) {
    this._id = String(clientId ?? "");
    this._secret = String(clientSecret ?? "");
  }

  verify(clientId, clientSecret) {
    if (!this._id || !this._secret) return false;
    return safeEqual(clientId, this._id) && safeEqual(clientSecret, this._secret);
  }
}

function safeEqual(a, b) {
  const bufA = Buffer.from(String(a ?? ""));
  const bufB = Buffer.from(String(b ?? ""));
  if (bufA.length !== bufB.length) {
    // Uzunluk farkı zaten sızıyor; yine de sabit maliyetli bir karşılaştırma yap.
    timingSafeEqual(bufB, bufB);
    return false;
  }
  return timingSafeEqual(bufA, bufB);
}

function b64url(value) {
  // Node'un yerleşik base64url'i: `+/` → `-_`, dolgu yok — eski replace zinciriyle aynı çıktı,
  // geri izlemeli `/=+$/` olmadan (S8786).
  return Buffer.from(value).toString("base64url");
}

function fromB64url(value) {
  return Buffer.from(String(value).replace(/-/g, "+").replace(/_/g, "/"), "base64").toString("utf-8");
}
