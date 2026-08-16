/**
 * GateService testleri — kapının durum makinesi.
 *
 * Kritik davranışlar (owner'in KARAR 2 şartları):
 *   • hard kilit API ile AÇILAMAZ, Telegram ile açılır
 *   • API kilidi sertleştirebilir, İNDİREMEZ
 *   • durum diskte — servis yeniden başlatması kapıyı sessizce açmaz
 *   • soft close çalışan job'ı kesmez, hard close keser
 *   • elle konmuş boş bayrak = hard (fail-safe)
 */

import { describe, it, beforeEach, after } from "node:test";
import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { AuditLog } from "../src/audit/audit_log.mjs";
import { GateError, GateService } from "../src/gate/gate_service.mjs";

const dirs = [];
after(() => { for (const d of dirs) rmSync(d, { recursive: true, force: true }); });

class FakeNotifier {
  constructor() { this.messages = []; }
  async send(text) { this.messages.push(text); return true; }
  queueLength() { return 0; }
}

class FakeCanceller {
  constructor() { this.calls = 0; }
  cancelAll() { this.calls++; return 2; }
}

function build() {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-gate-"));
  dirs.push(dir);
  const flagPath = join(dir, "DISABLED");
  const notifier = new FakeNotifier();
  const canceller = new FakeCanceller();
  const gate = new GateService({
    flagPath,
    audit: new AuditLog(join(dir, "audit.jsonl")),
    notifier,
    canceller,
  });
  return { gate, notifier, canceller, flagPath, dir };
}

describe("GateService — varsayılan durum", () => {
  it("bayrak dosyası yoksa kapı açıktır", () => {
    const { gate } = build();
    const state = gate.state();
    assert.equal(state.open, true);
    assert.equal(state.hard, false);
    assert.ok(state.since > 0);
  });
});

describe("GateService — soft close", () => {
  it("kapatır, sebebi saklar, çalışan job'ı KESMEZ", async () => {
    const { gate, canceller } = build();
    const state = await gate.close({ reason: "bakım", via: "api", actor: "rcc" });

    assert.equal(state.open, false);
    assert.equal(state.hard, false);
    assert.equal(state.reason, "bakım");
    assert.equal(canceller.calls, 0, "soft close uçuştaki işi kesmemeli");
  });

  it("API ile geri açılır", async () => {
    const { gate } = build();
    await gate.close({ via: "api" });
    const state = await gate.open({ via: "api" });
    assert.equal(state.open, true);
  });

  it("aynı durumu tekrar yazmaz (changed:false)", async () => {
    const { gate } = build();
    await gate.close({ via: "api" });
    const again = await gate.close({ via: "api" });
    assert.equal(again.changed, false);
  });
});

describe("GateService — hard close (panik)", () => {
  it("çalışan job'ları İPTAL EDER", async () => {
    const { gate, canceller } = build();
    await gate.close({ hard: true, reason: "credential sızdı", via: "api" });
    assert.equal(canceller.calls, 1);
  });

  it("API ile AÇILAMAZ — GateError('hard_locked')", async () => {
    const { gate } = build();
    await gate.close({ hard: true, via: "api" });

    await assert.rejects(
      () => gate.open({ via: "api" }),
      (err) => err instanceof GateError && err.code === "hard_locked",
    );
    assert.equal(gate.state().open, false, "başarısız açma denemesi durumu bozmamalı");
  });

  it("Telegram (force) ile AÇILIR", async () => {
    const { gate } = build();
    await gate.close({ hard: true, via: "api" });
    const state = await gate.open({ via: "telegram", force: true });
    assert.equal(state.open, true);
    assert.equal(state.hard, false);
  });

  it("bayrak dosyası elle silinerek de açılır", async () => {
    const { gate, flagPath } = build();
    await gate.close({ hard: true, via: "api" });
    rmSync(flagPath, { force: true });
    assert.equal(gate.state().open, true);
  });
});

describe("GateService — API yalnızca sertleştirebilir", () => {
  it("hard kilitliyken API'nin {hard:false} kapatması kilidi İNDİRMEZ", async () => {
    const { gate } = build();
    await gate.close({ hard: true, via: "api" });

    const state = await gate.close({ hard: false, via: "api" });
    assert.equal(state.hard, true, "sızan credential iki adımda panik kilidini aşamamalı");

    await assert.rejects(() => gate.open({ via: "api" }), (err) => err.code === "hard_locked");
  });

  it("soft → hard yükseltmesi API ile yapılabilir", async () => {
    const { gate } = build();
    await gate.close({ via: "api" });
    const state = await gate.close({ hard: true, via: "api" });
    assert.equal(state.hard, true);
  });

  it("Telegram hard → soft indirebilir", async () => {
    const { gate } = build();
    await gate.close({ hard: true, via: "api" });
    const state = await gate.close({ hard: false, via: "telegram" });
    assert.equal(state.hard, false);
    assert.equal((await gate.open({ via: "api" })).open, true, "indirildikten sonra API açabilmeli");
  });
});

describe("GateService — kalıcılık", () => {
  it("durum diskte tutulur: yeni süreç kapalı görür (restart'tan sağ çıkar)", async () => {
    const { gate, flagPath, dir } = build();
    await gate.close({ hard: true, reason: "panik", via: "api" });

    // "Yeniden başlatma" = aynı dosyayı okuyan YENİ bir örnek.
    const reborn = new GateService({ flagPath, audit: new AuditLog(join(dir, "audit2.jsonl")) });
    const state = reborn.state();
    assert.equal(state.open, false, "kapalı servis kapalı açılmalı");
    assert.equal(state.hard, true, "hard bilgisi de korunmalı");
    assert.equal(state.reason, "panik");
  });

  it("bayrak dosyası JSON durum taşır ama VARLIĞI yeterlidir", async () => {
    const { gate, flagPath } = build();
    await gate.close({ hard: false, reason: "x", via: "api" });
    assert.ok(existsSync(flagPath));
    assert.equal(JSON.parse(readFileSync(flagPath, "utf-8")).hard, false);
  });

  it("elle konmuş BOŞ bayrak hard sayılır (fail-safe)", () => {
    const { gate, flagPath } = build();
    writeFileSync(flagPath, "");
    const state = gate.state();
    assert.equal(state.open, false);
    assert.equal(state.hard, true, "touch DISABLED panik hareketidir, API ile açılmamalı");
  });

  it("bozuk JSON da hard sayılır", () => {
    const { gate, flagPath } = build();
    writeFileSync(flagPath, "{bozuk");
    assert.equal(gate.state().hard, true);
  });
});

describe("GateService — bildirim ve denetim", () => {
  it("her geçiş Telegram'a ve audit'e yazılır", async () => {
    const { gate, notifier, dir } = build();
    await gate.close({ hard: true, reason: "sızıntı", via: "api", actor: "rcc-macbook" });
    await gate.open({ via: "telegram", force: true });

    assert.equal(notifier.messages.length, 2);
    assert.match(notifier.messages[0], /KAPATILDI/);
    assert.match(notifier.messages[0], /sızıntı/);
    assert.match(notifier.messages[1], /AÇILDI/);

    const audit = readFileSync(join(dir, "audit.jsonl"), "utf-8");
    assert.ok(audit.includes("gate_closed"));
    assert.ok(audit.includes("gate_opened"));
  });

  it("bildirim gönderilemese bile geçiş GERÇEKLEŞİR", async () => {
    const { gate, flagPath, dir } = build();
    const broken = new GateService({
      flagPath,
      audit: new AuditLog(join(dir, "audit3.jsonl")),
      notifier: { async send() { throw new Error("ağ yok"); } },
    });
    await broken.close({ via: "api" });
    assert.equal(broken.state().open, false, "bildirim hatası kapatmayı iptal etmemeli");
  });
});
