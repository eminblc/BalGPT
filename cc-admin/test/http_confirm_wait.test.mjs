/**
 * HTTP — bekleyen onay turunun ÇAĞIRANA görünümü (CCA-CONFIRM-WAIT).
 *
 * Hook beklerken iş `running` kalır; çağıran (`rcc --admin`) onay bağlantısını
 * iş durumundan (`GET /jobs/{id}` → `pending_confirm`) öğrenir. Doğrulananlar:
 *   • alan yalnız job sahibine ve yalnız sürerken görünür, ikinci jeton yok
 *   • `known_confirm` gönderen istemcinin long-poll'u tur açılınca/değişince
 *     erken döner; göndermeyen (eski) istemci eskisi gibi tam bekler
 *   • iş iptali ve işin bitmesi o oturumun turlarını kapatır
 */

import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { loadConfig } from "../src/config.mjs";
import { buildServer } from "../src/server.mjs";

const CLIENT_ID = "rcc-macbook";
const CLIENT_SECRET = "test-client-secret-en-az-24-karakter";
const SESSION = (conv) => `admin_${CLIENT_ID}_${conv}`;

let dir;
let server;
let deps;
let baseUrl;

class HangingRunner {
  constructor() { this.activeCount = 0; this.pending = new Map(); }
  run(req) {
    return new Promise((resolve, reject) => this.pending.set(req.sessionId, { resolve, reject }));
  }
  finish(sessionId) {
    this.pending.get(sessionId)?.resolve({ answer: "bitti", cliSessionId: "u", usage: null, modelId: "m", toolCalls: 1 });
    this.pending.delete(sessionId);
  }
  cancel(sessionId) {
    const p = this.pending.get(sessionId);
    if (!p) return false;
    this.pending.delete(sessionId);
    p.reject(Object.assign(new Error("İptal edildi"), { code: "cancelled" }));
    return true;
  }
}

before(async () => {
  dir = mkdtempSync(join(tmpdir(), "cc-admin-http-wait-"));
  const config = loadConfig({
    CC_ADMIN_AUDIT_JOURNAL: "false",
    CC_ADMIN_HOST: "127.0.0.1",
    CC_ADMIN_PORT: "0",
    CC_ADMIN_BYPASS_CF: "true",
    CC_ADMIN_CLIENT_ID: CLIENT_ID,
    CC_ADMIN_CLIENT_SECRET: CLIENT_SECRET,
    CC_ADMIN_JWT_SECRET: "jwt-secret-test-en-az-32-karakter-olmali!!",
    CC_ADMIN_CONFIRM_SECRET: "confirm-secret-test-en-az-32-karakter!!",
    CC_ADMIN_PUBLIC_URL: "https://cc-admin.example.com",
    CC_ADMIN_TELEGRAM_BOT_TOKEN: "",
    CC_ADMIN_TELEGRAM_CHAT_ID: "",
    CC_ADMIN_STATE_DIR: join(dir, "state"),
    CC_ADMIN_LOG_DIR: join(dir, "log"),
    CC_ADMIN_ALLOWED_SCOPES: "chat,jobs:read",
    CC_ADMIN_TOKEN_RATE_LIMIT_PER_MIN: "500",
    CC_ADMIN_RATE_LIMIT_PER_MIN: "1000",
  });
  const built = buildServer(config, { runner: new HangingRunner() });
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
  call(path, { method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(body) });

async function auth() {
  const body = await (await post("/auth/token", { client_id: CLIENT_ID, client_secret: CLIENT_SECRET, scope: ["chat", "jobs:read"] })).json();
  return { Authorization: `Bearer ${body.access_token}` };
}

let n = 0;
async function startJob(headers) {
  const conv = `w${++n}`;
  const chat = await (await post("/chat", { message: "onarım", conversation_id: conv }, headers)).json();
  return { jobId: chat.job_id, conv, session: SESSION(conv) };
}

/** Hook'un yapacağı şeyi taklit eder: oturum için bir BLOCK turu açar. */
function openRound(session, { fp = "b".repeat(64) } = {}) {
  const t0 = deps.tickets.mint({ fingerprint: fp, sessionId: session, tier: "BLOCK", index: 0 });
  const t1 = deps.tickets.mint({ fingerprint: fp, sessionId: session, tier: "BLOCK", index: 1 });
  deps.approvals.createPending({
    fingerprint: fp, sessionId: session, tier: "BLOCK", required: 2, nonces: [t0.nonce, t1.nonce],
    toolName: "Bash", commandPreview: "systemctl stop cloudflared",
    rules: [{ id: "BLOCK-CLOUDFLARED-STOP", title: "cloudflared durdurma", why_lockout: "tünel kopar" }],
    callerUrl: t0.url, ttlSeconds: 1800,
  });
  return { fp, callerUrl: t0.url, ownerUrl: t1.url };
}

describe("GET /jobs/{id} — pending_confirm", () => {
  it("sürerken birinci jetonun bağlantısını, kalıbı ve 0/2'yi verir; ikinci jeton YOK", async () => {
    const headers = await auth();
    const { jobId, session } = await startJob(headers);
    const { callerUrl, ownerUrl } = openRound(session);

    const job = await (await call(`/jobs/${jobId}`, { headers })).json();
    assert.equal(job.status, "running");
    assert.equal(job.pending_confirm.url, callerUrl);
    assert.equal(job.pending_confirm.approvals, "0/2");
    assert.equal(job.pending_confirm.tier, "BLOCK");
    assert.match(job.pending_confirm.pattern, /cloudflared durdurma/);
    assert.equal(job.pending_confirm.preview, "systemctl stop cloudflared");
    assert.ok(job.pending_confirm.expires_at > Date.now());
    assert.ok(!JSON.stringify(job).includes(ownerUrl.split("/").pop()), "owner'in jetonu iş yanıtına girmemeli");

    deps.runner.finish(session);
  });

  it("bekleyen tur yokken alan null'dır", async () => {
    const headers = await auth();
    const { jobId, session } = await startJob(headers);
    const job = await (await call(`/jobs/${jobId}`, { headers })).json();
    assert.equal(job.pending_confirm, null);
    deps.runner.finish(session);
  });
});

describe("GET /jobs/{id} — known_confirm long-poll", () => {
  it("tur açılınca erken döner (istemci henüz bilmiyorsa)", async () => {
    const headers = await auth();
    const { jobId, session } = await startJob(headers);
    setTimeout(() => openRound(session), 300);
    const t0 = Date.now();
    const job = await (await call(`/jobs/${jobId}?wait=10&known_confirm=`, { headers })).json();
    assert.ok(Date.now() - t0 < 5000, "tur açılınca long-poll beklemeden dönmeli");
    assert.ok(job.pending_confirm);
    deps.runner.finish(session);
  });

  it("bilinen tur için beklemeye devam eder, tur kapanınca döner", async () => {
    const headers = await auth();
    const { jobId, session } = await startJob(headers);
    const { fp } = openRound(session);
    setTimeout(() => deps.approvals.closeForSession(session), 600);
    const t0 = Date.now();
    const job = await (await call(`/jobs/${jobId}?wait=10&known_confirm=${fp}`, { headers })).json();
    const took = Date.now() - t0;
    assert.ok(took >= 500, `bilinen turda hemen dönmemeli (${took} ms)`);
    assert.ok(took < 5000, `tur kapanınca dönmeli (${took} ms)`);
    assert.equal(job.pending_confirm, null);
    deps.runner.finish(session);
  });

  it("known_confirm göndermeyen (eski) istemci tur varken de tam bekler — sıkı döngü yok", async () => {
    const headers = await auth();
    const { jobId, session } = await startJob(headers);
    openRound(session);
    const t0 = Date.now();
    await (await call(`/jobs/${jobId}?wait=1`, { headers })).json();
    assert.ok(Date.now() - t0 >= 900);
    deps.runner.finish(session);
  });
});

describe("POST /confirm — bekleme kipinde auto_resume", () => {
  it("yanıt auto_resume:true taşır (istemci \"tekrar dene\" demesin)", async () => {
    const headers = await auth();
    const { session } = await startJob(headers);
    const { callerUrl } = openRound(session, { fp: "c".repeat(64) });
    const body = await (await post(`/confirm/${callerUrl.split("/").pop()}`, {}, headers)).json();
    assert.equal(body.ok, true);
    assert.equal(body.auto_resume, true);
    assert.equal(body.redeemed, 1);
    deps.runner.finish(session);
  });
});

describe("tur kapanışı — iş iptali ve iş sonu", () => {
  it("rcc --admin cancel bekleyen turu kapatır", async () => {
    const headers = await auth();
    const { jobId, session } = await startJob(headers);
    const { fp } = openRound(session);
    const resp = await post(`/jobs/${jobId}/cancel`, {}, headers);
    assert.equal(resp.status, 200);
    assert.equal(deps.approvals.peek(fp), null, "iptal edilen işin turu kapanmalı");
  });

  it("iş bitince (ör. zaman aşımı) o oturumun turu kapanır", async () => {
    const headers = await auth();
    const { jobId, session } = await startJob(headers);
    const { fp } = openRound(session);
    deps.runner.finish(session);
    await (await call(`/jobs/${jobId}?wait=2`, { headers })).json();
    assert.equal(deps.approvals.peek(fp), null);
  });
});
