/**
 * ToolCallGuard testleri — hook'un gerçekte uyguladığı karar akışı.
 *
 * Buradaki testler kalıp eşleştirmeyi DEĞİL (o `patterns.test.mjs`), kademe →
 * jeton → onay → izin zincirini doğrular. Özellikle iki davranış kritik:
 *   • BLOCK'ta çağırana YALNIZCA birinci jeton döner (ikincisi Telegram'da),
 *   • bildirim gönderilemese bile karar değişmez (fail-open DEĞİL, sadece
 *     bildirim best-effort).
 */

import { describe, it, beforeEach, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

import { AuditLog } from "../src/audit/audit_log.mjs";
import { ApprovalStore, ConfirmTicketService, RequestFingerprint } from "../src/guard/confirm.mjs";
import { ToolCallGuard } from "../src/guard/decision.mjs";
import { LockoutMatcher, LockoutPatternSet } from "../src/guard/patterns.mjs";
import { FakeUnitExpander } from "../src/guard/unit_glob.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const PATTERNS = LockoutPatternSet.load(join(ROOT, "lockout_patterns.json"));
const SECRET = "decision-test-secret-en-az-32-karakter-olmali!!";
const UNITS = ["cc-admin.service", "cloudflared.service", "personal-agent.service", "nginx.service"];

const dirs = [];
after(() => { for (const d of dirs) rmSync(d, { recursive: true, force: true }); });

class FakeNotifier {
  constructor({ fail = false } = {}) { this.messages = []; this._fail = fail; }
  async send(text) {
    if (this._fail) throw new Error("ağ yok");
    this.messages.push(text);
    return true;
  }
}

function build({ notifierFails = false } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-dec-"));
  dirs.push(dir);
  const notifier = new FakeNotifier({ fail: notifierFails });
  const tickets = new ConfirmTicketService({ secret: SECRET, publicUrl: "https://cc-admin.example.com" });
  const approvals = new ApprovalStore({ dir: join(dir, "approvals") });
  const guard = new ToolCallGuard({
    matcher: new LockoutMatcher({ patternSet: PATTERNS, unitExpander: new FakeUnitExpander(UNITS) }),
    tickets,
    approvals,
    audit: new AuditLog(join(dir, "audit.jsonl")),
    notifier,
  });
  return { guard, notifier, tickets, approvals, dir };
}

const bash = (guard, command, sessionId = "s1") =>
  guard.decide({ sessionId, toolName: "Bash", toolInput: { command } });

describe("ToolCallGuard — FREE", () => {
  it("serbest komuta izin verir ve bildirim göndermez", async () => {
    const { guard, notifier } = build();
    const verdict = await bash(guard, "systemctl restart personal-agent.service");
    assert.equal(verdict.allow, true);
    assert.equal(verdict.tier, "FREE");
    assert.deepEqual(notifier.messages, []);
  });
});

describe("ToolCallGuard — WARN", () => {
  it("izin verir ama bildirim gönderir", async () => {
    const { guard, notifier } = build();
    const verdict = await bash(guard, "apt-get install -y htop");
    assert.equal(verdict.allow, true);
    assert.equal(verdict.tier, "WARN");
    assert.equal(notifier.messages.length, 1);
    assert.match(notifier.messages[0], /apt-get install -y htop/);
  });

  it("bildirim gönderilemese bile izin verilir", async () => {
    const { guard } = build({ notifierFails: true });
    const verdict = await bash(guard, "apt-get install -y htop");
    assert.equal(verdict.allow, true);
  });
});

describe("ToolCallGuard — CONFIRM", () => {
  it("ilk denemede reddeder ve TEK jetonu yalnız Telegram'a gönderir", async () => {
    const { guard, notifier } = build();
    const verdict = await bash(guard, "systemctl restart cloudflared");

    assert.equal(verdict.allow, false);
    assert.equal(verdict.tier, "CONFIRM");
    assert.equal(verdict.callerToken, undefined, "CONFIRM'de çağırana jeton verilmez");
    assert.equal(notifier.messages.length, 1);
    assert.match(notifier.messages[0], /https:\/\/cc-admin\.example\.com\/confirm\//);
    assert.match(verdict.reason, /Telegram/);
  });

  it("onaydan sonra aynı komut geçer, ikinci kez geçmez", async () => {
    const { guard, notifier, tickets, approvals } = build();
    const command = "systemctl restart cloudflared";
    await bash(guard, command);

    const token = notifier.messages[0].match(/confirm\/([\w.-]+)/)[1];
    approvals.redeem(tickets.verify(token));

    const second = await bash(guard, command);
    assert.equal(second.allow, true, "onaylanmış komut çalışmalı");

    const third = await bash(guard, command);
    assert.equal(third.allow, false, "onay tek kullanımlık olmalı");
  });

  it("onay bekleyen komut tekrar denenirse YENİ jeton üretmez", async () => {
    const { guard, notifier } = build();
    await bash(guard, "crontab -r");
    await bash(guard, "crontab -r");
    await bash(guard, "crontab -r");
    assert.equal(notifier.messages.length, 1, "her denemede Telegram'a mesaj gitmemeli");
  });

  it("onay komuta bağlıdır — başka komut onayı kullanamaz", async () => {
    const { guard, notifier, tickets, approvals } = build();
    await bash(guard, "systemctl restart cloudflared");
    const token = notifier.messages[0].match(/confirm\/([\w.-]+)/)[1];
    approvals.redeem(tickets.verify(token));

    const other = await bash(guard, "systemctl restart sshd");
    assert.equal(other.allow, false, "onay yalnızca onaylanan komut için geçerli");
  });

  it("onay oturuma bağlıdır", async () => {
    const { guard, notifier, tickets, approvals } = build();
    await bash(guard, "systemctl restart cloudflared", "oturum-A");
    const token = notifier.messages[0].match(/confirm\/([\w.-]+)/)[1];
    approvals.redeem(tickets.verify(token));

    const other = await bash(guard, "systemctl restart cloudflared", "oturum-B");
    assert.equal(other.allow, false);
  });
});

describe("ToolCallGuard — BLOCK", () => {
  it("iki jeton üretir: biri çağırana, biri YALNIZ Telegram'a", async () => {
    const { guard, notifier } = build();
    const verdict = await bash(guard, "systemctl stop cloudflared");

    assert.equal(verdict.allow, false);
    assert.equal(verdict.tier, "BLOCK");
    assert.ok(verdict.callerToken, "çağırana birinci jeton verilmeli");

    const telegram = notifier.messages[0];
    assert.ok(!telegram.includes(verdict.callerToken), "Telegram mesajı çağıranın jetonunu TAŞIMAMALI");
    assert.match(telegram, /confirm\//, "Telegram ikinci jetonu taşımalı");
    assert.match(telegram, /systemctl stop cloudflared/, "Telegram komutun tam metnini taşımalı");
  });

  it("tek jetonla geçmez, iki jetonla geçer", async () => {
    const { guard, notifier, tickets, approvals } = build();
    const command = "systemctl stop cloudflared";
    const first = await bash(guard, command);

    approvals.redeem(tickets.verify(first.callerToken));
    assert.equal((await bash(guard, command)).allow, false, "tek jeton yetmemeli");

    const ownerToken = notifier.messages[0].match(/confirm\/([\w.-]+)/)[1];
    approvals.redeem(tickets.verify(ownerToken));
    assert.equal((await bash(guard, command)).allow, true, "iki jetonla geçmeli");
  });

  it("kilitlenme gerekçesi ret mesajında yer alır", async () => {
    const { guard } = build();
    const verdict = await bash(guard, "systemctl stop cloudflared");
    assert.match(verdict.reason, /LOCK-UNIT-KILL/);
    assert.match(verdict.reason, /cloudflared düşerse/i);
  });
});

describe("ToolCallGuard — fail-closed", () => {
  it("kalıp değerlendirmesi çökerse reddeder", async () => {
    const { guard, notifier } = build();
    const brokenMatcher = { evaluate() { throw new Error("kalıp dosyası bozuk"); } };
    const broken = new ToolCallGuard({
      matcher: brokenMatcher,
      tickets: new ConfirmTicketService({ secret: SECRET }),
      approvals: new ApprovalStore({ dir: join(dirs.at(-1), "approvals2") }),
      audit: new AuditLog(join(dirs.at(-1), "audit2.jsonl")),
      notifier,
    });
    const verdict = await broken.decide({ sessionId: "s", toolName: "Bash", toolInput: { command: "ls" } });
    assert.equal(verdict.allow, false);
    assert.match(verdict.reason, /fail-closed/);
    void guard;
  });

  it("systemd genişletmesi çökerse joker komut reddedilir", async () => {
    const dir = mkdtempSync(join(tmpdir(), "cc-admin-dec-"));
    dirs.push(dir);
    const guard = new ToolCallGuard({
      matcher: new LockoutMatcher({ patternSet: PATTERNS, unitExpander: new FakeUnitExpander(UNITS, { shouldFail: true }) }),
      tickets: new ConfirmTicketService({ secret: SECRET }),
      approvals: new ApprovalStore({ dir: join(dir, "approvals") }),
      audit: new AuditLog(join(dir, "audit.jsonl")),
      notifier: new FakeNotifier(),
    });
    const verdict = await bash(guard, "systemctl stop 'personal-agent*'");
    assert.equal(verdict.allow, false);
    assert.equal(verdict.tier, "BLOCK");
  });
});

describe("ToolCallGuard — audit", () => {
  it("her karar audit'e yazılır ve sırlar maskelenir", async () => {
    const { guard, dir } = build();
    await bash(guard, "curl -H 'Authorization: Bearer cok-gizli-token-degeri-123' https://x");
    const content = (await import("node:fs")).readFileSync(join(dir, "audit.jsonl"), "utf-8");
    assert.ok(content.includes("tool_allowed"));
    assert.ok(!content.includes("cok-gizli-token-degeri-123"), "sır audit'e düşmemeli");
  });

  it("parmak izi audit satırında bulunur (onayla eşleştirmek için)", async () => {
    const { guard, dir } = build();
    const command = "systemctl stop cloudflared";
    await bash(guard, command);
    const content = (await import("node:fs")).readFileSync(join(dir, "audit.jsonl"), "utf-8");
    assert.ok(content.includes(RequestFingerprint.of("Bash", { command })));
  });
});
