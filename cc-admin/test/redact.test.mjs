/**
 * Sır maskeleme testleri — audit'e sır düşmemesinin garantisi.
 *
 * Vakalar 99-root'ta ÖLÇÜLEN gerçek sızıntı biçimlerinden alındı
 * (`features/remote_cc/log_access.py` docstring'i): `git remote -v`
 * çıktısındaki GitHub PAT'ı, `docker exec … env` çıktısındaki
 * POSTGRES_PASSWORD, PTY denetimindeki MINIO_ROOT_PASSWORD.
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { SecretRedactor } from "../src/audit/redact.mjs";

const R = new SecretRedactor();
const redact = (t) => R.redact(t)[0];

describe("önekli kimlik bilgileri", () => {
  const cases = [
    ["sk-ant-api03-AbCdEf123456789012345678", "Anthropic anahtarı"],
    ["github_pat_11ABCDEFG0abcdefghijklmnop", "GitHub PAT"],
    ["ghp_abcdefghijklmnopqrstuvwxyz0123456789", "GitHub token"],
    ["AKIAIOSFODNN7EXAMPLE", "AWS anahtarı"],
    ["xoxb-" + "123456789012-abcdefghijklmno", "Slack token"],
    ["eyJAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA.BBBBBBBBBBBBBBBBBBBBBBBBBBB.CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC", "JWT"],
    ["8123456789:AAHqwertyuiopasdfghjklzxcvbnm12345678", "Telegram bot token"],
  ];
  for (const [secret, label] of cases) {
    it(`${label} maskelenir`, () => {
      const out = redact(`komut çıktısı: ${secret} son`);
      assert.ok(!out.includes(secret), `sır sızdı: ${out}`);
      assert.ok(out.includes("<redacted>"));
    });
  }
});

describe("ölçülmüş gerçek sızıntı biçimleri", () => {
  it("git remote -v içindeki PAT'lı URL", () => {
    const line = "origin  https://maintainer:github_pat_11ABCDE0abcdefghijklmnopqrs@github.com/maintainer/BalGPT.git (fetch)";
    const out = redact(line);
    assert.ok(!out.includes("github_pat_11ABCDE0abcdefghijklmnopqrs"));
    assert.ok(out.includes("github.com/maintainer/BalGPT.git"), "sır dışındaki bilgi korunmalı");
  });

  it("env çıktısındaki POSTGRES_PASSWORD", () => {
    // Değer ayrı sabitte: kaynakta `…PASSWORD=<değer>` düz kalıbı olmasın (Sonar S2068).
    const value = "s3cr3t-uzun-parola-degeri";
    const out = redact(`POSTGRES_PASSWORD=${value}`);
    assert.ok(!out.includes(value));
  });

  it("export edilen GITHUB_ACCESS_TOKEN", () => {
    const out = redact("export GITHUB_ACCESS_TOKEN=abc123def456ghi789");
    assert.ok(!out.includes("abc123def456ghi789"));
  });

  it("JSON gövdesindeki api_key alanı", () => {
    const out = redact('{"api_key": "cok-gizli-anahtar-degeri", "user": "owner"}');
    assert.ok(!out.includes("cok-gizli-anahtar-degeri"));
    assert.ok(out.includes("owner"), "sır olmayan alan korunmalı");
  });

  it("Authorization: Bearer başlığı", () => {
    const out = redact("curl -H 'Authorization: Bearer abcdefghijklmnop123456'");
    assert.ok(!out.includes("abcdefghijklmnop123456"));
  });
});

describe("yanlış pozitif frenleri", () => {
  it("token SAYAÇLARI maskelenmez (teşhis için değerli)", () => {
    const out = redact('{"input_tokens":33,"output_tokens":1200}');
    assert.ok(out.includes("1200"), `sayaç maskelenmemeli: ${out}`);
  });

  it("env referansı maskelenmez", () => {
    assert.ok(redact("TOKEN=$CC_ADMIN_TOKEN").includes("$CC_ADMIN_TOKEN"));
  });

  it("boolean/anlamsız değerler maskelenmez", () => {
    assert.ok(redact('"secret_feature_enabled": false').includes("false"));
  });

  it("sır içermeyen komut aynen kalır", () => {
    const cmd = "systemctl restart personal-agent.service && journalctl -u personal-agent -n 50";
    assert.equal(redact(cmd), cmd);
  });
});

describe("redactValue — iç içe nesne", () => {
  it("nesnenin tüm string alanlarını maskeler", () => {
    const [out, count] = R.redactValue({
      tool: "Bash",
      input: { command: "curl -H 'Authorization: Bearer abcdefghijklmnop123456' https://x" },
      nested: [{ api_key: "gizli-anahtar-1234" }],
    });
    assert.ok(count >= 2);
    assert.ok(!JSON.stringify(out).includes("abcdefghijklmnop123456"));
    assert.ok(!JSON.stringify(out).includes("gizli-anahtar-1234"));
    assert.equal(out.tool, "Bash");
  });

  it("sayısal/boolean alanlara dokunmaz", () => {
    const [out] = R.redactValue({ n: 5, ok: true, list: [1, 2, 3] });
    assert.deepEqual(out, { n: 5, ok: true, list: [1, 2, 3] });
  });
});

describe("maskeleme doğrusal sürede biter (Sonar S8786)", () => {
  // Günlük satırları saldırganın etkileyebileceği metin taşır; geri izlemeli desen uzun bir
  // rakam / boşluk dizisinde karesel süreye giriyordu (50 bin rakam ≈ 2 sn).
  for (const [name, text] of [
    ["uzun rakam dizisi", "1".repeat(50000)],
    ["sayaç anahtarında uzun boşluk", `tokens${" ".repeat(50000)}x: 12`],
    ["sayaç anahtarında uzun tırnak dizisi", `${'"'.repeat(50000)}x=12`],
  ]) {
    it(name, () => {
      const started = process.hrtime.bigint();
      redact(text);
      const ms = Number(process.hrtime.bigint() - started) / 1e6;
      assert.ok(ms < 250, `${ms.toFixed(0)} ms`);
    });
  }

  it("telegram jetonu rakam dizisinin ortasından da başlasa maskelenir", () => {
    const out = redact("bot8123456789:AAHrandomsecretvalue0123456789abcdefghi/sendMessage");
    assert.ok(!out.includes("AAHrandomsecretvalue0123456789abcdefghi"));
  });
});

describe("SEC-SKILL-P16A-022 — PSSWRD / ENCRYPTION_KEY / _HASH anahtar adları", () => {
  for (const name of ["SYSTEM_PSSWRD", "BACKUP_ENCRYPTION_KEY", "REMOTE_PASSWORD_HASH", "ADMIN_HASH"]) {
    it(`${name} değeri maskelenir`, () => {
      const out = redact(`${name}=Zq7fakeValue12345`);
      assert.ok(!out.includes("Zq7fakeValue12345"), `sır sızdı: ${out}`);
    });
  }
});
