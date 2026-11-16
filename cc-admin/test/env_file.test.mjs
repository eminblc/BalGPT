/**
 * `/etc/cc-admin.env` — dosya biçimi ve `bin/cc-admin-env.sh` testleri.
 *
 * ══════════════════════════════════════════════════════════════════════
 * BU TESTLERİN VAR OLMA SEBEBİ (kurulumda yaşanan gerçek arıza)
 * ══════════════════════════════════════════════════════════════════════
 * `deploy/cc-admin.env.example` içinde TIRNAKSIZ yer tutucular vardı:
 *
 *     CC_ADMIN_CF_AUD=<cc-admin Application AUD tag>
 *
 * `set -a; . /etc/cc-admin.env` çalıştırıldığında kabuk `<` karakterini
 * GİRDİ YÖNLENDİRMESİ sanıyor, bir sonraki satırda "syntax error near
 * unexpected token newline" verip source'u O SATIRDA durduruyordu. Altındaki
 * Telegram değişkenleri hiç okunmadığı için token boş gidiyor ve Telegram
 * 404 dönüyordu — yani BELİRTİ SEBEBİ GİZLİYORDU: kullanıcı token'ı yanlış
 * girdiğini sanıp yanlış yerde arıyordu.
 *
 * Korunan iddia: **yarım doldurulmuş bir yapılandırma dosyası hiçbir aşamada
 * sessizce kırılmamalı** — ne `source`, ne systemd, ne de kurulum testi.
 */

import { describe, it, after } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const SCRIPT = join(ROOT, "bin", "cc-admin-env.sh");
// Mutlak yol: testin çalıştırdığı kabuk PATH sırasına bağlı kalmasın (Sonar S4036).
const BASH = "/bin/bash";
const EXAMPLE = join(ROOT, "deploy", "cc-admin.env.example");

const dirs = [];
after(() => { for (const d of dirs) rmSync(d, { recursive: true, force: true }); });

function envFile(content) {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-env-"));
  dirs.push(dir);
  const path = join(dir, "cc-admin.env");
  writeFileSync(path, content);
  return path;
}

/** `bash bin/cc-admin-env.sh …` → {code, out} (fırlatmaz). */
function run(...args) {
  try {
    const out = execFileSync(BASH, [SCRIPT, ...args], { encoding: "utf-8", stdio: ["ignore", "pipe", "pipe"] });
    return { code: 0, out };
  } catch (err) {
    return { code: err.status ?? 1, out: `${err.stdout ?? ""}${err.stderr ?? ""}` };
  }
}

/** `bash -n <dosya>` — dosya kabukta `source` edilebilir mi? */
function shellParses(path) {
  try {
    execFileSync(BASH, ["-n", path], { stdio: "ignore" });
    return true;
  } catch {
    return false;
  }
}

const FULL_VALID = [
  "CC_ADMIN_CF_TEAM_DOMAIN=takim.cloudflareaccess.com",
  "CC_ADMIN_CF_AUD=8fddb4f0c0ffee",
  "CC_ADMIN_CLIENT_ID=rcc-macbook",
  `CC_ADMIN_CLIENT_SECRET=${"a".repeat(64)}`,
  `CC_ADMIN_JWT_SECRET=${"b".repeat(64)}`,
  `CC_ADMIN_CONFIRM_SECRET=${"c".repeat(64)}`,
  "CC_ADMIN_TELEGRAM_BOT_TOKEN=123456:AAbbCC",
  "CC_ADMIN_TELEGRAM_CHAT_ID=4000000004",
  "",
].join("\n");

// ══════════════════════════════════════════════════════════════════════
describe("deploy/cc-admin.env.example — sevk edilen dosya", () => {
  it("KABUKTA source edilebilir (yaşanan arızanın regresyon testi)", () => {
    assert.ok(shellParses(EXAMPLE), "örnek dosya `bash -n`den geçmeli");
  });

  it("YORUMSUZ hiçbir satırda tırnaksız yer tutucu yok", () => {
    const offenders = readFileSync(EXAMPLE, "utf-8")
      .split("\n")
      .map((line, i) => [i + 1, line.trim()])
      .filter(([, line]) => line && !line.startsWith("#"))
      .filter(([, line]) => /[<>$;`]/.test(line));
    assert.deepEqual(offenders, [], "yer tutucu içeren satırlar YORUMLU gelmeli");
  });

  it("yorumsuz her satır KEY=VALUE biçiminde (systemd sessizce atmasın)", () => {
    const offenders = readFileSync(EXAMPLE, "utf-8")
      .split("\n")
      .map((line, i) => [i + 1, line.trim()])
      .filter(([, line]) => line && !line.startsWith("#"))
      .filter(([, line]) => !/^[A-Za-z_][A-Za-z0-9_]*=/.test(line));
    assert.deepEqual(offenders, []);
  });

  it("zorunlu sır alanları doldurulmamış hâlde YORUMLU gelir", () => {
    const text = readFileSync(EXAMPLE, "utf-8");
    for (const key of ["CC_ADMIN_CF_AUD", "CC_ADMIN_JWT_SECRET", "CC_ADMIN_CONFIRM_SECRET",
      "CC_ADMIN_CLIENT_SECRET", "CC_ADMIN_TELEGRAM_BOT_TOKEN", "CC_ADMIN_TELEGRAM_CHAT_ID"]) {
      const uncommented = new RegExp(`^${key}=.+$`, "m");
      assert.equal(uncommented.test(text), false, `${key} doldurulmuş/yorumsuz gelmemeli`);
    }
  });
});

// ══════════════════════════════════════════════════════════════════════
describe("cc-admin-env.sh check — arızayı yakalar", () => {
  it("ESKİ biçimdeki tırnaksız yer tutucu raporlanır", () => {
    const path = envFile("CC_ADMIN_CF_AUD=<cc-admin Application AUD tag>\nCC_ADMIN_TELEGRAM_CHAT_ID=4000000004\n");
    const { code, out } = run("check", "--phase0", path);
    assert.equal(code, 1);
    assert.match(out, /source edilemez/);
  });

  it("doldurulmuş yer tutucu (< >) eksik sayılır", () => {
    const path = envFile('CC_ADMIN_TELEGRAM_BOT_TOKEN="<yeni botun tokeni>"\nCC_ADMIN_TELEGRAM_CHAT_ID=4000000004\n');
    const { code, out } = run("check", "--phase0", path);
    assert.equal(code, 1);
    assert.match(out, /doldurulmamış yer tutucu: CC_ADMIN_TELEGRAM_BOT_TOKEN/);
  });

  it("KEY=VALUE olmayan satır raporlanır (systemd onu SESSİZCE atardı)", () => {
    const path = envFile("export CC_ADMIN_TELEGRAM_BOT_TOKEN=123:abc\nCC_ADMIN_TELEGRAM_CHAT_ID=4000000004\n");
    const { code, out } = run("check", "--phase0", path);
    assert.equal(code, 1);
    assert.match(out, /KEY=VALUE olmayan satır/);
    assert.match(out, /satır 1/);
  });

  it("eksik zorunlu alan raporlanır", () => {
    const path = envFile("CC_ADMIN_TELEGRAM_CHAT_ID=4000000004\n");
    const { code, out } = run("check", "--phase0", path);
    assert.equal(code, 1);
    assert.match(out, /eksik\/boş: CC_ADMIN_TELEGRAM_BOT_TOKEN/);
  });

  it("okunamayan dosya net söylenir", () => {
    const { code, out } = run("check", "/yok/olan/dosya.env");
    assert.equal(code, 1);
    assert.match(out, /okunamıyor/);
  });
});

describe("cc-admin-env.sh check — servisin fail-fast eşikleriyle AYNI", () => {
  it("tam ve geçerli dosya temiz geçer", () => {
    const { code, out } = run("check", envFile(FULL_VALID));
    assert.equal(code, 0);
    assert.match(out, /temiz/);
  });

  it("kısa sır yakalanır (servis de reddederdi — ama o hiç başlamazdı)", () => {
    const path = envFile(FULL_VALID.replace(`CC_ADMIN_JWT_SECRET=${"b".repeat(64)}`, "CC_ADMIN_JWT_SECRET=kisa"));
    const { code, out } = run("check", path);
    assert.equal(code, 1);
    assert.match(out, /CC_ADMIN_JWT_SECRET çok kısa/);
  });

  it("JWT ve CONFIRM sırrı aynıysa reddedilir", () => {
    const path = envFile(FULL_VALID.replace(`CC_ADMIN_CONFIRM_SECRET=${"c".repeat(64)}`, `CC_ADMIN_CONFIRM_SECRET=${"b".repeat(64)}`));
    const { code, out } = run("check", path);
    assert.equal(code, 1);
    assert.match(out, /AYNI/);
  });

  it("CF alanları zorunludur", () => {
    const path = envFile(FULL_VALID.replace("CC_ADMIN_CF_AUD=8fddb4f0c0ffee", ""));
    const { code, out } = run("check", path);
    assert.equal(code, 1);
    assert.match(out, /CC_ADMIN_CF_AUD/);
  });

  it("BYPASS_CF açıkken CF alanları aranmaz ama UYARILIR", () => {
    const path = envFile(`${FULL_VALID.replace("CC_ADMIN_CF_AUD=8fddb4f0c0ffee", "").replace("CC_ADMIN_CF_TEAM_DOMAIN=takim.cloudflareaccess.com", "")}CC_ADMIN_BYPASS_CF=true\n`);
    const { code, out } = run("check", path);
    assert.equal(code, 0);
    assert.match(out, /BYPASS_CF açık/);
  });

  it("--phase0 yalnızca watchdog'un alanlarını arar", () => {
    const path = envFile("CC_ADMIN_TELEGRAM_BOT_TOKEN=123:abc\nCC_ADMIN_TELEGRAM_CHAT_ID=4000000004\n");
    assert.equal(run("check", "--phase0", path).code, 0);
    assert.equal(run("check", path).code, 1, "tam denetim aynı dosyada eksik bulmalı");
  });
});

// ══════════════════════════════════════════════════════════════════════
describe("cc-admin-env.sh get — kabuk yorumlaması YOK", () => {
  it("değeri aynen döndürür", () => {
    const path = envFile("CC_ADMIN_TELEGRAM_BOT_TOKEN=123456:AAbbCC\n");
    assert.equal(run("get", "CC_ADMIN_TELEGRAM_BOT_TOKEN", path).out.trim(), "123456:AAbbCC");
  });

  it("saran tırnakları soyar (systemd de soyar)", () => {
    const path = envFile('CC_ADMIN_CF_AUD="8fddb4f"\nCC_ADMIN_CLIENT_ID=\'rcc\'\n');
    assert.equal(run("get", "CC_ADMIN_CF_AUD", path).out.trim(), "8fddb4f");
    assert.equal(run("get", "CC_ADMIN_CLIENT_ID", path).out.trim(), "rcc");
  });

  it("içinde `=` olan değer bozulmaz", () => {
    const path = envFile("CC_ADMIN_JWT_SECRET=a=b=c\n");
    assert.equal(run("get", "CC_ADMIN_JWT_SECRET", path).out.trim(), "a=b=c");
  });

  it("komut ikamesi ÇALIŞTIRILMAZ, düz metin olarak döner", () => {
    // `source` etseydi burada `id` komutu çalışırdı. Dosyayı root yazar ama
    // ajanın root olabildiği bir makinede bu ucuz bir güvence.
    const path = envFile("CC_ADMIN_CLIENT_ID=$(id -u)\n");
    assert.equal(run("get", "CC_ADMIN_CLIENT_ID", path).out.trim(), "$(id -u)");
  });

  it("yorum satırındaki anahtar okunmaz", () => {
    const path = envFile("# CC_ADMIN_CLIENT_ID=yorumdaki\nCC_ADMIN_CLIENT_ID=gercek\n");
    assert.equal(run("get", "CC_ADMIN_CLIENT_ID", path).out.trim(), "gercek");
  });

  it("son tanım kazanır (systemd davranışı)", () => {
    const path = envFile("CC_ADMIN_CLIENT_ID=ilk\nCC_ADMIN_CLIENT_ID=son\n");
    assert.equal(run("get", "CC_ADMIN_CLIENT_ID", path).out.trim(), "son");
  });

  it("olmayan anahtar boş döner", () => {
    assert.equal(run("get", "CC_ADMIN_YOK", envFile("CC_ADMIN_CLIENT_ID=x\n")).out.trim(), "");
  });

  it("önek çakışması yaşanmaz (CC_ADMIN_CF_AUD ≠ CC_ADMIN_CF_AUDIENCE)", () => {
    const path = envFile("CC_ADMIN_CF_AUDIENCE=uzun\nCC_ADMIN_CF_AUD=kisa\n");
    assert.equal(run("get", "CC_ADMIN_CF_AUD", path).out.trim(), "kisa");
  });
});
