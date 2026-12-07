/**
 * BLOCK/CONFIRM onayı — BEKLEYEN hook (CCA-CONFIRM-WAIT).
 *
 * Eski akış: kalıba takılan araç çağrısı REDDEDİLİR, ajan "onay bekleniyor"
 * deyip işi bitirir, çağıran onaylar, "tekrar dene" der, ajan komutu yeniden
 * üretir — parmak izi kayarsa onay boşa gider (runbook §6.3, üç kez yaşandı).
 *
 * Yeni akış: hook REDDETMEZ; onay turunu açar ve AYNI araç çağrısında bekler.
 * İki onay gelince izin verir (komut yeniden üretilmez, parmak izi kaymaz);
 * ret, süre dolumu, iş iptali, panik kilidi ya da sahipsiz kalma → RED.
 *
 * Bu dosya bekleme yolunun her çıkışını ve güvenlik sınırını doğrular:
 *   • 2/2 → izin; tek onay → hâlâ bekler
 *   • ret → red (rejected), süre dolumu → red + tur kapanır
 *   • iş iptali (closeForSession) → red
 *   • aynı parmak izli iki istek TEK turu paylaşır, komut BİR kez çalışır
 *   • ikinci jeton hiçbir yapılandırılmış görünüme girmez
 *   • alarm sayacı: bekleyen tur `tool_denied_confirm_required` YAZMAZ
 */

import { describe, it, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

import { AuditLog } from "../src/audit/audit_log.mjs";
import { ApprovalStore, ConfirmTicketService, RequestFingerprint } from "../src/guard/confirm.mjs";
import { ApprovalWaiter } from "../src/guard/approval_wait.mjs";
import { ToolCallGuard } from "../src/guard/decision.mjs";
import { LockoutMatcher, LockoutPatternSet } from "../src/guard/patterns.mjs";
import { FakeUnitExpander } from "../src/guard/unit_glob.mjs";
import { SessionContextStore } from "../src/guard/session_context.mjs";
import { pendingConfirmFor } from "../src/jobs/pending_confirm.mjs";
import { HOOK_TIMEOUT_SECONDS, HOOK_DEADLINE_MARGIN_SECONDS, loadConfig } from "../src/config.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const PATTERNS = LockoutPatternSet.load(join(ROOT, "lockout_patterns.json"));
const SECRET = "confirm-wait-test-secret-en-az-32-karakter!!";
const UNITS = ["cc-admin.service", "cloudflared.service", "personal-agent.service"];
const BLOCK_CMD = "systemctl stop cloudflared";
const CONFIRM_CMD = "systemctl restart cloudflared";

const dirs = [];
after(() => { for (const d of dirs) rmSync(d, { recursive: true, force: true }); });

class FakeNotifier {
  constructor() { this.messages = []; this.queuePath = join(tmpdir(), "q.jsonl"); }
  async send(text) { this.messages.push(text); return true; }
}

function build({ ttlSeconds = 30, pollMs = 5, hard = () => false, abandoned = () => false } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-wait-"));
  dirs.push(dir);
  const notifier = new FakeNotifier();
  const tickets = new ConfirmTicketService({ secret: SECRET, publicUrl: "https://cc-admin.example.com" });
  // Hook tarafı: tur penceresi `ttlSeconds`. Servis tarafı (onay ucu) ayrı bir
  // ApprovalStore'dur ve onaydan sonraki tüketme penceresini (300 sn) taşır.
  const approvals = new ApprovalStore({ dir: join(dir, "approvals"), ttlSeconds: ttlSeconds });
  const serviceApprovals = new ApprovalStore({ dir: join(dir, "approvals"), ttlSeconds: 300 });
  const sessionContext = new SessionContextStore({ dir: join(dir, "ctx") });
  const audit = new AuditLog(join(dir, "audit.jsonl"));
  const waiter = new ApprovalWaiter({ approvals, pollMs, isHardLocked: hard, isAbandoned: abandoned });
  const guard = new ToolCallGuard({
    matcher: new LockoutMatcher({ patternSet: PATTERNS, unitExpander: new FakeUnitExpander(UNITS) }),
    tickets, approvals, audit, notifier, sessionContext,
    waiter, roundTtlSeconds: ttlSeconds,
  });
  return { guard, notifier, tickets, approvals, serviceApprovals, sessionContext, dir };
}

const fpOf = (command) => RequestFingerprint.of("Bash", { command });
const decide = (guard, command, sessionId = "admin_macbook_c1") =>
  guard.decide({ sessionId, toolName: "Bash", toolInput: { command } });
const auditEvents = (dir) =>
  readFileSync(join(dir, "audit.jsonl"), "utf-8").split("\n").filter(Boolean).map((l) => JSON.parse(l).event);
const tokenOf = (url) => url.split("/").pop();

async function until(predicate, ms = 2000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    const value = predicate();
    if (value) return value;
    await new Promise((r) => setTimeout(r, 5));
  }
  throw new Error("koşul zamanında gerçekleşmedi");
}

/** Hook'un açtığı turu bekler; çağıranın ve owner'in bağlantılarını döndürür. */
async function openedRound(ctx, command) {
  const record = await until(() => ctx.approvals.peek(fpOf(command)));
  const ownerUrl = ctx.notifier.messages[0].split("\n").at(-1);
  return { record, callerUrl: record.caller_url, ownerUrl };
}

function approve(ctx, url) {
  return ctx.serviceApprovals.redeem(ctx.tickets.verify(tokenOf(url)));
}

describe("bekleyen hook — BLOCK", () => {
  it("reddetmez, bekler; iki onay gelince AYNI çağrıya izin verir", async () => {
    const ctx = build();
    let settled = false;
    const pending = decide(ctx.guard, BLOCK_CMD).then((v) => { settled = true; return v; });

    const { callerUrl, ownerUrl } = await openedRound(ctx, BLOCK_CMD);
    assert.notEqual(callerUrl, ownerUrl, "çağıranın ve owner'in jetonları ayrı olmalı");

    approve(ctx, callerUrl);
    await new Promise((r) => setTimeout(r, 40));
    assert.equal(settled, false, "tek onayla (1/2) beklemeye devam etmeli");

    approve(ctx, ownerUrl);
    const verdict = await pending;
    assert.equal(verdict.allow, true);
    assert.equal(verdict.tier, "BLOCK");
    assert.equal(ctx.approvals.peek(fpOf(BLOCK_CMD)), null, "onay tüketilmeli (tek kullanımlık)");
  });

  it("owner reddederse RED döner (zaman aşımından ayrı)", async () => {
    const ctx = build();
    const pending = decide(ctx.guard, BLOCK_CMD);
    const { ownerUrl } = await openedRound(ctx, BLOCK_CMD);
    ctx.serviceApprovals.reject(ctx.tickets.verify(tokenOf(ownerUrl)), { identity: "owner" });

    const verdict = await pending;
    assert.equal(verdict.allow, false);
    assert.equal(verdict.rejected, true);
    assert.match(verdict.reason, /REDDETTİ/);
    assert.ok(auditEvents(ctx.dir).includes("tool_denied_rejected"));
  });

  it("süre dolunca RED döner, tur kapanır ve gerekçe yazılır", async () => {
    const ctx = build({ ttlSeconds: 0.3 });
    const verdict = await decide(ctx.guard, BLOCK_CMD);
    assert.equal(verdict.allow, false);
    assert.match(verdict.reason, /SÜRESİ DOLDU/);
    assert.equal(ctx.approvals.peek(fpOf(BLOCK_CMD)), null, "tur kapanmalı");
    assert.ok(auditEvents(ctx.dir).includes("tool_denied_confirm_expired"));
  });

  it("iş iptal edilince (closeForSession) RED döner", async () => {
    const ctx = build();
    const pending = decide(ctx.guard, BLOCK_CMD, "admin_macbook_iptal");
    await openedRound(ctx, BLOCK_CMD);
    assert.equal(ctx.serviceApprovals.closeForSession("admin_macbook_iptal"), 1);

    const verdict = await pending;
    assert.equal(verdict.allow, false);
    assert.match(verdict.reason, /kapatıldı/i);
    assert.ok(auditEvents(ctx.dir).includes("tool_denied_confirm_closed"));
  });

  it("panik kilidi bekleme sırasında devreye girerse RED döner", async () => {
    let hard = false;
    const ctx = build({ hard: () => hard });
    const pending = decide(ctx.guard, BLOCK_CMD);
    await openedRound(ctx, BLOCK_CMD);
    hard = true;
    const verdict = await pending;
    assert.equal(verdict.allow, false);
    assert.match(verdict.reason, /panik/i);
  });

  it("CLI süreci öldüyse (sahipsiz hook) RED döner", async () => {
    let gone = false;
    const ctx = build({ abandoned: () => gone });
    const pending = decide(ctx.guard, BLOCK_CMD);
    await openedRound(ctx, BLOCK_CMD);
    gone = true;
    const verdict = await pending;
    assert.equal(verdict.allow, false);
  });

  it("aynı parmak izli iki istek TEK turu paylaşır; komut YALNIZ bir kez çalışır", async () => {
    const ctx = build();
    const a = decide(ctx.guard, BLOCK_CMD, "admin_macbook_a");
    const { callerUrl, ownerUrl } = await openedRound(ctx, BLOCK_CMD);
    const b = decide(ctx.guard, BLOCK_CMD, "admin_macbook_b");
    await until(() => (ctx.approvals.peek(fpOf(BLOCK_CMD))?.sessions ?? []).includes("admin_macbook_b"));
    assert.equal(ctx.notifier.messages.filter((m) => m.includes("onay istiyor")).length, 1, "ikinci tur açılmamalı");

    approve(ctx, callerUrl);
    approve(ctx, ownerUrl);
    const verdicts = await Promise.all([a, b]);
    assert.equal(verdicts.filter((v) => v.allow).length, 1, "onay tek kullanımlık — tek çağrı çalışmalı");
    const loser = verdicts.find((v) => !v.allow);
    assert.match(loser.reason, /başka bir oturum/);
  });

  it("alarm sayacı: bekleyen tur `tool_denied_confirm_required` YAZMAZ", async () => {
    const ctx = build();
    const pending = decide(ctx.guard, BLOCK_CMD);
    const { callerUrl, ownerUrl } = await openedRound(ctx, BLOCK_CMD);
    approve(ctx, callerUrl);
    approve(ctx, ownerUrl);
    await pending;
    const events = auditEvents(ctx.dir);
    assert.ok(!events.includes("tool_denied_confirm_required"), "bekleyen tur red sayılmamalı");
    assert.ok(events.includes("tool_confirm_wait_started"));
    assert.ok(events.includes("tool_allowed_after_confirm"));
  });

  it("Telegram mesajı: kalıp adı, iş kimliği ve süre taşır; ajan beklediğini söyler", async () => {
    const ctx = build({ ttlSeconds: 1800 });
    ctx.sessionContext.write({ sessionId: "admin_macbook_c1", clientId: "macbook", jobId: "1234abcd-0000-0000-0000-000000000000" });
    const pending = decide(ctx.guard, BLOCK_CMD);
    await openedRound(ctx, BLOCK_CMD);
    const lines = ctx.notifier.messages[0].split("\n");
    assert.ok(lines.length <= 4);
    assert.match(lines[0], /BLOCK/);
    assert.match(lines[0], /systemd unit/i, "kalıp adı ilk satırda olmalı");
    assert.match(lines[0], /ajan bekliyor/);
    assert.match(lines[2], /1234abcd/, "iş kimliği görünmeli");
    assert.match(lines[2], /30 dk/);
    ctx.serviceApprovals.closeForSession("admin_macbook_c1");
    await pending;
  });
});

describe("bekleyen hook — CONFIRM", () => {
  it("tek onayla (Telegram'daki bağlantı) aynı çağrı sürer", async () => {
    const ctx = build();
    const pending = decide(ctx.guard, CONFIRM_CMD);
    const { ownerUrl } = await openedRound(ctx, CONFIRM_CMD);
    approve(ctx, ownerUrl);
    const verdict = await pending;
    assert.equal(verdict.allow, true);
    assert.equal(verdict.tier, "CONFIRM");
  });
});

describe("çağıranın görünümü — pending_confirm", () => {
  it("birinci jetonu, kalıbı, önizlemeyi ve 0/2'yi verir; ikinci jeton YOKTUR", async () => {
    const ctx = build();
    const pending = decide(ctx.guard, `${BLOCK_CMD} # TOKEN=sk-ant-abcdefghijklmnop1234`, "admin_macbook_v");
    const record = await until(() => ctx.approvals.pendingRecordsForSession("admin_macbook_v")[0]);
    const ownerUrl = ctx.notifier.messages[0].split("\n").at(-1);

    const view = pendingConfirmFor(ctx.serviceApprovals, "admin_macbook_v");
    assert.equal(view.tier, "BLOCK");
    assert.equal(view.approvals, "0/2");
    assert.equal(view.url, record.caller_url);
    assert.match(view.url, /^https:\/\/cc-admin\.example\.com\/confirm\//);
    assert.ok(view.pattern.length > 0);
    assert.ok(view.expires_at > Date.now());
    assert.ok(!view.preview.includes("sk-ant-abcdefghijklmnop1234"), "önizleme sırsız olmalı");
    assert.ok(!JSON.stringify(view).includes(tokenOf(ownerUrl)), "owner'in jetonu çağırana gitmemeli");
    // Kayıt da ikinci jetonu taşımaz (yalnız nonce'lar).
    assert.ok(!JSON.stringify(record).includes(tokenOf(ownerUrl)));

    approve(ctx, view.url);
    assert.equal(pendingConfirmFor(ctx.serviceApprovals, "admin_macbook_v").approvals, "1/2");
    ctx.serviceApprovals.closeForSession("admin_macbook_v");
    await pending;
  });

  it("bekleyen tur yoksa null döner; başka oturumun turu görünmez", async () => {
    const ctx = build();
    const pending = decide(ctx.guard, BLOCK_CMD, "admin_macbook_x");
    await openedRound(ctx, BLOCK_CMD);
    assert.equal(pendingConfirmFor(ctx.serviceApprovals, "admin_baska_y"), null);
    ctx.serviceApprovals.closeForSession("admin_macbook_x");
    await pending;
  });
});

describe("ApprovalStore — bekleme yolu için sertleştirme", () => {
  function store(ttlSeconds = 60) {
    const dir = mkdtempSync(join(tmpdir(), "cc-admin-store-"));
    dirs.push(dir);
    return { dir, approvals: new ApprovalStore({ dir, ttlSeconds }) };
  }
  const FP = "a".repeat(64);
  const create = (approvals, extra = {}) => approvals.createPending({
    fingerprint: FP, sessionId: "s1", tier: "BLOCK", required: 2, nonces: ["n1", "n2"],
    toolName: "Bash", commandPreview: "x", ...extra,
  });

  it("consume ATOMİKTİR — eşzamanlı iki tüketiciden yalnız biri kaydı alır", () => {
    const { approvals } = store();
    create(approvals);
    approvals.redeem({ fp: FP, n: "n1" });
    approvals.redeem({ fp: FP, n: "n2" });
    const results = [approvals.consume(FP, "a"), approvals.consume(FP, "b")];
    assert.equal(results.filter(Boolean).length, 1);
  });

  it("onay tamamlanınca tüketme penceresi kısalır (onaylanmış tur saatlerce durmaz)", () => {
    const { approvals } = store(1800);
    const service = new ApprovalStore({ dir: approvals._dir, ttlSeconds: 300 });
    create(approvals);
    service.redeem({ fp: FP, n: "n1" });
    const { record } = service.redeem({ fp: FP, n: "n2" });
    assert.ok(record.expires_at <= Date.now() + 300_000 + 50);
  });

  it("yazım atomiktir — kayıt dizininde yarım/geçici dosya kalmaz", () => {
    const { dir, approvals } = store();
    create(approvals);
    approvals.attachSession(FP, "s2");
    assert.deepEqual(readdirSync(dir), [`${FP}.json`]);
  });

  it("closeForSession: paylaşılan turdan yalnız oturumu çıkarır, son oturumda turu kapatır", () => {
    const { approvals } = store();
    create(approvals);
    approvals.attachSession(FP, "s2");
    assert.equal(approvals.closeForSession("s1"), 0);
    assert.deepEqual(approvals.peek(FP).sessions, ["s2"]);
    assert.equal(approvals.closeForSession("s2"), 1);
    assert.equal(approvals.peek(FP), null);
  });

  it("createPending tur penceresini çağıranın verdiği süreyle açar", () => {
    const { approvals } = store(300);
    const rec = create(approvals, { ttlSeconds: 1800 });
    assert.ok(rec.expires_at > Date.now() + 1_700_000);
  });
});

describe("yapılandırma — hook zaman aşımı bekleme süresini taşır", () => {
  it("settings.json zaman aşımı HOOK_TIMEOUT_SECONDS ile aynıdır", () => {
    const settings = JSON.parse(readFileSync(join(ROOT, "claude", "settings.json"), "utf-8"));
    const hook = settings.hooks.PreToolUse[0].hooks[0];
    assert.equal(hook.timeout, HOOK_TIMEOUT_SECONDS);
  });

  it("varsayılan bekleme 30 dk; hook bütçesini aşan değer kırpılır", () => {
    assert.equal(loadConfig({}).confirmWaitSeconds, 1800);
    const max = HOOK_TIMEOUT_SECONDS - HOOK_DEADLINE_MARGIN_SECONDS;
    assert.equal(loadConfig({ CC_ADMIN_CONFIRM_WAIT_SECONDS: "99999" }).confirmWaitSeconds, max);
    assert.equal(loadConfig({ CC_ADMIN_CONFIRM_WAIT_SECONDS: "0" }).confirmWaitSeconds, 0, "0 = eski (beklemesiz) kip");
  });
});
