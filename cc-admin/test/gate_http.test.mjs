/**
 * Kapı uçlarının TEL KABLOSU sözleşmesi — `rcc --admin gate` istemcisi bu
 * şekle göre yazıldı; buradaki alan adları sapamaz.
 *
 * Ayrıca iki güvenlik iddiasını kanıtlar:
 *   1. Kapı kapalıyken `/gate/*` ve `/auth/token` ERİŞİLEBİLİR kalır
 *      (kendi kendini kilitleme yok), geri kalan her şey 503.
 *   2. hard (panik) kilidi API ile AÇILAMAZ — 409 `hard_locked` — ve
 *      tekrarlanan denemeler IP kilidine + bildirime yol açar.
 *
 * Üçüncü test kümesi KARAR 1'in dayandığı varsayımı doğrular: CONFIRM jetonu
 * artık ajana da veriliyor, ama `/confirm/{token}` Cloudflare Access'in
 * arkasında olduğu için makinenin içinden kullanılamaz.
 */

import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { loadConfig } from "../src/config.mjs";
import { buildServer } from "../src/server.mjs";

const CLIENT_ID = "rcc-macbook";
const CLIENT_SECRET = "test-client-secret-en-az-24-karakter";

let dir;
let config;
let server;
let deps;
let baseUrl;

class FakeRunner {
  constructor() { this.activeCount = 0; this.cancelledAll = 0; }
  async run() { return { answer: "ok", cliSessionId: null, usage: null, modelId: "m", toolCalls: 0 }; }
  cancel() { return false; }
  cancelAll() { this.cancelledAll++; return 3; }
}

class RecordingNotifier {
  constructor() { this.messages = []; }
  async send(text) { this.messages.push(text); return true; }
  queueLength() { return 7; }          // /gate yanıtındaki alanı doğrulamak için
  get queuePath() { return join(tmpdir(), "q.jsonl"); }   // yalnız raporlanır, yazılmaz
}

before(async () => {
  dir = mkdtempSync(join(tmpdir(), "cc-admin-gatehttp-"));
  config = loadConfig({
    // Ayna KAPALI: test koşusu sistemin systemd journal'ına gerçek satır
    // yazmamalı (bkz. audit/journal.mjs). Aynanın kendisi
    // `audit_journal.test.mjs`te sahte spawn cephesiyle test edilir.
    CC_ADMIN_AUDIT_JOURNAL: "false",
    CC_ADMIN_PORT: "0",
    CC_ADMIN_BYPASS_CF: "true",
    CC_ADMIN_CLIENT_ID: CLIENT_ID,
    CC_ADMIN_CLIENT_SECRET: CLIENT_SECRET,
    CC_ADMIN_JWT_SECRET: "jwt-secret-test-en-az-32-karakter-olmali!!",
    CC_ADMIN_CONFIRM_SECRET: "confirm-secret-test-en-az-32-karakter!!",
    CC_ADMIN_TELEGRAM_BOT_TOKEN: "",
    CC_ADMIN_TELEGRAM_CHAT_ID: "",
    CC_ADMIN_STATE_DIR: join(dir, "state"),
    CC_ADMIN_LOG_DIR: join(dir, "log"),
    CC_ADMIN_AUTH_FAIL_THRESHOLD: "3",
    CC_ADMIN_TOKEN_RATE_LIMIT_PER_MIN: "500",
    CC_ADMIN_RATE_LIMIT_PER_MIN: "2000",
  });

  const built = buildServer(config, { runner: new FakeRunner(), notifier: new RecordingNotifier() });
  server = built.server;
  deps = built.deps;

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  baseUrl = `http://127.0.0.1:${server.address().port}`;
});

after(() => {
  server?.close();
  rmSync(dir, { recursive: true, force: true });
});

const call = (path, options = {}) => fetch(`${baseUrl}${path}`, options);
const post = (path, body, headers = {}) =>
  call(path, { method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(body ?? {}) });

async function token(scope = ["chat", "jobs:read"]) {
  const resp = await post("/auth/token", { client_id: CLIENT_ID, client_secret: CLIENT_SECRET, scope });
  return (await resp.json()).access_token;
}

const auth = (jwt) => ({ Authorization: `Bearer ${jwt}` });

/** Her testten önce kapıyı bilinen bir duruma getir (dosyayı doğrudan sil). */
beforeEach(() => {
  rmSync(config.disabledFlag, { force: true });
  deps.gateLockout.reset("127.0.0.1");
});

describe("GET /gate", () => {
  it("şema: open · hard · since · reason (+ notify_queue, storage, onay alanları)", async () => {
    const jwt = await token();
    const resp = await call("/gate", { headers: auth(jwt) });
    assert.equal(resp.status, 200);

    const body = await resp.json();
    assert.deepEqual(Object.keys(body).sort((a, b) => a.localeCompare(b)), [
      "approval_pending", "hard", "idle_close_seconds",
      "notify_last_error", "notify_last_error_at", "notify_last_success_at",
      "notify_queue", "open", "reason", "since", "storage",
    ]);
    assert.equal(body.open, true);
    assert.equal(body.hard, false);
    assert.equal(typeof body.since, "number");
    assert.equal(body.notify_queue, 7, "bildirim kuyruğu derinliği uzaktan görülebilmeli (KARAR 3)");
    // Sessiz bozulma sinyali: derinlik 0 olsa da kanalın ne zamandır ölü
    // olduğu görülebilmeli (2026-08-16 IPv6 arızasında eksik olan alan).
    assert.ok("notify_last_success_at" in body, "son başarılı bildirim zamanı yayınlanmalı");
    // Onay akışı bu sunucuda KAPALI (varsayılan): bekleyen onay yok ve
    // boştalık kapanışı kurulu değil.
    assert.equal(body.approval_pending, false);
    assert.equal(body.idle_close_seconds, null, "akış kapalıyken otomatik kapanma olmamalı");
  });

  it("storage: audit boyutu ve disk boş alanı uzaktan görülebilir", async () => {
    const jwt = await token();
    const body = await (await call("/gate", { headers: auth(jwt) })).json();

    // audit.jsonl bu noktada zaten yazılmış olmalı (jeton verilişi kaydedilir).
    assert.ok(body.storage.audit_bytes > 0, "denetim kaydı boyutu raporlanmalı");
    assert.equal(body.storage.audit_max_bytes, config.auditMaxBytes);
    assert.equal(body.storage.audit_keep, config.auditKeep);
    assert.equal(body.storage.audit_rotation_error, null, "sağlıklı durumda hata olmamalı");
    assert.ok(body.storage.disk_free_mb > 0, "disk boş alanı ölçülebilmeli");
  });

  it("Bearer olmadan 401", async () => {
    assert.equal((await call("/gate")).status, 401);
  });

  it("scope İSTEMEZ — jobs:read jetonu da okuyabilir", async () => {
    const jwt = await token(["jobs:read"]);
    assert.equal((await call("/gate", { headers: auth(jwt) })).status, 200);
  });
});

describe("POST /gate/close — soft", () => {
  it("şema: {ok:true, open:false, hard:false}", async () => {
    const jwt = await token();
    const resp = await post("/gate/close", { hard: false, reason: "bakım" }, auth(jwt));
    assert.equal(resp.status, 200);
    assert.deepEqual(await resp.json(), { ok: true, open: false, hard: false });
  });

  it("kapalıyken /chat 503, /gate ve /auth/token ERİŞİLEBİLİR (muafiyet kanıtı)", async () => {
    const jwt = await token();
    await post("/gate/close", { hard: false }, auth(jwt));

    assert.equal((await post("/chat", { message: "x" }, auth(jwt))).status, 503, "korunan uçlar kapanmalı");
    assert.equal((await call("/health")).status, 503, "/health de kapsam içinde");

    const gateResp = await call("/gate", { headers: auth(jwt) });
    assert.equal(gateResp.status, 200, "kapı ucu kapı kontrolünün DIŞINDA olmalı");
    assert.equal((await gateResp.json()).open, false);

    const tokenResp = await post("/auth/token", { client_id: CLIENT_ID, client_secret: CLIENT_SECRET, scope: ["chat"] });
    assert.equal(tokenResp.status, 200, "jeton alınamazsa kapı uçlarına da erişilemez");

    const reopened = await post("/gate/open", {}, auth((await tokenResp.json()).access_token));
    assert.equal(reopened.status, 200, "kapalı kapı API ile geri açılabilmeli");
    assert.deepEqual(await reopened.json(), { ok: true, open: true, hard: false });
  });

  it("soft close çalışan job'ı KESMEZ", async () => {
    const jwt = await token();
    const before = deps.runner.cancelledAll;
    await post("/gate/close", { hard: false }, auth(jwt));
    assert.equal(deps.runner.cancelledAll, before, "cancelAll çağrılmamalı");
  });
});

describe("POST /gate/close — hard (panik)", () => {
  it("çalışan job'ları iptal eder", async () => {
    const jwt = await token();
    const before = deps.runner.cancelledAll;
    const resp = await post("/gate/close", { hard: true, reason: "credential sızdı" }, auth(jwt));
    assert.deepEqual(await resp.json(), { ok: true, open: false, hard: true });
    assert.equal(deps.runner.cancelledAll, before + 1, "hard close uçuştaki işi kesmeli");
  });

  it("API ile AÇILAMAZ → 409 hard_locked + kurtarma yolu", async () => {
    const jwt = await token();
    await post("/gate/close", { hard: true }, auth(jwt));

    const resp = await post("/gate/open", {}, auth(jwt));
    assert.equal(resp.status, 409);
    const body = await resp.json();
    assert.equal(body.ok, false);
    assert.equal(body.error, "hard_locked");
    assert.match(body.detail, /Telegram/);
    assert.ok(body.detail.includes(config.disabledFlag), "kurtarma için dosya yolu verilmeli");

    const state = await (await call("/gate", { headers: auth(jwt) })).json();
    assert.equal(state.open, false, "başarısız açma denemesi kapıyı açmamalı");
    assert.equal(state.hard, true);
  });

  it("API kilidi İNDİREMEZ: {hard:false} kapatması hard'ı korur", async () => {
    const jwt = await token();
    await post("/gate/close", { hard: true }, auth(jwt));

    const resp = await post("/gate/close", { hard: false }, auth(jwt));
    assert.deepEqual(await resp.json(), { ok: true, open: false, hard: true },
      "yanıt, İSTENEN değil GEÇERLİ olan kademeyi bildirmeli");
    assert.equal((await post("/gate/open", {}, auth(jwt))).status, 409, "indirme denemesi kilidi açmamalı");
  });

  it("hard kilit servis yeniden başlatmasından sağ çıkar", async () => {
    const jwt = await token();
    await post("/gate/close", { hard: true }, auth(jwt));

    // "Restart" = aynı state dizinini okuyan yeni bir sunucu örneği.
    const reborn = buildServer(config);
    assert.equal(reborn.deps.gate.state().open, false);
    assert.equal(reborn.deps.gate.state().hard, true);
  });
});

describe("POST /gate/open — brute force koruması", () => {
  it("tekrarlanan hard_locked denemesi IP'yi kilitler ve bildirim gönderir", async () => {
    const jwt = await token();
    await post("/gate/close", { hard: true }, auth(jwt));
    deps.notifier.messages.length = 0;

    for (let i = 0; i < 3; i++) {
      assert.equal((await post("/gate/open", {}, auth(jwt))).status, 409);
    }
    const locked = await post("/gate/open", {}, auth(jwt));
    assert.equal(locked.status, 429);
    assert.deepEqual(await locked.json(), { error: "too_many_failed_attempts" });

    assert.ok(
      deps.notifier.messages.some((m) => m.includes("panik kilidini API ile açma denemesi")),
      "kilitlenme sessiz kalmamalı",
    );
  });

  it("geçersiz Bearer denemeleri de sayılır", async () => {
    for (let i = 0; i < 3; i++) {
      assert.equal((await post("/gate/open", {}, { Authorization: "Bearer sahte.jeton.x" })).status, 401);
    }
    assert.equal((await post("/gate/open", {}, { Authorization: "Bearer sahte.jeton.x" })).status, 429);
  });

  it("IP kilidi yalnızca kapı MUTASYON uçlarını etkiler — GET /gate okunabilir kalır", async () => {
    const jwt = await token();
    for (let i = 0; i < 4; i++) await post("/gate/open", {}, { Authorization: "Bearer sahte.jeton.x" });
    assert.equal((await call("/gate", { headers: auth(jwt) })).status, 200);
  });
});

// ══════════════════════════════════════════════════════════════════════
// KARAR 1'in güvenlik dayanağı: CONFIRM jetonu ajana verilebilir, ÇÜNKÜ
// /confirm Cloudflare Access'in arkasındadır.
// ══════════════════════════════════════════════════════════════════════

describe("/confirm — Cloudflare Access kapısı", () => {
  it("CF başlığı olmadan 403: ajan kendi jetonunu localhost'tan kullanamaz", async () => {
    const strictDir = mkdtempSync(join(tmpdir(), "cc-admin-strict-"));
    const strictConfig = loadConfig({
    // Ayna KAPALI: test koşusu sistemin systemd journal'ına gerçek satır
    // yazmamalı (bkz. audit/journal.mjs). Aynanın kendisi
    // `audit_journal.test.mjs`te sahte spawn cephesiyle test edilir.
    CC_ADMIN_AUDIT_JOURNAL: "false",
      CC_ADMIN_PORT: "0",
      CC_ADMIN_BYPASS_CF: "false",              // ← üretim davranışı
      CC_ADMIN_CF_TEAM_DOMAIN: "takim.cloudflareaccess.com",
      CC_ADMIN_CF_AUD: "aud-degeri",
      CC_ADMIN_CLIENT_ID: CLIENT_ID,
      CC_ADMIN_CLIENT_SECRET: CLIENT_SECRET,
      CC_ADMIN_JWT_SECRET: "jwt-secret-test-en-az-32-karakter-olmali!!",
      CC_ADMIN_CONFIRM_SECRET: "confirm-secret-test-en-az-32-karakter!!",
      CC_ADMIN_STATE_DIR: join(strictDir, "state"),
      CC_ADMIN_LOG_DIR: join(strictDir, "log"),
    });
    const strict = buildServer(strictConfig);
    await new Promise((resolve) => strict.server.listen(0, "127.0.0.1", resolve));
    const strictUrl = `http://127.0.0.1:${strict.server.address().port}`;

    try {
      const fingerprint = "c".repeat(64);
      const ticket = strict.deps.tickets.mint({ fingerprint, sessionId: "admin_x", tier: "CONFIRM", index: 0 });
      strict.deps.approvals.createPending({
        fingerprint, sessionId: "admin_x", tier: "CONFIRM", required: 1,
        nonces: [ticket.nonce], toolName: "Bash", commandPreview: "systemctl restart cloudflared",
        callerToken: ticket.token,
      });

      const resp = await fetch(`${strictUrl}/confirm/${ticket.token}`, { method: "POST" });
      assert.equal(resp.status, 403, "geçerli jeton bile CF Access olmadan kullanılamamalı");
      assert.equal(strict.deps.approvals.consume(fingerprint, "admin_x"), null, "onay tamamlanmamış olmalı");

      // /health hâlâ loopback'ten okunabilir (watchdog).
      assert.equal((await fetch(`${strictUrl}/health`)).status, 200);
    } finally {
      strict.server.close();
      rmSync(strictDir, { recursive: true, force: true });
    }
  });
});
