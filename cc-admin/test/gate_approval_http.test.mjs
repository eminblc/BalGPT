/**
 * Kapı onay akışının TEL KABLOSU sözleşmesi.
 *
 * İstemci (`rcc --admin`) bu alan adlarına göre yazıldı; buradaki şekiller
 * sapamaz. Ayrıca dört güvenlik iddiasını kanıtlar:
 *
 *   1. VARSAYILAN KAPALI — akış açılmadıkça kapı bugünkü gibi çalışır.
 *   2. Onay olmadan `/gate/open` 403 `approval_required`.
 *   3. HARD kilit her şeyden önce gelir: break-glass onu AÇMAZ.
 *   4. `/gate/request` kimlik ister ve dar hız sınırına tabidir — owner'in
 *      telefonu kimliksiz olarak çaldırılamaz.
 */

import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { loadConfig } from "../src/config.mjs";
import { buildServer } from "../src/server.mjs";
import { generateBreakGlass } from "../src/gate/break_glass.mjs";

const CLIENT_ID = "rcc-macbook";
const CLIENT_SECRET = "test-client-secret-en-az-24-karakter";
const BREAK_GLASS = generateBreakGlass();

class FakeRunner {
  constructor() { this.activeCount = 0; }
  async run() { return { answer: "ok", cliSessionId: null, usage: null, modelId: "m", toolCalls: 0 }; }
  cancel() { return false; }
  cancelAll() { return 0; }
}

class RecordingNotifier {
  constructor() { this.messages = []; this.keyboards = []; }
  async send(text) { this.messages.push(text); return true; }
  async sendKeyboard(text, keyboard) { this.keyboards.push({ text, keyboard }); return true; }
  async answerCallback() { return true; }
  queueLength() { return 0; }
  get queuePath() { return join(tmpdir(), "q.jsonl"); }   // yalnız raporlanır, yazılmaz
  reset() { this.messages.length = 0; this.keyboards.length = 0; }
}

/** Onay akışı AÇIK bir sunucu ayağa kaldırır. */
async function boot(extraEnv = {}) {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-approval-"));
  const config = loadConfig({
    CC_ADMIN_AUDIT_JOURNAL: "false",
    CC_ADMIN_PORT: "0",
    CC_ADMIN_BYPASS_CF: "true",
    CC_ADMIN_CLIENT_ID: CLIENT_ID,
    CC_ADMIN_CLIENT_SECRET: CLIENT_SECRET,
    CC_ADMIN_JWT_SECRET: "jwt-secret-test-en-az-32-karakter-olmali!!",
    CC_ADMIN_CONFIRM_SECRET: "confirm-secret-test-en-az-32-karakter!!",
    CC_ADMIN_STATE_DIR: join(dir, "state"),
    CC_ADMIN_LOG_DIR: join(dir, "log"),
    CC_ADMIN_TOKEN_RATE_LIMIT_PER_MIN: "500",
    CC_ADMIN_RATE_LIMIT_PER_MIN: "2000",
    CC_ADMIN_GATE_APPROVAL_REQUIRED: "true",
    CC_ADMIN_GATE_REQUEST_RATE_PER_MIN: "3",
    CC_ADMIN_BREAK_GLASS_HASH: BREAK_GLASS.hash,
    ...extraEnv,
  });

  const notifier = new RecordingNotifier();
  const { server, deps } = buildServer(config, { runner: new FakeRunner(), notifier });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return { dir, config, server, deps, notifier, baseUrl: `http://127.0.0.1:${server.address().port}` };
}

let env;

before(async () => { env = await boot(); });
after(() => { env.server.close(); rmSync(env.dir, { recursive: true, force: true }); });

const call = (path, options = {}) => fetch(`${env.baseUrl}${path}`, options);
const post = (path, body, headers = {}) =>
  call(path, { method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(body ?? {}) });

async function token() {
  const resp = await post("/auth/token", { client_id: CLIENT_ID, client_secret: CLIENT_SECRET, scope: ["chat", "jobs:read"] });
  return (await resp.json()).access_token;
}
const auth = (jwt) => ({ Authorization: `Bearer ${jwt}` });

beforeEach(() => {
  rmSync(env.config.disabledFlag, { force: true });
  env.deps.gateLockout.reset("127.0.0.1");
  env.deps.gateApproval.clear();
  env.deps.gateRequestLimiter._hits.clear();
  env.deps.breakGlassLimiter._hits.clear();
  env.notifier.reset();
});

/** Kapıyı, onay akışının devrede olduğu "kapalı" duruma getirir. */
async function closeGate(jwt) {
  await post("/gate/close", { hard: false, reason: "test" }, auth(jwt));
}

// ══════════════════════════════════════════════════════════════════════
// POST /gate/request
// ══════════════════════════════════════════════════════════════════════

describe("POST /gate/request", () => {
  it("kapı açıkken {ok:true, already_open:true}", async () => {
    const jwt = await token();
    const resp = await post("/gate/request", { reason: "bir şey" }, auth(jwt));
    assert.equal(resp.status, 200);
    assert.deepEqual(await resp.json(), { ok: true, already_open: true });
  });

  it("kapı kapalıyken {ok:true, requested:true, expires_in:N} + owner'e butonlu soru", async () => {
    const jwt = await token();
    await closeGate(jwt);
    env.notifier.reset();

    const resp = await post("/gate/request", { reason: "cloudflared düştü, onarmam lazım" }, auth(jwt));
    assert.equal(resp.status, 200);

    const body = await resp.json();
    assert.deepEqual(Object.keys(body).sort((a, b) => a.localeCompare(b)), ["expires_in", "ok", "requested"]);
    assert.equal(body.ok, true);
    assert.equal(body.requested, true);
    assert.equal(body.expires_in, 120);

    assert.equal(env.notifier.keyboards.length, 1, "soru butonlu gitmeli");
    const { text, keyboard } = env.notifier.keyboards[0];
    assert.match(text, new RegExp(CLIENT_ID), "KİM");
    assert.match(text, /127\.0\.0\.1/, "NEREDEN");
    assert.match(text, /cloudflared düştü/, "NE");
    assert.equal(keyboard[0].length, 2, "[Evet]/[Hayır]");
  });

  it("KİMLİKSİZ çağrı owner'in telefonunu ÇALDIRAMAZ → 401", async () => {
    const jwt = await token();
    await closeGate(jwt);
    env.notifier.reset();

    assert.equal((await post("/gate/request", { reason: "spam" })).status, 401);
    assert.equal((await post("/gate/request", { reason: "spam" }, { Authorization: "Bearer sahte.jeton.x" })).status, 401);
    assert.equal(env.notifier.keyboards.length, 0, "kimliksiz istek bildirim üretmemeli");
  });

  it("dar hız sınırı: eşik aşılınca 429 {ok:false, error:'rate_limited'}", async () => {
    const jwt = await token();
    await closeGate(jwt);

    for (let i = 0; i < 3; i++) {
      assert.equal((await post("/gate/request", { reason: `r${i}` }, auth(jwt))).status, 200);
    }
    const limited = await post("/gate/request", { reason: "dördüncü" }, auth(jwt));
    assert.equal(limited.status, 429);
    assert.deepEqual(await limited.json(), { ok: false, error: "rate_limited" });
    assert.ok(limited.headers.get("retry-after"), "Retry-After verilmeli");
  });

  it("HARD kilitliyken cevabı işe yaramayacak soru sorulmaz → 409", async () => {
    const jwt = await token();
    await post("/gate/close", { hard: true }, auth(jwt));
    env.notifier.reset();

    const resp = await post("/gate/request", { reason: "x" }, auth(jwt));
    assert.equal(resp.status, 409);
    assert.equal((await resp.json()).error, "hard_locked");
    assert.equal(env.notifier.keyboards.length, 0, "owner boşuna uyandırılmamalı");
  });
});

// ══════════════════════════════════════════════════════════════════════
// POST /gate/open — onay zorunluluğu
// ══════════════════════════════════════════════════════════════════════

describe("POST /gate/open — onay akışı AÇIK", () => {
  it("onay YOKKEN 403 {ok:false, error:'approval_required'}", async () => {
    const jwt = await token();
    await closeGate(jwt);

    const resp = await post("/gate/open", {}, auth(jwt));
    assert.equal(resp.status, 403);
    const body = await resp.json();
    assert.equal(body.ok, false);
    assert.equal(body.error, "approval_required");
    assert.match(body.detail, /gate\/request/, "istemciye ne yapacağı söylenmeli");

    assert.equal((await (await call("/gate", { headers: auth(jwt) })).json()).open, false);
  });

  it("istek yapıldı ama cevaplanmadı → hâlâ 403, approval_pending:true", async () => {
    const jwt = await token();
    await closeGate(jwt);
    await post("/gate/request", { reason: "x" }, auth(jwt));

    const resp = await post("/gate/open", {}, auth(jwt));
    assert.equal(resp.status, 403);
    assert.match((await resp.json()).detail, /cevaplanmadı/);

    const state = await (await call("/gate", { headers: auth(jwt) })).json();
    assert.equal(state.approval_pending, true, "istemci 'neden açılmadı' sorusunu tek çağrıyla cevaplayabilmeli");
  });

  it("owner ONAYLAYINCA açılır ve onay TÜKETİLİR", async () => {
    const jwt = await token();
    await closeGate(jwt);

    const requested = await (await post("/gate/request", { reason: "onarım" }, auth(jwt))).json();
    assert.equal(requested.requested, true);

    // owner telefonda [Evet]'e bastı.
    const id = env.deps.gateApproval.pendingId();
    assert.ok(id);
    assert.equal(env.deps.gateApproval.approve(id, "telegram_button").ok, true);

    const opened = await post("/gate/open", {}, auth(jwt));
    assert.equal(opened.status, 200);
    assert.deepEqual(await opened.json(), { ok: true, open: true, hard: false });

    // Tek kullanımlık: kapat, tekrar açmayı dene.
    await closeGate(jwt);
    assert.equal((await post("/gate/open", {}, auth(jwt))).status, 403,
      "bir onay yalnızca BİR açılış hakkı vermeli");
  });

  it("owner REDDEDİNCE açılmaz", async () => {
    const jwt = await token();
    await closeGate(jwt);
    await post("/gate/request", { reason: "şüpheli" }, auth(jwt));

    const id = env.deps.gateApproval.pendingId();
    env.deps.gateApproval.deny(id, "telegram_button");

    assert.equal((await post("/gate/open", {}, auth(jwt))).status, 403);
    assert.equal((await (await call("/gate", { headers: auth(jwt) })).json()).open, false);
  });

  it("kapı zaten AÇIKKEN onay aranmaz (açığı açmak değişiklik değildir)", async () => {
    const jwt = await token();
    const resp = await post("/gate/open", {}, auth(jwt));
    assert.equal(resp.status, 200);
  });
});

// ══════════════════════════════════════════════════════════════════════
// Break-glass
// ══════════════════════════════════════════════════════════════════════

describe("POST /gate/open — break-glass", () => {
  it("doğru kod onaysız açar ve YÜKSEK SESLE bildirir", async () => {
    const jwt = await token();
    await closeGate(jwt);
    env.notifier.reset();

    const resp = await post("/gate/open", { break_glass: BREAK_GLASS.code }, auth(jwt));
    assert.equal(resp.status, 200);
    assert.deepEqual(await resp.json(), { ok: true, open: true, hard: false });

    assert.ok(
      env.notifier.messages.some((m) => m.includes("BREAK-GLASS")),
      "break-glass kullanımı sessiz kalmamalı",
    );
  });

  it("yanlış kod açmaz, alarm üretir ve IP kilidini besler", async () => {
    const jwt = await token();
    await closeGate(jwt);
    env.notifier.reset();

    const resp = await post("/gate/open", { break_glass: "yanlis-kod-ama-yeterince-uzun-olsun-diye" }, auth(jwt));
    assert.equal(resp.status, 403);
    assert.equal((await resp.json()).error, "approval_required");
    assert.ok(env.notifier.messages.some((m) => m.includes("GEÇERSİZ break-glass")));
    assert.equal((await (await call("/gate", { headers: auth(jwt) })).json()).open, false);
  });

  it("break-glass HARD kilidi AÇMAZ → 409 (panik kilidi anlamını korur)", async () => {
    const jwt = await token();
    await post("/gate/close", { hard: true, reason: "credential sızdı" }, auth(jwt));

    const resp = await post("/gate/open", { break_glass: BREAK_GLASS.code }, auth(jwt));
    assert.equal(resp.status, 409, "break-glass kodu da bir credential'dır; panik kilidini aşmamalı");
    assert.equal((await resp.json()).error, "hard_locked");
    assert.equal((await (await call("/gate", { headers: auth(jwt) })).json()).open, false);
  });

  it("art arda yanlış kod IP KİLİDİNE düşer (kaba kuvvet kapanır)", async () => {
    const jwt = await token();
    await closeGate(jwt);

    for (let i = 0; i < 3; i++) {
      const resp = await post("/gate/open", { break_glass: `deneme-${i}-yeterince-uzun-olsun-diye-uzatiyoruz` }, auth(jwt));
      assert.equal(resp.status, 403, "her yanlış deneme reddedilmeli");
    }

    // Kapı ucunun IP kilidi (eşik 3) break-glass hız sınırından ÖNCE devreye
    // girer: yanlış kod denemeleri `gateLockout`u besler ve kilit `app.mjs`
    // zincirinin 3. adımında, handler'a hiç girilmeden uygulanır. İkisi de
    // 429'dur; kilit daha sıkı olandır (15 dk), bu yüzden baskın gelir.
    const locked = await post("/gate/open", { break_glass: "bir-deneme-daha-yeterince-uzun-olsun" }, auth(jwt));
    assert.equal(locked.status, 429);
    assert.deepEqual(await locked.json(), { error: "too_many_failed_attempts" });
    assert.equal((await (await call("/gate", { headers: auth(jwt) })).json()).open, false);
  });

  it("kendi dar hız sınırı da var (IP kilidi devre dışıyken görünür)", async () => {
    const jwt = await token();
    await closeGate(jwt);

    // IP kilidini her denemeden sonra sıfırlayarak yalnızca hız sınırını izole
    // et — iki frenin BAĞIMSIZ olduğunun kanıtı.
    for (let i = 0; i < 3; i++) {
      await post("/gate/open", { break_glass: `deneme-${i}-yeterince-uzun-olsun-diye-uzatiyoruz` }, auth(jwt));
      env.deps.gateLockout.reset("127.0.0.1");
    }

    const limited = await post("/gate/open", { break_glass: "bir-deneme-daha-yeterince-uzun-olsun" }, auth(jwt));
    assert.equal(limited.status, 429);
    assert.deepEqual(await limited.json(), { ok: false, error: "rate_limited" },
      "kilit sıfırlansa bile hız sınırı ayakta kalmalı");
  });
});

// ══════════════════════════════════════════════════════════════════════
// GET /gate — yeni alanlar
// ══════════════════════════════════════════════════════════════════════

describe("GET /gate — onay akışı alanları", () => {
  it("idle_close_seconds açıkken geri sayar, kapalıyken null", async () => {
    const jwt = await token();

    const open = await (await call("/gate", { headers: auth(jwt) })).json();
    assert.equal(open.open, true);
    assert.equal(typeof open.idle_close_seconds, "number");
    assert.ok(open.idle_close_seconds > 0 && open.idle_close_seconds <= 1800);

    await closeGate(jwt);
    const closed = await (await call("/gate", { headers: auth(jwt) })).json();
    assert.equal(closed.idle_close_seconds, null, "kapalı kapının kapanma sayacı olmaz");
  });

  it("/gate yoklaması boştalık sayacını BESLEMEZ", async () => {
    const jwt = await token();
    const before = env.deps.activity.lastActivityMs;

    await call("/gate", { headers: auth(jwt) });
    await call("/health");

    assert.equal(env.deps.activity.lastActivityMs, before,
      "izleme trafiği kapıyı sonsuza dek açık tutmamalı (bkz. gate/activity.mjs)");
  });

  it("gerçek iş (/jobs) boştalık sayacını besler", async () => {
    const jwt = await token();
    env.deps.activity._last = 0;

    await call("/jobs", { headers: auth(jwt) });
    assert.ok(env.deps.activity.lastActivityMs > 0, "gerçek kullanım sayaca yansımalı");
  });
});

// ══════════════════════════════════════════════════════════════════════
// VARSAYILAN yapılandırma — akış KAPALI
// ══════════════════════════════════════════════════════════════════════

describe("varsayılan yapılandırma (onay akışı KAPALI)", () => {
  it("kapı bugünkü gibi çalışır: request→open zinciri gerekmez, telefon çalmaz", async () => {
    const plain = await boot({ CC_ADMIN_GATE_APPROVAL_REQUIRED: "false", CC_ADMIN_BREAK_GLASS_HASH: "" });
    const callPlain = (p, o = {}) => fetch(`${plain.baseUrl}${p}`, o);
    const postPlain = (p, b, h = {}) =>
      callPlain(p, { method: "POST", headers: { "Content-Type": "application/json", ...h }, body: JSON.stringify(b ?? {}) });

    try {
      const jwt = (await (await postPlain("/auth/token", {
        client_id: CLIENT_ID, client_secret: CLIENT_SECRET, scope: ["chat"],
      })).json()).access_token;
      const a = { Authorization: `Bearer ${jwt}` };

      await postPlain("/gate/close", { hard: false }, a);
      plain.notifier.reset();

      // Onay istemeden doğrudan açılır — mevcut davranış.
      const opened = await postPlain("/gate/open", {}, a);
      assert.equal(opened.status, 200);
      assert.deepEqual(await opened.json(), { ok: true, open: true, hard: false });

      const state = await (await callPlain("/gate", { headers: a })).json();
      assert.equal(state.approval_pending, false);
      assert.equal(state.idle_close_seconds, null, "boştalık kapanışı da kapalı olmalı");

      assert.equal(plain.notifier.keyboards.length, 0, "akış kapalıyken onay sorusu sorulmamalı");
      assert.equal(plain.deps.idleCloser.enabled, false);
    } finally {
      plain.server.close();
      rmSync(plain.dir, { recursive: true, force: true });
    }
  });
});
