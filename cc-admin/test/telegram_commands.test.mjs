/**
 * Telegram komut dinleyicisi testleri — kapının ikinci kolu.
 *
 * En kritik iddia: **hard kilidi yalnızca bu yol açabilir.** API 409 dönerken
 * `/gate-open` mesajı kapıyı açmalı; aksi hâlde panik kilidi kurulduğunda
 * makineye fiziksel erişim tek çıkış olurdu — bu kanalın var oluş sebebine
 * aykırı.
 *
 * İkinci iddia: yetkisiz gönderene YANIT YOK (varlık sızdırmama).
 */

import { describe, it, beforeEach, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { AuditLog } from "../src/audit/audit_log.mjs";
import { GateService } from "../src/gate/gate_service.mjs";
import { TelegramCommandPoller } from "../src/notify/telegram_commands.mjs";

const CHAT_ID = "4000000004";
const dirs = [];
after(() => { for (const d of dirs) rmSync(d, { recursive: true, force: true }); });

class FakeNotifier {
  constructor() { this.messages = []; }
  async send(text) { this.messages.push(text); return true; }
  queueLength() { return 3; }
}

/**
 * `getUpdates` yanıtlarını sırayla döndüren sahte fetch.
 *
 * Her çağrıda GERÇEK bir zamanlayıcıyla bekler: gerçek long-poll gibi olay
 * döngüsüne nefes aldırır. Yalnızca mikro-görevle dönseydi `#loop` sonsuz
 * mikro-görev zinciri kurar ve testin kendi `setImmediate`i hiç çalışmazdı.
 */
function fakeFetch(batches) {
  const calls = [];
  const impl = async (url) => {
    calls.push(url);
    await new Promise((r) => setTimeout(r, 1));
    const batch = batches.shift() ?? [];
    if (batch instanceof Error) throw batch;
    return { ok: true, async json() { return { ok: true, result: batch }; } };
  };
  impl.calls = calls;
  return impl;
}

const message = (text, updateId = 1, chatId = CHAT_ID) =>
  ({ update_id: updateId, message: { chat: { id: chatId }, text } });

function build(batches = []) {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-tg-"));
  dirs.push(dir);
  const notifier = new FakeNotifier();
  const audit = new AuditLog(join(dir, "audit.jsonl"));
  const gate = new GateService({ flagPath: join(dir, "DISABLED"), audit, notifier: new FakeNotifier() });
  const fetchImpl = fakeFetch(batches);
  const poller = new TelegramCommandPoller({
    botToken: "bot-token",
    chatId: CHAT_ID,
    gate,
    audit,
    notifier,
    offsetPath: join(dir, "telegram_offset.json"),
    fetchImpl,
    sleepImpl: async () => {},
  });
  return { poller, gate, notifier, fetchImpl, dir };
}

describe("TelegramCommandPoller — yetkilendirme", () => {
  it("başka chat_id'den gelen komut SESSİZCE yok sayılır", async () => {
    const { poller, gate, notifier } = build([[message("/gate-close", 1, "999999")]]);
    const result = await poller.pollOnce();

    assert.equal(result.handled, 0);
    assert.equal(gate.state().open, true, "yetkisiz komut kapıya dokunmamalı");
    assert.deepEqual(notifier.messages, [], "yetkisiz gönderene 'yetkisiz' bile denmemeli");
  });

  it("tanınmayan komuta yanıt verilmez", async () => {
    const { poller, notifier } = build([[message("/baska-komut")]]);
    const result = await poller.pollOnce();
    assert.equal(result.handled, 0);
    assert.deepEqual(notifier.messages, []);
  });

  it("düz metin mesajlar yok sayılır", async () => {
    const { poller } = build([[message("merhaba")]]);
    assert.equal((await poller.pollOnce()).handled, 0);
  });
});

describe("TelegramCommandPoller — /gate-open", () => {
  it("HARD kilidi AÇAR (API'nin yapamadığı tek şey)", async () => {
    const { poller, gate, notifier } = build([[message("/gate-open")]]);
    await gate.close({ hard: true, reason: "panik", via: "api" });
    assert.equal(gate.state().open, false);

    const result = await poller.pollOnce();
    assert.equal(result.handled, 1);
    assert.equal(gate.state().open, true, "Telegram hard kilidi açabilmeli");
    assert.match(notifier.messages.at(-1), /AÇILDI/);
  });

  it("zaten açıkken durumu bildirir, hata vermez", async () => {
    const { poller, notifier } = build([[message("/gate-open")]]);
    await poller.pollOnce();
    assert.match(notifier.messages.at(-1), /zaten açıktı/);
  });

  it("bot adı ekiyle de çalışır (/gate-open@ccadminbot)", async () => {
    const { poller, gate } = build([[message("/gate-open@ccadminbot")]]);
    await gate.close({ hard: true, via: "api" });
    await poller.pollOnce();
    assert.equal(gate.state().open, true);
  });
});

describe("TelegramCommandPoller — /gate-close", () => {
  it("argümansız → soft", async () => {
    const { poller, gate } = build([[message("/gate-close")]]);
    await poller.pollOnce();
    const state = gate.state();
    assert.equal(state.open, false);
    assert.equal(state.hard, false);
  });

  it("'hard' argümanıyla → panik kilidi + sebep", async () => {
    const { poller, gate, notifier } = build([[message("/gate-close hard telefon çalındı")]]);
    await poller.pollOnce();

    const state = gate.state();
    assert.equal(state.hard, true);
    assert.equal(state.reason, "telefon çalındı");
    assert.match(notifier.messages.at(-1), /API ile AÇILAMAZ/);
  });
});

describe("TelegramCommandPoller — /gate-status", () => {
  it("açık durumu + bildirim kuyruğu derinliğini bildirir", async () => {
    const { poller, notifier } = build([[message("/gate-status")]]);
    await poller.pollOnce();
    assert.match(notifier.messages.at(-1), /AÇIK/);
    assert.match(notifier.messages.at(-1), /Gönderilemeyen bildirim: 3/);
  });

  it("hard kapalıyken bunu açıkça söyler", async () => {
    const { poller, gate, notifier } = build([[message("/gate-status")]]);
    await gate.close({ hard: true, reason: "sızıntı", via: "api" });
    await poller.pollOnce();
    assert.match(notifier.messages.at(-1), /HARD/);
    assert.match(notifier.messages.at(-1), /sızıntı/);
  });
});

describe("TelegramCommandPoller — offset", () => {
  it("işlenen update tekrar işlenmez (restart sonrası komut tekrarı yok)", async () => {
    const { poller, gate, fetchImpl, dir } = build([
      [message("/gate-close", 42)],
      [],
    ]);
    await poller.pollOnce();
    assert.equal(gate.state().open, false);

    const offset = JSON.parse(readFileSync(join(dir, "telegram_offset.json"), "utf-8"));
    assert.equal(offset.offset, 43, "bir sonraki tur update_id+1'den başlamalı");

    await poller.pollOnce();
    assert.match(fetchImpl.calls.at(-1), /offset=43/);
  });
});

describe("TelegramCommandPoller — dayanıklılık", () => {
  it("HTTP hatası döngüyü düşürmez, yeniden dener", async () => {
    const { poller, notifier, dir } = build([
      new Error("ağ yok"),
      [message("/gate-status", 7)],
      [],
    ]);

    poller.start();
    for (let i = 0; i < 50 && notifier.messages.length === 0; i++) await new Promise((r) => setTimeout(r, 5));
    await poller.stop();

    assert.ok(notifier.messages.length > 0, "hatadan sonra komut işlenmiş olmalı");
    const audit = readFileSync(join(dir, "audit.jsonl"), "utf-8");
    assert.ok(audit.includes("telegram_poll_error"), "hata denetim kaydına düşmeli");
  });

  it("token/chat_id yoksa başlamaz (sessiz devre dışı)", () => {
    const dir = mkdtempSync(join(tmpdir(), "cc-admin-tg-"));
    dirs.push(dir);
    const poller = new TelegramCommandPoller({
      botToken: "", chatId: "",
      gate: new GateService({ flagPath: join(dir, "DISABLED") }),
      audit: new AuditLog(join(dir, "audit.jsonl")),
      notifier: new FakeNotifier(),
      offsetPath: join(dir, "offset.json"),
    });
    assert.equal(poller.enabled, false);
    assert.equal(poller.start(), false);
    assert.equal(poller.running, false);
  });

  it("komut çalışırken hata olursa kullanıcıya bildirilir, döngü sürer", async () => {
    const { poller, notifier } = build([[message("/gate-open")]]);
    poller.gate.open = async () => { throw new Error("disk dolu"); };

    const result = await poller.pollOnce();
    assert.equal(result.handled, 1);
    assert.match(notifier.messages.at(-1), /çalıştırılamadı — disk dolu/);
  });
});
