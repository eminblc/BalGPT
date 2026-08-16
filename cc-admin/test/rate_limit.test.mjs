/**
 * Hız sınırı + kimlik doğrulama kilidi testleri (saat enjekte edilerek).
 *
 * HTTP testleri bu sınırları gevşetir (hepsi aynı IP'den gelir); gerçek
 * davranış burada, zamana bağımlı olmadan doğrulanır.
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { AuthLockout, RateLimiter } from "../src/http/rate_limit.mjs";
import { ClientCredentialsVerifier, JwtError, JwtService } from "../src/http/jwt.mjs";

describe("RateLimiter", () => {
  it("pencere içinde limiti aşan isteği reddeder", () => {
    let clock = 1_000_000;
    const limiter = new RateLimiter({ limit: 3, windowMs: 60_000, now: () => clock });
    for (let i = 0; i < 3; i++) assert.equal(limiter.check("ip1").allowed, true, `${i}. istek geçmeli`);
    const blocked = limiter.check("ip1");
    assert.equal(blocked.allowed, false);
    assert.ok(blocked.retryAfterSeconds > 0 && blocked.retryAfterSeconds <= 60);
  });

  it("pencere kayınca yeniden izin verir", () => {
    let clock = 1_000_000;
    const limiter = new RateLimiter({ limit: 1, windowMs: 60_000, now: () => clock });
    assert.equal(limiter.check("ip").allowed, true);
    assert.equal(limiter.check("ip").allowed, false);
    clock += 60_001;
    assert.equal(limiter.check("ip").allowed, true);
  });

  it("anahtarlar birbirinden bağımsızdır", () => {
    const limiter = new RateLimiter({ limit: 1 });
    assert.equal(limiter.check("a").allowed, true);
    assert.equal(limiter.check("b").allowed, true);
  });
});

describe("AuthLockout", () => {
  it("eşiğe gelince kilitler", () => {
    let clock = 5_000_000;
    const lockout = new AuthLockout({ threshold: 3, lockoutMinutes: 15, now: () => clock });
    assert.equal(lockout.recordFailure("ip").locked, false);
    assert.equal(lockout.recordFailure("ip").locked, false);
    assert.equal(lockout.recordFailure("ip").locked, true);
    assert.equal(lockout.isLocked("ip"), true);
    assert.equal(lockout.lockedMinutesRemaining("ip"), 15);
  });

  it("süre dolunca kilit kalkar", () => {
    let clock = 5_000_000;
    const lockout = new AuthLockout({ threshold: 1, lockoutMinutes: 15, now: () => clock });
    lockout.recordFailure("ip");
    assert.equal(lockout.isLocked("ip"), true);
    clock += 15 * 60_000 + 1;
    assert.equal(lockout.isLocked("ip"), false);
  });

  it("başarılı doğrulama sayacı sıfırlar", () => {
    const lockout = new AuthLockout({ threshold: 3 });
    lockout.recordFailure("ip");
    lockout.reset("ip");
    assert.equal(lockout.recordFailure("ip").count, 1);
  });
});

describe("JwtService", () => {
  const SECRET = "http-test-jwt-secret-en-az-32-karakter!!";

  it("ürettiği jetonu doğrular", () => {
    const jwt = new JwtService({ secret: SECRET });
    const { token } = jwt.issue("rcc", ["chat"]);
    const claims = jwt.verify(token);
    assert.equal(claims.sub, "rcc");
    assert.deepEqual(claims.scope, ["chat"]);
    assert.ok(claims.jti);
  });

  it("alg:none saldırısını reddeder", () => {
    const jwt = new JwtService({ secret: SECRET });
    const head = Buffer.from(JSON.stringify({ alg: "none", typ: "JWT" })).toString("base64url");
    const body = Buffer.from(JSON.stringify({ iss: "cc-admin", sub: "sahte", exp: 9_999_999_999 })).toString("base64url");
    assert.throws(() => jwt.verify(`${head}.${body}.`), (e) => e instanceof JwtError && e.code === "bad_alg");
  });

  it("başka anahtarla imzalanmış jetonu reddeder", () => {
    const mine = new JwtService({ secret: SECRET });
    const theirs = new JwtService({ secret: "bambaska-bir-jwt-secret-32-karakter!!" });
    assert.throws(() => mine.verify(theirs.issue("x", []).token), (e) => e.code === "bad_signature");
  });

  it("süresi dolmuş jetonu reddeder", () => {
    let clock = 1_700_000_000_000;
    const jwt = new JwtService({ secret: SECRET, ttlMinutes: 30, now: () => clock });
    const { token } = jwt.issue("x", []);
    clock += 31 * 60_000;
    assert.throws(() => jwt.verify(token), (e) => e.code === "expired");
  });

  it("zayıf secret ile kurulamaz", () => {
    assert.throws(() => new JwtService({ secret: "kisa" }));
  });
});

describe("ClientCredentialsVerifier", () => {
  it("doğru çifti kabul, yanlışı reddeder", () => {
    const verifier = new ClientCredentialsVerifier({ clientId: "rcc", clientSecret: "sir-degeri-uzun" });
    assert.equal(verifier.verify("rcc", "sir-degeri-uzun"), true);
    assert.equal(verifier.verify("rcc", "yanlis"), false);
    assert.equal(verifier.verify("baskasi", "sir-degeri-uzun"), false);
  });

  it("yapılandırılmamışsa hiçbir şeyi kabul etmez", () => {
    const verifier = new ClientCredentialsVerifier({ clientId: "", clientSecret: "" });
    assert.equal(verifier.verify("", ""), false);
  });
});
