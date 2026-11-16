/**
 * Kapı onay akışının birim davranışı — onay servisi, break-glass, boştalık.
 *
 * Buradaki testlerin çoğu bir GÜVENLİK İDDİASINI kanıtlar, bir özelliği
 * değil: onayın tek kullanımlık olması, eski butonun yeni isteği
 * onaylayamaması, boştalık sayacının çalışan işi kesmemesi, break-glass'ın
 * hash olmadan asla geçmemesi.
 */

import { describe, it, beforeEach } from "node:test";
import assert from "node:assert/strict";

import { GateApprovalService, parseCallbackData } from "../src/gate/approval.mjs";
import { BreakGlassVerifier, generateBreakGlass, hashBreakGlass, MIN_CODE_LENGTH } from "../src/gate/break_glass.mjs";
import { ActivityTracker } from "../src/gate/activity.mjs";
import { IdleCloser } from "../src/gate/idle_closer.mjs";

// ══════════════════════════════════════════════════════════════════════
// Yardımcılar
// ══════════════════════════════════════════════════════════════════════

class FakeNotifier {
  constructor() { this.messages = []; this.keyboards = []; this.answers = []; this.keyboardWorks = true; }
  async send(text) { this.messages.push(text); return true; }
  async sendKeyboard(text, keyboard) {
    if (!this.keyboardWorks) return false;
    this.keyboards.push({ text, keyboard });
    return true;
  }
  async answerCallback(id, text) { this.answers.push({ id, text }); return true; }
  queueLength() { return 0; }
}

class FakeAudit {
  constructor() { this.events = []; }
  write(event, fields) { this.events.push({ event, fields }); }
  has(event) { return this.events.some((e) => e.event === event); }
}

/** Elle ilerletilebilen saat — gerçek zaman beklemek yok. */
function clock(start = 1_000_000) {
  let t = start;
  return { now: () => t, advance: (ms) => { t += ms; }, set: (v) => { t = v; } };
}

function makeService({ required = true, windowSeconds = 120, notifier, audit, now } = {}) {
  let counter = 0;
  return new GateApprovalService({
    required, windowSeconds, notifier, audit, now,
    idGen: () => `id${++counter}`,
  });
}

// ══════════════════════════════════════════════════════════════════════
// GateApprovalService
// ══════════════════════════════════════════════════════════════════════

describe("GateApprovalService — akış AÇIK", () => {
  let notifier; let audit; let clk; let svc;

  beforeEach(() => {
    notifier = new FakeNotifier();
    audit = new FakeAudit();
    clk = clock();
    svc = makeService({ notifier, audit, now: clk.now });
  });

  it("istek owner'e KİM/NEREDEN/NE yazan butonlu bir soru gönderir", async () => {
    const req = await svc.request({ clientId: "rcc-macbook", ip: "203.0.113.7", ray: "8abc", reason: "cloudflared düştü" });

    assert.equal(req.asked, true);
    assert.equal(req.expiresIn, 120);
    assert.equal(notifier.keyboards.length, 1);

    const { text, keyboard } = notifier.keyboards[0];
    assert.match(text, /rcc-macbook/, "KİM yazmalı");
    assert.match(text, /203\.0\.113\.7/, "NEREDEN yazmalı");
    assert.match(text, /8abc/, "CF-Ray yazmalı");
    assert.match(text, /cloudflared düştü/, "NE yazmalı — kör onay onay değildir");

    const buttons = keyboard[0].map((b) => b.callback_data);
    assert.deepEqual(buttons, [`ga:${req.id}:y`, `ga:${req.id}:n`]);
    // Telegram callback_data 64 bayt sınırı.
    for (const data of buttons) assert.ok(Buffer.byteLength(data) <= 64);
  });

  it("onaylanmadan /gate/open yetkisi YOK", async () => {
    await svc.request({ clientId: "c" });
    assert.deepEqual(svc.consume(), { ok: false, error: "approval_required" });
    assert.equal(svc.isPending(), true);
  });

  it("onaydan sonra tek kullanımlık: ikinci consume başarısız", async () => {
    const req = await svc.request({ clientId: "c" });
    assert.equal(svc.approve(req.id).ok, true);

    const first = svc.consume();
    assert.equal(first.ok, true);
    assert.deepEqual(svc.consume(), { ok: false, error: "approval_required" },
      "bir onay yalnızca BİR açılış hakkı verir");
  });

  it("cevap penceresi dolarsa istek düşer", async () => {
    const req = await svc.request({ clientId: "c" });
    clk.advance(121_000);

    assert.equal(svc.isPending(), false);
    assert.deepEqual(svc.approve(req.id), { ok: false, error: "no_pending_request" });
    assert.ok(audit.has("gate_approval_expired"));
  });

  it("onaydan SONRA ayrı bir kullanım penceresi açılır", async () => {
    const req = await svc.request({ clientId: "c" });
    clk.advance(119_000);                       // cevap penceresinin son saniyesi
    assert.equal(svc.approve(req.id).ok, true);

    clk.advance(60_000);                        // ilk pencere dolmuş olurdu
    assert.equal(svc.consume().ok, true, "119. saniyede verilen onay 1 saniyede kullanılamazdı");
  });

  it("kullanım penceresi de sonsuz değil", async () => {
    const req = await svc.request({ clientId: "c" });
    svc.approve(req.id);
    clk.advance(121_000);
    assert.deepEqual(svc.consume(), { ok: false, error: "approval_required" });
  });

  it("ESKİ butona basmak YENİ isteği onaylamaz", async () => {
    const first = await svc.request({ clientId: "c", reason: "birinci" });
    const second = await svc.request({ clientId: "c", reason: "ikinci" });
    assert.notEqual(first.id, second.id);

    assert.deepEqual(svc.approve(first.id), { ok: false, error: "stale_request" },
      "düşmüş bir bildirimdeki buton, aradan gelen isteği onaylamamalı");
    assert.equal(svc.consume().ok, false);

    assert.equal(svc.approve(second.id).ok, true);
  });

  it("HAYIR isteği düşürür; sonradan onaylanamaz", async () => {
    const req = await svc.request({ clientId: "c" });
    assert.equal(svc.deny(req.id).ok, true);
    assert.equal(svc.isPending(), false);
    assert.deepEqual(svc.approve(req.id), { ok: false, error: "no_pending_request" });
    assert.deepEqual(svc.consume(), { ok: false, error: "approval_required" });
  });

  it("clear() bekleyen onayı düşürür — kapanan kapının onayı taşınmaz", async () => {
    const req = await svc.request({ clientId: "c" });
    svc.approve(req.id);
    svc.clear();
    assert.deepEqual(svc.consume(), { ok: false, error: "approval_required" });
  });

  it("buton gönderilemezse metin komutu yolunu salık veren yedek mesaj gider", async () => {
    notifier.keyboardWorks = false;
    const req = await svc.request({ clientId: "c" });

    assert.equal(notifier.messages.length, 1);
    assert.match(notifier.messages[0], new RegExp(`/gate-approve ${req.id}`),
      "onay tek bir arayüze bağlı kalmamalı");
  });
});

describe("GateApprovalService — akış KAPALI (varsayılan)", () => {
  it("soru sorulmaz ve kapı bugünkü gibi açılır", async () => {
    const notifier = new FakeNotifier();
    const svc = makeService({ required: false, notifier });

    const req = await svc.request({ clientId: "c" });
    assert.equal(req.asked, false);
    assert.equal(notifier.keyboards.length, 0, "akış kapalıyken owner'in telefonu çalmamalı");
    assert.equal(notifier.messages.length, 0);

    assert.equal(svc.consume().ok, true);
    assert.equal(svc.consume().ok, true, "kapalı akışta consume tüketmez, hep serbesttir");
    assert.equal(svc.isPending(), false);
  });
});

describe("parseCallbackData", () => {
  it("geçerli veriyi çözer", () => {
    assert.deepEqual(parseCallbackData("ga:1a2b:y"), { id: "1a2b", approve: true });
    assert.deepEqual(parseCallbackData("ga:1a2b:n"), { id: "1a2b", approve: false });
  });

  it("tanınmayan/bozuk veriye GÜVENMEZ", () => {
    for (const bad of ["", null, "ga:1a2b", "xx:1a2b:y", "ga:1a2b:z", "ga::y", "ga:zzz!:y", "ga:1:y:extra"]) {
      assert.equal(parseCallbackData(bad), null, `reddedilmeli: ${bad}`);
    }
  });
});

// ══════════════════════════════════════════════════════════════════════
// BreakGlassVerifier
// ══════════════════════════════════════════════════════════════════════

describe("BreakGlassVerifier", () => {
  it("üretilen kod kendi hash'ini doğrular", () => {
    const { code, hash } = generateBreakGlass();
    assert.ok(code.length >= MIN_CODE_LENGTH, "kod kaba kuvvete dayanacak kadar uzun olmalı");

    const verifier = new BreakGlassVerifier({ hash });
    assert.equal(verifier.enabled, true);
    assert.equal(verifier.verify(code), true);
  });

  it("yanlış kod geçmez", () => {
    const { code, hash } = generateBreakGlass();
    const verifier = new BreakGlassVerifier({ hash });
    assert.equal(verifier.verify(`${code}x`), false);
    assert.equal(verifier.verify(generateBreakGlass().code), false);
  });

  it("hash YAPILANDIRILMAMIŞSA hiçbir kod geçmez (fail-closed)", () => {
    const verifier = new BreakGlassVerifier({ hash: "" });
    assert.equal(verifier.enabled, false);
    assert.equal(verifier.verify("herhangi-bir-sey-uzun-uzun-uzun-uzun"), false);
    assert.equal(verifier.verify(""), false);
  });

  it("bozuk hash biçimi sessizce 'açık' anlamına GELMEZ", () => {
    for (const bad of ["duz-metin-parola", "scrypt$abc", "bcrypt$1$2$3$aa$bb", "scrypt$16384$8$1$zz$yy"]) {
      const verifier = new BreakGlassVerifier({ hash: bad });
      assert.equal(verifier.enabled, false, `reddedilmeli: ${bad}`);
      assert.equal(verifier.verify("herhangi-bir-sey-uzun-uzun-uzun-uzun"), false);
      assert.ok(verifier.configError, "sebep başlangıç uyarısında görünmeli");
    }
  });

  it("kısa kod scrypt ÇALIŞTIRMADAN reddedilir (ucuz DoS kapatılır)", () => {
    const { hash } = generateBreakGlass();
    const verifier = new BreakGlassVerifier({ hash });
    const started = process.hrtime.bigint();
    assert.equal(verifier.verify("kisa"), false);
    const elapsedMs = Number(process.hrtime.bigint() - started) / 1e6;
    assert.ok(elapsedMs < 20, `uzunluk kontrolü hash'ten önce olmalı (geçen: ${elapsedMs.toFixed(1)} ms)`);
  });

  it("hash düz metin kodu İÇERMEZ", () => {
    const { code, hash } = generateBreakGlass();
    assert.ok(!hash.includes(code), "env'de düz metin kod bulunmamalı");
  });

  it("aynı kod farklı tuzla farklı hash üretir", () => {
    assert.notEqual(hashBreakGlass("a".repeat(40)), hashBreakGlass("a".repeat(40)));
  });
});

// ══════════════════════════════════════════════════════════════════════
// IdleCloser
// ══════════════════════════════════════════════════════════════════════

/** Bellek içi kapı taklidi — dosya sistemine dokunmadan durum makinesi. */
class FakeGate {
  constructor() { this.open = true; this.closes = []; }
  state() { return { open: this.open, hard: false, since: 0, reason: "" }; }
  async close(opts) { this.open = false; this.closes.push(opts); return { open: false, changed: true }; }
}

describe("IdleCloser", () => {
  let gate; let clk; let activity; let audit;

  beforeEach(() => {
    gate = new FakeGate();
    clk = clock();
    activity = new ActivityTracker({ now: clk.now });
    audit = new FakeAudit();
  });

  const make = (over = {}) => new IdleCloser({
    gate, activity, enabled: true, idleSeconds: 1800, audit, now: clk.now, ...over,
  });

  it("boştalık dolmadan KAPATMAZ", async () => {
    const closer = make();
    clk.advance(1799_000);
    assert.equal(await closer.tick(), false);
    assert.equal(gate.open, true);
  });

  it("boştalık dolunca SOFT kapatır — çalışan işi öldürmez", async () => {
    const closer = make();
    clk.advance(1801_000);

    assert.equal(await closer.tick(), true);
    assert.equal(gate.open, false);
    assert.equal(gate.closes[0].hard, false, "zaman aşımı kapanışı ASLA hard olmamalı");
    assert.equal(gate.closes[0].via, "idle");
    assert.ok(audit.has("gate_idle_closed"));
  });

  it("etkinlik sayacı sıfırlar — 30 dakikalık oturum ortasında kapanmaz", async () => {
    const closer = make();
    // 25 dakikada bir istek gelen, toplam 100 dakikalık bir onarım oturumu.
    for (let i = 0; i < 4; i++) {
      clk.advance(1500_000);
      assert.equal(await closer.tick(), false, "iş sürerken kapanmamalı");
      activity.touch();
    }
    assert.equal(gate.open, true);

    clk.advance(1801_000);                       // iş bitti, kimse dokunmuyor
    assert.equal(await closer.tick(), true);
  });

  it("ÇALIŞAN JOB varken kapanmaz (yeni istek gelmese bile)", async () => {
    let busy = true;
    const closer = make({ busy: () => busy });
    clk.advance(7200_000);                       // 2 saatlik tek bir /chat

    assert.equal(await closer.tick(), false, "uzun süren tek job da kullanımdır");
    assert.equal(closer.secondsRemaining(), 1800, "sayaç başa dönmüş görünmeli");

    busy = false;
    assert.equal(await closer.tick(), true, "iş bitince kapanmalı");
  });

  it("kapanışta bekleyen onay düşürülür", async () => {
    let cleared = 0;
    const closer = make({ onClose: () => { cleared++; } });
    clk.advance(1801_000);
    await closer.tick();
    assert.equal(cleared, 1);
  });

  it("kapalı kapı yeniden kapatılmaz", async () => {
    const closer = make();
    gate.open = false;
    clk.advance(9999_000);
    assert.equal(await closer.tick(), false);
    assert.equal(gate.closes.length, 0);
  });

  it("KAPALI yapılandırmada hiç çalışmaz (bugünkü davranış korunur)", async () => {
    const closer = make({ enabled: false });
    clk.advance(999999_000);
    assert.equal(closer.enabled, false);
    assert.equal(await closer.tick(), false);
    assert.equal(closer.secondsRemaining(), null);
    assert.equal(closer.start(), false);
  });

  it("secondsRemaining: kapı kapalıyken null, açıkken geri sayar", async () => {
    const closer = make();
    assert.equal(closer.secondsRemaining(), 1800);
    clk.advance(600_000);
    assert.equal(closer.secondsRemaining(), 1200);

    gate.open = false;
    assert.equal(closer.secondsRemaining(), null);
  });

  it("kapatma hatası döngüyü öldürmez", async () => {
    gate.close = async () => { throw new Error("disk dolu"); };
    const closer = make();
    clk.advance(1801_000);
    assert.equal(await closer.tick(), false);
    assert.ok(audit.has("gate_idle_close_failed"));
  });
});

describe("ActivityTracker", () => {
  it("touch sonrası boştalık sıfırlanır", () => {
    const clk = clock();
    const activity = new ActivityTracker({ now: clk.now });
    clk.advance(5000);
    assert.equal(activity.idleMs(), 5000);
    activity.touch();
    assert.equal(activity.idleMs(), 0);
  });
});

describe("GateApprovalService — onay kimliği (Sonar S2245)", () => {
  it("varsayılan kimlik CSPRNG'den gelir: Math.random sabitlense de iki istek ayrı kimlik alır", async () => {
    const original = Math.random;
    Math.random = () => 0.5;
    try {
      const svc = new GateApprovalService({ required: true });
      const first = await svc.request({ clientId: "a" });
      const second = await svc.request({ clientId: "b" });
      assert.match(first.id, /^[0-9a-f]{8}$/);
      assert.match(second.id, /^[0-9a-f]{8}$/);
      assert.notEqual(first.id, second.id);
    } finally {
      Math.random = original;
    }
  });
});
