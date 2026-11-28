/**
 * REDACT-WRITE-1 — Bridge'in yazma yolundaki sır maskelemesi.
 *
 * Testlerin çoğu, diskte GERÇEKTEN bulunmuş sır biçimlerini kullanır
 * (bkz. `_redact.js` docstring'i): conv_history'ye düşen `JWT_SECRET`,
 * root_actions.log'daki GitHub PAT'ı ve `POSTGRES_PASSWORD`.
 *
 * `node --test scripts/claude-code-bridge/test/` ile koşar.
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { redact, redactCounted } from "../_redact.js";

describe("_redact — diskte gerçekten bulunmuş sırlar", () => {
  it("JWT_SECRET / JWT_REFRESH_SECRET (2026-08-16 conv_history olayı)", () => {
    const grepOutput = [
      "JWT_SECRET=1a2b3c4d5e6f7a8b9c0d1a2b3c4d5e6f",
      "JWT_REFRESH_SECRET=aa11bb22cc33dd44ee55ff66",
    ].join("\n");
    const out = redact(grepOutput);
    assert.ok(!out.includes("1a2b3c4d5e6f7a8b9c0d1a2b3c4d5e6f"));
    assert.ok(!out.includes("aa11bb22cc33dd44ee55ff66"));
    assert.match(out, /JWT_SECRET=<redacted>/);
    assert.match(out, /JWT_REFRESH_SECRET=<redacted>/);
  });

  it("git remote -v çıktısındaki GitHub PAT'ı", () => {
    const line = "origin  https://maintainer:ghp_abcdefghijklmnopqrstuvwxyz0123 @github.com/x/y.git (fetch)";
    assert.ok(!redact(line).includes("ghp_abcdefghijklmnopqrstuvwxyz0123"));
  });

  it("docker exec env çıktısındaki POSTGRES_PASSWORD", () => {
    const out = redact("POSTGRES_PASSWORD=s3cr3t-parola-degeri");
    assert.equal(out, "POSTGRES_PASSWORD=<redacted>");
  });

  it("URL'ye gömülü parola — yalnızca parola maskelenir", () => {
    const out = redact("postgres://owner:cokGizli123@localhost:5432/db");
    assert.match(out, /postgres:\/\/owner:<redacted>@localhost/);
  });

  it("Anthropic / Telegram / Bearer biçimleri", () => {
    assert.ok(!redact("ANTHROPIC_API_KEY: sk-ant-api03-abcdefghijklmnop").includes("api03-abcdefghijklmnop"));
    assert.ok(!redact("https://api.telegram.org/bot8123456789:AAH_gercek_token_degeri_1234567890/x")
      .includes("AAH_gercek_token_degeri_1234567890"));
    assert.ok(!redact("Authorization: Bearer eyJhbGciOi.abcdefghijkl.mnopqrst").includes("eyJhbGciOi"));
  });
});

describe("_redact — yanlış pozitifi sınırlayan kurallar", () => {
  it("token SAYAÇLARI korunur (bridge.log'un %85'i bu satırlar)", () => {
    const line = '{"input_tokens":33,"output_tokens":1200,"cache_read_tokens":5}';
    assert.equal(redact(line), line);
  });

  it("env REFERANSI maskelenmez (değer değil, ad)", () => {
    assert.equal(redact("CC_ADMIN_JWT_SECRET=$JWT_FROM_ENV"), "CC_ADMIN_JWT_SECRET=$JWT_FROM_ENV");
  });

  it("anlamsız değerler korunur (okunabilirlik)", () => {
    assert.equal(redact('{"secret_feature_enabled": false}'), '{"secret_feature_enabled": false}');
    assert.equal(redact("PASSWORD=<redacted>"), "PASSWORD=<redacted>");
  });

  it("boş / metin olmayan girdide patlamaz", () => {
    assert.equal(redact(""), "");
    assert.equal(redact(null), "");
    assert.equal(redact(undefined), "");
  });
});

describe("_redact — sayaç", () => {
  it("kaç maskeleme yapıldığını bildirir", () => {
    const [, n] = redactCounted("A=ghp_abcdefghijklmnopqrstuvwxyz0123 ve PASSWORD=xyz123");
    assert.equal(n, 2);
  });

  it("sır yoksa metne dokunmaz", () => {
    const [out, n] = redactCounted("ls -la /home/user");
    assert.equal(n, 0);
    assert.equal(out, "ls -la /home/user");
  });
});

describe("maskeleme doğrusal sürede biter (Sonar S8786)", () => {
  for (const [name, text] of [
    ["uzun rakam dizisi", "1".repeat(50000)],
    ["sayaç anahtarında uzun tırnak dizisi", `${'"'.repeat(50000)}x=12`],
  ]) {
    it(name, () => {
      const started = process.hrtime.bigint();
      redact(text);
      const ms = Number(process.hrtime.bigint() - started) / 1e6;
      assert.ok(ms < 250, `${ms.toFixed(0)} ms`);
    });
  }
});

describe("SEC-SKILL-P16A-022 — PSSWRD / ENCRYPTION_KEY / _HASH anahtar adları", () => {
  for (const name of ["SYSTEM_PSSWRD", "BACKUP_ENCRYPTION_KEY", "REMOTE_PASSWORD_HASH", "ADMIN_HASH"]) {
    it(`${name} değeri maskelenir`, () => {
      const out = redact(`${name}=Zq7fakeValue12345`);
      assert.ok(!out.includes("Zq7fakeValue12345"), `sır sızdı: ${out}`);
    });
  }
});
