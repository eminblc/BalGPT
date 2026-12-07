/**
 * 2026-08-16 düzeltmelerinin regresyon testleri.
 *
 * Buradaki her `describe` canlıda yaşanmış bir arızaya karşılık gelir:
 *   • Onay mesajı okunamayacak kadar uzundu           → kısa mesaj + sayfa
 *   • Reddetmek "zaman aşımını beklemek" demekti       → açık ret sinyali
 *   • Telegram kırıkken BLOCK onayı imkânsızdı         → ikinci bildirim yolu
 *   • Kuyruğa yazılan jetonu ajan okuyabiliyordu       → jeton maskeleme
 */

import { describe, it, beforeEach, after } from "node:test";
import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

import { AuditLog } from "../src/audit/audit_log.mjs";
import { ApprovalStore, ConfirmTicketService } from "../src/guard/confirm.mjs";
import { ToolCallGuard, clientIdFromSession, describeCall, describeCallFull, headline } from "../src/guard/decision.mjs";
import { SessionContextStore } from "../src/guard/session_context.mjs";
import { LockoutMatcher, LockoutPatternSet } from "../src/guard/patterns.mjs";
import { FakeUnitExpander } from "../src/guard/unit_glob.mjs";
import { ApprovalSpool } from "../src/notify/approval_spool.mjs";
import { TelegramNotifier } from "../src/notify/telegram.mjs";
import { QUEUE_MASK_NOTE, maskApprovalLinks } from "../src/notify/queue_mask.mjs";
import { decisionPage, resultPage } from "../src/http/confirm_page.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const PATTERNS = LockoutPatternSet.load(join(ROOT, "lockout_patterns.json"));
const SECRET = "approval-flow-test-secret-en-az-32-karakter!!";
const UNITS = ["cc-admin.service", "cloudflared.service", "personal-agent.service"];

const dirs = [];
after(() => { for (const d of dirs) rmSync(d, { recursive: true, force: true }); });

class FakeNotifier {
  constructor({ mode = "ok" } = {}) {
    this.messages = [];
    this._mode = mode;
    this.queuePath = join(tmpdir(), "notify_queue.jsonl");  // yalnız raporlanır, yazılmaz
  }
  async send(text) {
    if (this._mode === "false") return false;
    this.messages.push(text);
    return true;
  }
}

function build({ notifierMode = "ok" } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-flow-"));
  dirs.push(dir);
  const notifier = new FakeNotifier({ mode: notifierMode });
  const tickets = new ConfirmTicketService({ secret: SECRET, publicUrl: "https://cc-admin.example.com" });
  const approvals = new ApprovalStore({ dir: join(dir, "approvals") });
  const spool = new ApprovalSpool({ dir: join(dir, "spool") });
  const sessionContext = new SessionContextStore({ dir: join(dir, "ctx") });
  const guard = new ToolCallGuard({
    matcher: new LockoutMatcher({ patternSet: PATTERNS, unitExpander: new FakeUnitExpander(UNITS) }),
    tickets,
    approvals,
    audit: new AuditLog(join(dir, "audit.jsonl")),
    notifier,
    spool,
    sessionContext,
  });
  return { guard, notifier, tickets, approvals, spool, sessionContext, dir };
}

const bash = (guard, command, sessionId = "admin_macbook_c1") =>
  guard.decide({ sessionId, toolName: "Bash", toolInput: { command } });

const spoolEntries = (dir) =>
  readdirSync(join(dir, "spool")).map((f) => JSON.parse(readFileSync(join(dir, "spool", f), "utf-8")));

const auditLines = (dir) =>
  readFileSync(join(dir, "audit.jsonl"), "utf-8").split("\n").filter(Boolean).map((l) => JSON.parse(l));

// ══════════════════════════════════════════════════════════════════════
// 1 — MESAJ KISA, SAYFA UZUN
// ══════════════════════════════════════════════════════════════════════

describe("Telegram mesajı — kısa biçim", () => {
  it("en fazla dört satır ve bağlantı taşır", async () => {
    const { guard, notifier } = build();
    await bash(guard, "systemctl restart cloudflared");

    const lines = notifier.messages[0].split("\n");
    assert.ok(lines.length <= 4, `mesaj ${lines.length} satır — en fazla 4 olmalı`);
    assert.match(lines[0], /cc_admin onay istiyor/);
    assert.match(lines.at(-1), /^https:\/\/cc-admin\.example\.com\/confirm\//);
  });

  it("kural gerekçesi ve parmak izi mesajda DEĞİL, sayfada durur", async () => {
    const { guard, notifier, approvals } = build();
    const verdict = await bash(guard, "systemctl restart cloudflared");

    const msg = notifier.messages[0];
    assert.doesNotMatch(msg, /why_lockout|geri dönüş yolu kalmaz/i, "uzun gerekçe mesaja girmemeli");
    assert.ok(!msg.includes(verdict.fingerprint), "parmak izi mesaja girmemeli");

    // …ama kayıtta (dolayısıyla sayfada) hepsi var.
    const record = approvals.peek(verdict.fingerprint);
    assert.ok(record.rules.length > 0);
    assert.ok(record.rules[0].id);
    assert.ok(record.rules[0].why_lockout);
  });

  it("çok satırlı komut mesajı tek satıra indirger", async () => {
    const { guard, notifier } = build();
    await bash(guard, "systemctl restart cloudflared\necho bitti\necho gercekten");
    const lines = notifier.messages[0].split("\n");
    assert.ok(lines.length <= 4, `çok satırlı komut mesaj sözleşmesini bozmamalı (${lines.length} satır)`);
  });

  it("isteyen bilgisi (client · kaynak · kalan süre) satırı vardır", async () => {
    const { guard, notifier, sessionContext } = build();
    sessionContext.write({ sessionId: "admin_macbook_c1", clientId: "macbook", ip: "198.51.100.9", ray: "ray-42" });
    await bash(guard, "systemctl restart cloudflared");

    const who = notifier.messages[0].split("\n")[2];
    assert.match(who, /macbook/);
    assert.match(who, /ray-42/);
    // Kalan süre iki dakikanın üstünde dakikayla yazılır ("5 dk"), altında saniyeyle.
    assert.match(who, /\d (?:sn|dk)/);  // geri izlemesiz (S8786)
  });

  it("oturum bağlamı yoksa client_id oturum adından türetilir", () => {
    assert.equal(clientIdFromSession("admin_macbook_c1"), "macbook");
    assert.equal(clientIdFromSession("baska-bicim"), "");
  });

  it("BLOCK'ta mesajdaki bağlantı İKİNCİ jetondur (ajanınki değil)", async () => {
    const { guard, notifier } = build();
    const verdict = await bash(guard, "systemctl stop cloudflared");
    assert.ok(!notifier.messages[0].includes(verdict.callerToken), "ajanın jetonu Telegram'a gitmemeli");
  });
});

describe("Onay sayfası", () => {
  const record = {
    fingerprint: "a".repeat(64),
    tier: "BLOCK",
    required: 2,
    redeemed: ["nonce1"],
    tool_name: "Bash",
    command_preview: "systemctl stop cloudflared",
    command_full: "systemctl stop cloudflared && echo <bitti>",
    rules: [{ id: "LOCK-UNIT-KILL", title: "Erişim zinciri", why_lockout: "Makineye erişim kalmaz." }],
    requester: { client_id: "macbook", ip: "203.0.113.4", ray: "ray-7" },
    origin_session: "admin_macbook_c1",
    created_at: 1_700_000_000_000,
    expires_at: 1_700_000_300_000,
  };

  it("tam komutu, kural ID'sini ve gerekçesini gösterir", () => {
    const html = decisionPage({ token: "jeton.abc", record, now: record.created_at });
    assert.match(html, /systemctl stop cloudflared &amp;&amp; echo &lt;bitti&gt;/, "tam komut kaçışlanmış olmalı");
    assert.match(html, /LOCK-UNIT-KILL/);
    assert.match(html, /Makineye erişim kalmaz/);
  });

  it("isteyen, kalan süre ve kaçıncı onay bilgisini gösterir", () => {
    const html = decisionPage({ token: "jeton.abc", record, now: record.created_at });
    assert.match(html, /macbook/);
    assert.match(html, /ray-7/);
    assert.match(html, /300 sn/);
    assert.match(html, /2\/2\. onay/, "kaçıncı onay olduğu görünmeli");
  });

  it("ONAYLA ve REDDET düğmelerini doğru uçlara gönderir", () => {
    const html = decisionPage({ token: "jeton.abc", record, now: record.created_at });
    assert.match(html, /action="\/confirm\/jeton\.abc\/approve"/);
    assert.match(html, /action="\/confirm\/jeton\.abc\/reject"/);
  });

  it("HTML enjeksiyonu kaçışlanır", () => {
    const evil = { ...record, command_full: '<script>alert(1)</script>' };
    const html = decisionPage({ token: "t.t", record: evil, now: record.created_at });
    assert.doesNotMatch(html, /<script>alert/);
    assert.match(html, /&lt;script&gt;/);
  });

  it("Write onayı: sayfa yolun yanında yazılacak İÇERİĞİ de gösterir", async () => {
    const { guard, approvals } = build();
    const content = "owner ALL=(ALL) NOPASSWD: ALL\n# <gizli-satir>";
    const verdict = await guard.decide({
      sessionId: "admin_macbook_c1", toolName: "Write",
      toolInput: { file_path: "/etc/sudoers.d/cc-admin", content },
    });
    assert.ok(!verdict.allow);
    assert.ok(["CONFIRM", "BLOCK"].includes(verdict.tier), `kademe ${verdict.tier}`);
    const html = decisionPage({ token: "t.t", record: approvals.peek(verdict.fingerprint) });
    assert.match(html, /\/etc\/sudoers\.d\/cc-admin/);
    assert.match(html, /owner ALL=\(ALL\) NOPASSWD: ALL/, "içerik sayfada olmalı");
    assert.match(html, /&lt;gizli-satir&gt;/, "içerik kaçışlanmış görünmeli");
  });

  it("Edit/MultiEdit/NotebookEdit: eski ve yeni metin tam görünür", () => {
    const edit = describeCallFull("Edit", { file_path: "/etc/ssh/sshd_config", old_string: "PermitRootLogin yes", new_string: "PermitRootLogin no" }).text;
    assert.match(edit, /PermitRootLogin yes/);
    assert.match(edit, /PermitRootLogin no/);
    const multi = describeCallFull("MultiEdit", { file_path: "/x", edits: [{ old_string: "A1", new_string: "B1" }, { old_string: "A2", new_string: "B2" }] }).text;
    for (const m of ["A1", "B1", "A2", "B2"]) assert.ok(multi.includes(m), m);
    const nb = describeCallFull("NotebookEdit", { notebook_path: "/n.ipynb", new_source: "print('selam')", cell_id: "c1" }).text;
    assert.match(nb, /print\('selam'\)/);
  });

  it("uzun Bash komutu onay sayfası metninde KESİLMEZ", () => {
    const long = `echo ${"x".repeat(20_000)} END-MARK`;
    const full = describeCallFull("Bash", { command: long });
    assert.equal(full.text, long);
    assert.equal(full.truncated, false);
  });

  it("üst sınır aşılırsa kırpma işaretlenir ve sayfa uyarır", () => {
    const full = describeCallFull("Write", { file_path: "/x", content: "y".repeat(500) }, 100);
    assert.equal(full.truncated, true);
    assert.match(full.text, /KESİLDİ/);
    const record = { fingerprint: "a".repeat(64), tier: "CONFIRM", required: 1, redeemed: [], command_full: full.text, command_truncated: true, created_at: 0, expires_at: 1000 };
    assert.match(decisionPage({ token: "t.t", record, now: 0 }), /KESİLDİ/);
  });

  it("sonuç sayfası sade kalır", () => {
    const html = resultPage({ title: "Reddedildi", message: "İstek reddedildi.", command: "rm -rf /" });
    assert.match(html, /Reddedildi/);
    assert.match(html, /rm -rf \//);
  });
});

// ══════════════════════════════════════════════════════════════════════
// 1b — AÇIK RET
// ══════════════════════════════════════════════════════════════════════

describe("Açık ret — zaman aşımından farklı sinyal", () => {
  it("reddedilen istek ajana 'REDDEDİLDİ' der ve rejected bayrağı taşır", async () => {
    const { guard, notifier, tickets, approvals } = build();
    await bash(guard, "systemctl restart cloudflared");
    const token = notifier.messages[0].match(/confirm\/([\w.-]+)/)[1];
    approvals.reject(tickets.verify(token), { identity: "owner@example.com" });

    const retry = await bash(guard, "systemctl restart cloudflared");
    assert.equal(retry.allow, false);
    assert.equal(retry.rejected, true, "zaman aşımından ayırt edilebilir olmalı");
    assert.match(retry.reason, /REDDEDİLDİ/);
    assert.match(retry.reason, /zaman aşımı değil/);
  });

  it("ret audit'e 'confirm_rejected' benzeri ayrı bir olay olarak düşer", async () => {
    const { guard, notifier, tickets, approvals, dir } = build();
    await bash(guard, "systemctl restart cloudflared");
    const token = notifier.messages[0].match(/confirm\/([\w.-]+)/)[1];
    approvals.reject(tickets.verify(token), { identity: "owner@example.com" });
    await bash(guard, "systemctl restart cloudflared");

    const events = auditLines(dir).map((l) => l.event);
    assert.ok(events.includes("tool_denied_rejected"), "ret ayrı bir denetim olayı olmalı");
  });

  it("ret kalıcı yasak DEĞİL — sonraki deneme yeni tur başlatır", async () => {
    const { guard, notifier, tickets, approvals } = build();
    await bash(guard, "systemctl restart cloudflared");
    const token = notifier.messages[0].match(/confirm\/([\w.-]+)/)[1];
    approvals.reject(tickets.verify(token), {});

    const first = await bash(guard, "systemctl restart cloudflared");   // mezar taşını tüketir
    assert.equal(first.rejected, true);

    const second = await bash(guard, "systemctl restart cloudflared");  // yeni tur
    assert.equal(second.rejected, undefined);
    assert.ok(approvals.peek(second.fingerprint), "yeni onay turu kurulmalı");
    assert.equal(notifier.messages.length, 2, "yeni tur yeni bildirim üretmeli");
  });

  it("reddedilen kayıt tüketilemez ve bekleyen listesinde görünmez", async () => {
    const { guard, notifier, tickets, approvals } = build();
    const verdict = await bash(guard, "systemctl restart cloudflared");
    const token = notifier.messages[0].match(/confirm\/([\w.-]+)/)[1];
    approvals.reject(tickets.verify(token), {});

    assert.equal(approvals.consume(verdict.fingerprint, "admin_macbook_c1"), null);
    assert.deepEqual(approvals.pendingForSession("admin_macbook_c1"), []);
  });
});

// ══════════════════════════════════════════════════════════════════════
// 3 — İKİNCİ BİLDİRİM YOLU
// ══════════════════════════════════════════════════════════════════════

describe("ApprovalSpool — ikinci bildirim yolu", () => {
  it("her onay isteği için bir kayıt bırakır", async () => {
    const { guard, dir } = build();
    await bash(guard, "systemctl restart cloudflared");

    const entries = spoolEntries(dir);
    assert.equal(entries.length, 1);
    assert.equal(entries[0].kind, "approval_request");
    assert.equal(entries[0].tier, "CONFIRM");
    assert.match(entries[0].url, /\/confirm\//);
  });

  it("birincil yol çalışıyorsa telegram_sent=true (emergency-logs tekrar göndermez)", async () => {
    const { guard, dir } = build();
    await bash(guard, "systemctl restart cloudflared");
    assert.equal(spoolEntries(dir)[0].telegram_sent, true);
  });

  it("birincil yol sessizse telegram_sent=false (ikinci bot devreye girer)", async () => {
    const { guard, dir } = build({ notifierMode: "false" });
    await bash(guard, "systemctl restart cloudflared");
    assert.equal(spoolEntries(dir)[0].telegram_sent, false);
  });

  it("BLOCK'ta bırakılan bağlantı owner'in jetonudur (ajanınki değil)", async () => {
    const { guard, dir } = build({ notifierMode: "false" });
    const verdict = await bash(guard, "systemctl stop cloudflared");
    assert.ok(!spoolEntries(dir)[0].url.includes(verdict.callerToken));
  });

  it("dosya adı tahmin edilemez (ajan dizini listeleyemese de okuyamamalı)", async () => {
    const { guard, dir } = build();
    await bash(guard, "systemctl restart cloudflared");
    const [name] = readdirSync(join(dir, "spool"));
    assert.match(name, /^[0-9a-f]{32}\.json$/);
  });

  it("spool yazılamazsa karar DEĞİŞMEZ, yalnızca audit'e düşer", async () => {
    const { guard, dir } = build();
    // Yazılamaz bir yol: dizin yerine dosya.
    guard._spool = { write: () => { throw new Error("disk dolu"); } };
    const verdict = await bash(guard, "systemctl restart cloudflared");

    assert.equal(verdict.allow, false, "ikinci yolun arızası kararı etkilememeli");
    assert.ok(auditLines(dir).some((l) => l.event === "approval_spool_failed"));
  });
});

// ══════════════════════════════════════════════════════════════════════
// 3c + 5 — KUYRUK: SAĞLIK VE JETON MASKELEME
// ══════════════════════════════════════════════════════════════════════

describe("queue_mask — kuyruğa yazılan jeton", () => {
  it("/confirm/<jeton> maskelenir, geri kalan metin korunur", () => {
    const [out, n] = maskApprovalLinks("Onayla: https://cc-admin.example.com/confirm/abc.def123456789");
    assert.equal(n, 1);
    assert.match(out, /Onayla: https:\/\/cc-admin\.example\.com\/confirm\/<jeton-maskelendi>/);
  });

  it("approve/reject son ekli bağlantılarda da maskeler", () => {
    const [out] = maskApprovalLinks("https://x/confirm/abcdefghijklmnopqrst/approve");
    assert.match(out, /confirm\/<jeton-maskelendi>\/approve/);
  });

  it("jeton yoksa metne dokunmaz", () => {
    const [out, n] = maskApprovalLinks("normal bir bildirim");
    assert.equal(n, 0);
    assert.equal(out, "normal bir bildirim");
  });
});

describe("TelegramNotifier — kuyruk ve sağlık", () => {
  let dir;
  beforeEach(() => { dir = mkdtempSync(join(tmpdir(), "cc-admin-q-")); dirs.push(dir); });

  const notifier = (fetchImpl, now = () => 1_700_000_000_000) =>
    new TelegramNotifier({
      botToken: "123456:test-token-degeri-yeterince-uzun-olsun",
      chatId: "42",
      queuePath: join(dir, "notify_queue.jsonl"),
      fetchImpl,
      now,
    });

  it("gönderilemeyen mesaj kuyruğa JETONSUZ yazılır", async () => {
    const n = notifier(async () => { throw new Error("ağ yok"); });
    const sent = await n.send("Onayla: https://cc-admin.example.com/confirm/abc.def123456789");

    assert.equal(sent, false);
    const line = JSON.parse(readFileSync(join(dir, "notify_queue.jsonl"), "utf-8").trim());
    assert.ok(!line.text.includes("abc.def123456789"), "ham jeton diske yazılmamalı");
    assert.match(line.text, /<jeton-maskelendi>/);
    assert.ok(line.text.endsWith(QUEUE_MASK_NOTE), "neden çalışmayacağı açıklanmalı");
  });

  it("son başarılı gönderim zamanı kaydedilir (sessiz bozulma görünür olsun)", async () => {
    const ok = notifier(async () => ({ ok: true }));
    await ok.send("merhaba");

    const health = ok.health();
    assert.equal(health.queued, 0);
    assert.equal(health.last_success_at, "2023-11-14T22:13:20.000Z");
    assert.equal(health.last_error, "");
  });

  it("kuyruk boş olsa da son hata ve zamanı görünür", async () => {
    const bad = notifier(async () => ({ ok: false, status: 502 }));
    await bad.send("merhaba");

    const health = bad.health();
    assert.equal(health.queued, 1);
    assert.equal(health.last_success_at, null, "hiç başarılı gönderim yoksa null");
    assert.match(health.last_error, /502/);
  });
});

// ══════════════════════════════════════════════════════════════════════
// Yardımcılar
// ══════════════════════════════════════════════════════════════════════

describe("describeCall / headline", () => {
  it("sayfa için tam metni, mesaj için kısa özeti üretir", () => {
    const long = "x".repeat(3000);
    assert.equal(describeCall("Bash", { command: long }, 8000).length, 3000);
    assert.ok(describeCall("Bash", { command: long }).length <= 501, "varsayılan sınır 500");
    assert.ok(headline(long).length <= 161);
  });

  it("headline satır sonlarını boşluğa çevirir", () => {
    assert.equal(headline("a\n b\t c"), "a b c");
  });
});

describe("SessionContextStore", () => {
  it("servis yazar, hook okur", () => {
    const dir = mkdtempSync(join(tmpdir(), "cc-admin-ctx-"));
    dirs.push(dir);
    const store = new SessionContextStore({ dir });
    store.write({ sessionId: "admin_x_c1", clientId: "x", ip: "192.0.2.1", ray: "r" });
    assert.equal(store.read("admin_x_c1").client_id, "x");
    assert.equal(store.read("yok"), null);
  });

  it("oturum adı yol ayracı taşısa da dizin dışına yazmaz", () => {
    const dir = mkdtempSync(join(tmpdir(), "cc-admin-ctx-"));
    dirs.push(dir);
    const store = new SessionContextStore({ dir });
    store.write({ sessionId: "../../escape", clientId: "x" });
    assert.ok(!existsSync(join(dir, "..", "..", "escape.json")));
    assert.equal(readdirSync(dir).length, 1);
  });

  it("eski kayıtlar budanır", () => {
    const dir = mkdtempSync(join(tmpdir(), "cc-admin-ctx-"));
    dirs.push(dir);
    let clock = 1_000_000;
    const store = new SessionContextStore({ dir, now: () => clock });
    store.write({ sessionId: "eski", clientId: "x" });
    clock += 48 * 60 * 60 * 1000;
    assert.equal(store.purgeOlderThan(), 1);
    assert.equal(store.read("eski"), null);
  });
});
