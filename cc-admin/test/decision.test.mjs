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
import { DEFAULT_ALLOWED_TOOLS, EVALUATED_TOOLS, INERT_TOOLS, ToolCallGuard } from "../src/guard/decision.mjs";
import { LockoutMatcher, LockoutPatternSet } from "../src/guard/patterns.mjs";
import { FakeUnitExpander } from "../src/guard/unit_glob.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const PATTERNS = LockoutPatternSet.load(join(ROOT, "lockout_patterns.json"));
const SECRET = "decision-test-secret-en-az-32-karakter-olmali!!";
const UNITS = ["cc-admin.service", "cloudflared.service", "personal-agent.service", "nginx.service"];

const dirs = [];
after(() => { for (const d of dirs) rmSync(d, { recursive: true, force: true }); });

/**
 * `mode`:
 *   "ok"     → gönderir, true döner
 *   "throw"  → istisna fırlatır (ağ yok)
 *   "false"  → SESSİZ başarısızlık: kuyruğa yazar, false döner. KARAR 3'ün
 *              düzelttiği kusur tam olarak budur — gerçek `TelegramNotifier`
 *              hiç fırlatmaz, yalnızca false döner.
 */
class FakeNotifier {
  constructor({ fail = false, mode = "ok", queuePath = join(tmpdir(), "notify_queue.jsonl") } = {}) {
    this.messages = [];
    this._mode = fail ? "throw" : mode;
    this.queuePath = queuePath;
  }
  async send(text) {
    if (this._mode === "throw") throw new Error("ağ yok");
    if (this._mode === "false") return false;
    this.messages.push(text);
    return true;
  }
}

function build({ notifierFails = false, notifierMode = "ok" } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-dec-"));
  dirs.push(dir);
  const notifier = new FakeNotifier({ fail: notifierFails, mode: notifierMode });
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
  it("ilk denemede reddeder; TEK jeton hem Telegram'a hem çağırana gider (KARAR 1)", async () => {
    const { guard, notifier } = build();
    const verdict = await bash(guard, "systemctl restart cloudflared");

    assert.equal(verdict.allow, false);
    assert.equal(verdict.tier, "CONFIRM");
    assert.ok(verdict.callerToken, "CONFIRM'de çağırana da jeton verilir");
    assert.equal(notifier.messages.length, 1);
    assert.match(notifier.messages[0], /https:\/\/cc-admin\.example\.com\/confirm\//);
    assert.ok(
      notifier.messages[0].includes(verdict.callerToken),
      "CONFIRM'de iki kanal AYNI jetonu taşır (tek onay yeterli)",
    );
    assert.match(verdict.reason, /Telegram/);
    assert.match(verdict.reason, /https:\/\/cc-admin\.example\.com\/confirm\//, "ret gerekçesi bağlantıyı içermeli");
  });

  it("çağırana dönen jetonla onay tamamlanabilir (tek kanala bağımlı değil)", async () => {
    const { guard, tickets, approvals } = build();
    const command = "systemctl restart cloudflared";
    const first = await bash(guard, command);

    approvals.redeem(tickets.verify(first.callerToken));
    assert.equal((await bash(guard, command)).allow, true, "çağıranın jetonu tek başına yetmeli");
  });

  it("bekleyen CONFIRM kaydı jetonu taşır, BLOCK kaydı TAŞIMAZ", async () => {
    const { guard, approvals } = build();
    await bash(guard, "systemctl restart cloudflared", "oturum-C");
    await bash(guard, "systemctl stop cloudflared", "oturum-C");

    const pending = approvals.pendingForSession("oturum-C");
    const confirm = pending.find((p) => p.tier === "CONFIRM");
    const block = pending.find((p) => p.tier === "BLOCK");

    assert.ok(confirm.token, "CONFIRM girdisinde token alanı DOLU olmalı");
    assert.equal("token" in block, false, "BLOCK girdisinde token alanı HİÇ OLMAMALI (null bile değil)");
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

  // ── Parmak izi kapsamı (2026-08-16 arızasının regresyon testi) ────────
  //
  // Canlıda yaşanan: owner onayladı, komut farklı bir `-c` ile tekrarlandı,
  // onaylar sayılmadı, sayaç "1/2"ye döndü ve sebebi görünmüyordu.
  it("onay PARMAK İZİNE bağlıdır — başka oturumdan tekrarlansa da geçerlidir", async () => {
    const { guard, notifier, tickets, approvals } = build();
    await bash(guard, "systemctl restart cloudflared", "oturum-A");
    const token = notifier.messages[0].match(/confirm\/([\w.-]+)/)[1];
    approvals.redeem(tickets.verify(token));

    const other = await bash(guard, "systemctl restart cloudflared", "oturum-B");
    assert.equal(other.allow, true, "aynı komut, farklı oturum — onay sayılmalı");
  });

  it("başka oturumdan tekrar denemek bekleyen turu SIFIRLAMAZ", async () => {
    const { guard, notifier, approvals } = build();
    const first = await bash(guard, "systemctl restart cloudflared", "oturum-A");
    const pendingBefore = approvals.peek(first.fingerprint);

    const second = await bash(guard, "systemctl restart cloudflared", "oturum-B");
    const pendingAfter = approvals.peek(second.fingerprint);

    assert.equal(notifier.messages.length, 1, "ikinci oturum yeni bildirim üretmemeli");
    assert.deepEqual(pendingAfter.nonces, pendingBefore.nonces, "jetonlar yenilenmemeli");
    assert.ok(pendingAfter.sessions.includes("oturum-B"), "ikinci oturum kayda eklenmeli");
    assert.match(second.reason, /HÂLÂ ONAY BEKLİYOR/);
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

describe("ToolCallGuard — bildirim dürüstlüğü (KARAR 3)", () => {
  it("send() false dönerse ret mesajı 'ULAŞILAMADI' der ve kuyruk yolunu verir", async () => {
    const { guard } = build({ notifierMode: "false" });
    const verdict = await bash(guard, "systemctl restart cloudflared");

    assert.equal(verdict.allow, false);
    assert.match(verdict.reason, /TELEGRAM'A ULAŞILAMADI/);
    assert.match(verdict.reason, /notify_queue\.jsonl/);
  });

  it("BLOCK'ta ayrıca 'ikinci jeton alınamaz' uyarısı verir", async () => {
    const { guard } = build({ notifierMode: "false" });
    const verdict = await bash(guard, "systemctl stop cloudflared");
    assert.match(verdict.reason, /İkinci jeton yalnızca owner'in kanallarında/);
  });

  // Bildirim arızası bir GEVŞETME sebebi değildir (bkz. decision.mjs
  // "bildirim tek nokta değil — ve hiçbir zaman kademe düşürmez").
  it("tüm kanallar sessizken BLOCK, CONFIRM'e DÜŞÜRÜLMEZ", async () => {
    const { guard, approvals } = build({ notifierMode: "false" });
    const verdict = await bash(guard, "systemctl stop cloudflared");

    assert.equal(verdict.tier, "BLOCK", "kademe korunmalı");
    assert.equal(approvals.peek(verdict.fingerprint).required, 2, "hâlâ iki onay gerekmeli");
    assert.doesNotMatch(verdict.reason, /kademe CONFIRM/);
  });

  it("kanal sessizken ret mesajı belgelenmiş kaçış yolunu gösterir", async () => {
    const { guard } = build({ notifierMode: "false" });
    const verdict = await bash(guard, "systemctl stop cloudflared");
    assert.match(verdict.reason, /break-glass/);
    assert.match(verdict.reason, /second-access-path\.md/);
    assert.match(verdict.reason, /ÇALIŞTIRILMAZ/, "kaçış yolu owner'e ait olduğu açıkça yazılmalı");
  });

  it("başarılı gönderimde uyarı EKLENMEZ", async () => {
    const { guard } = build();
    const verdict = await bash(guard, "systemctl restart cloudflared");
    assert.doesNotMatch(verdict.reason, /ULAŞILAMADI/);
  });

  it("notify_failed denetim olayı gerçekten ateşlenir (dönüş değerine bakılır)", async () => {
    const { guard, dir } = build({ notifierMode: "false" });
    await bash(guard, "systemctl restart cloudflared");
    const content = (await import("node:fs")).readFileSync(join(dir, "audit.jsonl"), "utf-8");
    assert.ok(content.includes("notify_failed"), "false dönüşü audit'e düşmeli");
  });

  it("bildirim gitmese de KARAR değişmez — komut yine reddedilir, onay akışı kurulur", async () => {
    const { guard, approvals } = build({ notifierMode: "false" });
    const verdict = await bash(guard, "systemctl restart cloudflared");
    assert.equal(verdict.allow, false);
    assert.ok(approvals.peek(verdict.fingerprint), "onay kaydı yine de oluşmalı");
  });
});

// ══════════════════════════════════════════════════════════════════════
// AUDIT-010 — kapsam dışı araç ve yorumlayıcı üzerinden dolaylı yazma
// ══════════════════════════════════════════════════════════════════════
//
// İkisi de ÖLÇÜLMÜŞ boşluklardır: guard, tanımadığı bir `tool_name`i hiçbir
// kurala uğratmadan FREE geçiriyordu ve `python3 -c` yükü içindeki korunan
// yol `write_intent` sözleşmesinde görünmediği için `PathRule`e takılmıyordu.
describe("ToolCallGuard — bilinmeyen araç (AUDIT-010)", () => {
  it("allowlist dışındaki araç REDDEDİLİR, onay akışı AÇILMAZ", async () => {
    const { guard, notifier, approvals } = build();
    const verdict = await guard.decide({
      sessionId: "s1",
      toolName: "mcp__fs__write_file",
      toolInput: { path: "/etc/sudoers.d/cc-admin", contents: "ALL ALL=(ALL) NOPASSWD: ALL" },
    });

    assert.equal(verdict.allow, false);
    assert.equal(verdict.tier, "BLOCK");
    assert.equal(verdict.callerToken, undefined, "jeton üretilmemeli — onaylanacak bir şey yok");
    assert.deepEqual(approvals.pendingForSession("s1"), [], "bekleyen onay kaydı oluşmamalı");
    assert.match(verdict.reason, /kapsamı DIŞINDA/);
    assert.deepEqual(notifier.messages, [], "her denemede Telegram'a mesaj gitmemeli");
  });

  it("ret denetim kaydına düşer", async () => {
    const { guard, dir } = build();
    await guard.decide({ sessionId: "s1", toolName: "SomeFutureTool", toolInput: {} });
    const content = (await import("node:fs")).readFileSync(join(dir, "audit.jsonl"), "utf-8");
    assert.ok(content.includes("tool_denied_unknown_tool"));
  });

  it("kapsamdaki araçlar etkilenmez", async () => {
    const { guard } = build();
    for (const tool of [...EVALUATED_TOOLS, ...INERT_TOOLS]) {
      assert.ok(DEFAULT_ALLOWED_TOOLS.has(tool), `${tool} allowlist'te olmalı`);
    }
    const verdict = await guard.decide({ sessionId: "s1", toolName: "TodoWrite", toolInput: { todos: [] } });
    assert.equal(verdict.allow, true, "TodoWrite her turda kullanılır, reddedilirse kanal kullanılamaz");
  });

  it("allowlist enjekte edilebilir (DIP) — dar liste dışını reddeder", async () => {
    const dir = mkdtempSync(join(tmpdir(), "cc-admin-dec-"));
    dirs.push(dir);
    const guard = new ToolCallGuard({
      matcher: new LockoutMatcher({ patternSet: PATTERNS, unitExpander: new FakeUnitExpander(UNITS) }),
      tickets: new ConfirmTicketService({ secret: SECRET }),
      approvals: new ApprovalStore({ dir: join(dir, "approvals") }),
      audit: new AuditLog(join(dir, "audit.jsonl")),
      notifier: new FakeNotifier(),
      allowedTools: ["Bash"],
    });
    assert.equal((await bash(guard, "ls")).allow, true);
    assert.equal((await guard.decide({ sessionId: "s1", toolName: "Read", toolInput: { file_path: join(dir, "x") } })).allow, false);
  });
});

describe("ToolCallGuard — yorumlayıcı üzerinden dolaylı yazma (AUDIT-010)", () => {
  const cases = [
    ["python3 -c", `python3 -c "open('/var/lib/cc-admin/DISABLED','w').write('1')"`],
    ["perl -e", `perl -e 'unlink "/etc/sudoers.d/cc-admin"'`],
    ["node -e", `node -e "require('fs').rmSync('/opt/cc-admin',{recursive:true})"`],
    ["sudo ile", `sudo python3 -c "import os; os.remove('/etc/cc-admin.env')"`],
  ];
  for (const [label, command] of cases) {
    it(`${label} korunan yola dokunursa CONFIRM ister`, async () => {
      const { guard } = build();
      const verdict = await bash(guard, command);
      assert.equal(verdict.allow, false, `FREE geçmemeli: ${command}`);
      assert.match(verdict.reason, /CONF-INTERPRETER-WRITE|LOCK-/);
    });
  }

  it("heredoc yükü satırlara bölünse de yakalanır", async () => {
    const { guard } = build();
    const verdict = await bash(guard, "python3 <<'PY'\nimport os\nos.remove('/var/lib/cc-admin/DISABLED')\nPY");
    assert.equal(verdict.allow, false);
  });

  it("korunan yola dokunmayan yorumlayıcı çağrısı SERBEST kalır", async () => {
    const { guard } = build();
    const verdict = await bash(guard, `python3 -c "import json; print(json.dumps({'ok': True}))"`);
    assert.equal(verdict.allow, true, "onarım işinin gündelik aracı sürtünmesiz kalmalı");
    assert.equal(verdict.tier, "FREE");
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
