/**
 * BUG-BR-5 — CLI ortam beyaz listesi testleri.
 *
 * Çalıştırma:  node --test scripts/claude-code-bridge/test/
 * Bağımlılık yok (yalnızca node:test + node:assert).
 *
 * Odak: `.env`den gelen sırların CLI ortamına GEÇMEDİĞİ, CLI'nin çalışması için
 * gereken tabanın (PATH, HOME, ANTHROPIC_ ve CLAUDE_ önekleri) ve ajanın belgeli
 * dayandığı ROOT_DIR'in GEÇTİĞİ, kaçış kapısının (BRIDGE_ENV_PASSTHROUGH) yalnız
 * geçerli değişken adlarını geri açtığı.
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { SpawnEnvFilter, SPAWN_ENV_DEFAULTS } from "../_spawn_env.js";

// Bridge'in gerçek ortamından (systemd `EnvironmentFile=scripts/backend/.env`)
// alınmış sır anahtarları — hiçbiri CLI'ye gitmemeli.
const SECRETS = [
  "TOTP_SECRET", "TOTP_SECRET_ADMIN", "SYSTEM_PSSWRD", "GITHUB_ACCESS_TOKEN",
  "GITHUB_USERNAME", "API_KEY", "WHATSAPP_TOKEN", "WHATSAPP_APP_SECRET",
  "WHATSAPP_VERIFY_TOKEN", "TELEGRAM_BOT_TOKEN", "NGROK_AUTHTOKEN",
  "REMOTE_SESSION_SECRET", "REMOTE_PASSWORD_HASH", "REMOTE_CC_JWT_SECRET",
  "REMOTE_CC_CLIENT_SECRET", "REMOTE_CC_CALLBACK_SECRET",
  "SECRET_EXAMPLE_KEY", "SECRET_EXAMPLE_KEY",
];

describe("SpawnEnvFilter — sırlar", () => {
  it("bilinen sır anahtarlarının hiçbirini aktarmaz", () => {
    const filter = new SpawnEnvFilter();
    const source = Object.fromEntries(SECRETS.map((k) => [k, "gizli"]));
    const env = filter.build(source);
    assert.deepEqual(Object.keys(env), []);
    for (const key of SECRETS) assert.equal(filter.allows(key), false, `${key} sızıyor`);
  });

  it("tanınmayan yeni bir değişkeni varsayılan olarak eler (fail-closed)", () => {
    // Kara liste olsaydı kalıba uymayan bu ad kaçardı; beyaz listede kapalı taraf.
    const filter = new SpawnEnvFilter();
    assert.equal(filter.allows("YENI_SIR_2027"), false);
    assert.deepEqual(filter.build({ YENI_SIR_2027: "x" }), {});
  });
});

describe("SpawnEnvFilter — geçmesi gerekenler", () => {
  it("işletim sistemi tabanını aktarır", () => {
    const filter = new SpawnEnvFilter();
    const env = filter.build({ PATH: "/usr/bin", HOME: "/home/user", LANG: "tr_TR.UTF-8", TZ: "Europe/Istanbul" });
    assert.deepEqual(env, { PATH: "/usr/bin", HOME: "/home/user", LANG: "tr_TR.UTF-8", TZ: "Europe/Istanbul" });
  });

  it("ANTHROPIC_* / CLAUDE_* / LC_* / XDG_* öneklerini aktarır", () => {
    const filter = new SpawnEnvFilter();
    for (const key of ["ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_PERMISSIONS", "LC_ALL", "XDG_RUNTIME_DIR"]) {
      assert.equal(filter.allows(key), true, `${key} elenmemeli`);
    }
  });

  it("ROOT_DIR aktarılır — CLAUDE.md'de Docker tespiti `echo $ROOT_DIR` ile belgeli", () => {
    const filter = new SpawnEnvFilter();
    assert.deepEqual(filter.build({ ROOT_DIR: "/app" }), { ROOT_DIR: "/app" });
  });

  it("değerler olduğu gibi taşınır, kaynak nesne değiştirilmez", () => {
    const filter = new SpawnEnvFilter();
    const source = { PATH: "/usr/bin", TOTP_SECRET: "s" };
    const env = filter.build(source);
    env.PATH = "/bozuk";
    assert.equal(source.PATH, "/usr/bin");
    assert.deepEqual(Object.keys(source).sort(), ["PATH", "TOTP_SECRET"]);
  });
});

describe("SpawnEnvFilter — BRIDGE_ENV_PASSTHROUGH kaçış kapısı", () => {
  it("listelenen adı geri açar", () => {
    const filter = new SpawnEnvFilter({ passthrough: "MY_TOOL_HOME, OTHER_VAR" });
    assert.deepEqual(filter.passthrough, ["MY_TOOL_HOME", "OTHER_VAR"]);
    assert.deepEqual(filter.build({ MY_TOOL_HOME: "/opt", OTHER_VAR: "1", TOTP_SECRET: "s" }), {
      MY_TOOL_HOME: "/opt",
      OTHER_VAR: "1",
    });
  });

  it("boş/geçersiz adları yok sayar", () => {
    const filter = new SpawnEnvFilter({ passthrough: " , 9INVALID, A-B, =X, OK_1 " });
    assert.deepEqual(filter.passthrough, ["OK_1"]);
  });

  it("tanımsız değerde tüm beyaz liste bozulmadan kalır", () => {
    const filter = new SpawnEnvFilter({ passthrough: undefined });
    assert.deepEqual(filter.passthrough, []);
    assert.equal(filter.allows("PATH"), true);
  });
});

describe("SpawnEnvFilter — teşhis ve enjeksiyon", () => {
  it("dropped() yalnızca elenen adları döndürür", () => {
    const filter = new SpawnEnvFilter();
    assert.deepEqual(filter.dropped({ PATH: "/usr/bin", TOTP_SECRET: "s", API_KEY: "k" }).sort(), ["API_KEY", "TOTP_SECRET"]);
  });

  it("listeler enjekte edilebilir (varsayılanlar donmuş kalır)", () => {
    const filter = new SpawnEnvFilter({ keys: ["ONLY_THIS"], prefixes: [] });
    assert.deepEqual(filter.build({ ONLY_THIS: "1", PATH: "/usr/bin" }), { ONLY_THIS: "1" });
    assert.equal(SPAWN_ENV_DEFAULTS.keys.includes("PATH"), true);
    assert.throws(() => SPAWN_ENV_DEFAULTS.keys.push("X"), TypeError);
  });
});
