/**
 * Telegram BUTON basımı (`callback_query`) — kapı onay akışının insan tarafı.
 *
 * Ayrı bir dosya, çünkü ayrı bir güncelleme türü: buton basımı `message`
 * OLARAK GELMEZ. `allowed_updates` içinde `callback_query` istenmezse Telegram
 * o güncellemeyi hiç göndermez ve butonlar sonsuza dek "dönerdi" — hiçbir
 * hata da üretmeden. Sessiz arıza olduğu için açıkça test edilir.
 */

import { describe, it, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { AuditLog } from "../src/audit/audit_log.mjs";
import { GateService } from "../src/gate/gate_service.mjs";
import { GateApprovalService } from "../src/gate/approval.mjs";
import { TelegramCommandPoller } from "../src/notify/telegram_commands.mjs";

const CHAT_ID = "4000000004";
const dirs = [];
after(() => { for (const d of dirs) rmSync(d, { recursive: true, force: true }); });

class FakeNotifier {
  constructor() { this.messages = []; this.keyboards = []; this.answers = []; }
  async send(text) { this.messages.push(text); return true; }
  async sendKeyboard(text, keyboard) { this.keyboards.push({ text, keyboard }); return true; }
  async answerCallback(id, text) { this.answers.push({ id, text }); return true; }
  queueLength() { return 0; }
}

function fakeFetch(batches) {
  const calls = [];
  const impl = async (url) => {
    calls.push(url);
    await new Promise((r) => setTimeout(r, 1));
    const batch = batches.shift() ?? [];
    return { ok: true, async json() { return { ok: true, result: batch }; } };
  };
  impl.calls = calls;
  return impl;
}

/** Buton basımı güncellemesi. `from.id` YETKİ anahtarıdır. */
const press = (data, updateId = 1, fromId = CHAT_ID) => ({
  update_id: updateId,
  callback_query: { id: `cb${updateId}`, from: { id: fromId }, data, message: { chat: { id: CHAT_ID } } },
});

const message = (text, updateId = 1, chatId = CHAT_ID) =>
  ({ update_id: updateId, message: { chat: { id: chatId }, text } });

function build(batches = []) {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-cb-"));
  dirs.push(dir);
  const notifier = new FakeNotifier();
  const audit = new AuditLog(join(dir, "audit.jsonl"));
  const gate = new GateService({ flagPath: join(dir, "DISABLED"), audit, notifier: new FakeNotifier() });

  let counter = 0;
  const approvals = new GateApprovalService({
    required: true, windowSeconds: 120, notifier, audit,
    idGen: () => `id${++counter}`,
  });

  const fetchImpl = fakeFetch(batches);
  const poller = new TelegramCommandPoller({
    botToken: "bot-token", chatId: CHAT_ID, gate, audit, notifier, approvals,
    offsetPath: join(dir, "telegram_offset.json"),
    fetchImpl, sleepImpl: async () => {},
  });
  return { poller, gate, notifier, approvals, fetchImpl };
}

describe("getUpdates — callback_query ABONELİĞİ", () => {
  it("allowed_updates içinde callback_query İSTENİR", async () => {
    const { poller, fetchImpl } = build([[]]);
    await poller.pollOnce();

    const url = decodeURIComponent(fetchImpl.calls[0]);
    assert.match(url, /allowed_updates=\["message","callback_query"\]/,
      "callback_query istenmezse butonlar hiç çalışmaz — sessiz arıza");
  });
});

describe("buton basımı — yetkilendirme", () => {
  it("BAŞKASININ basımı sessizce yok sayılır", async () => {
    const { poller, approvals, notifier } = build([[press("ga:id1:y", 1, "999999")]]);
    await approvals.request({ clientId: "c" });
    notifier.answers.length = 0;

    const result = await poller.pollOnce();
    assert.equal(result.handled, 0);
    assert.equal(notifier.answers.length, 0, "yetkisiz basana yanıt verilmemeli (varlık sızdırmama)");
    assert.equal(approvals.consume().ok, false, "onay verilmemiş olmalı");
  });

  it("tanınmayan callback_data işlenmez", async () => {
    const { poller, approvals } = build([[press("baskabir:sey", 1)]]);
    await approvals.request({ clientId: "c" });

    const result = await poller.pollOnce();
    assert.equal(result.handled, 0);
    assert.equal(approvals.consume().ok, false);
  });
});

describe("buton basımı — karar", () => {
  it("[Evet] onaylar, animasyonu kapatır ve teyit mesajı gönderir", async () => {
    const { poller, approvals, notifier } = build([[press("ga:id1:y", 1)]]);
    const req = await approvals.request({ clientId: "rcc-macbook" });
    assert.equal(req.id, "id1");
    notifier.messages.length = 0;

    const result = await poller.pollOnce();
    assert.equal(result.handled, 1);

    assert.deepEqual(notifier.answers, [{ id: "cb1", text: "Onaylandı" }],
      "buton animasyonu kapatılmalı");
    assert.ok(notifier.messages.some((m) => m.includes("ONAYLANDI")));
    assert.equal(approvals.consume().ok, true, "onay artık kullanılabilir olmalı");
  });

  it("[Hayır] reddeder ve isteği düşürür", async () => {
    const { poller, approvals, notifier } = build([[press("ga:id1:n", 1)]]);
    await approvals.request({ clientId: "c" });
    notifier.messages.length = 0;

    await poller.pollOnce();

    assert.deepEqual(notifier.answers, [{ id: "cb1", text: "Reddedildi" }]);
    assert.ok(notifier.messages.some((m) => m.includes("REDDEDİLDİ")));
    assert.equal(approvals.consume().ok, false);
    assert.equal(approvals.isPending(), false);
  });

  it("ESKİMİŞ butona basmak SESSİZ kalmaz", async () => {
    const { poller, approvals, notifier } = build([[press("ga:id1:y", 1)]]);
    await approvals.request({ clientId: "c" });     // id1
    await approvals.request({ clientId: "c" });     // id2 — id1 artık eski
    notifier.messages.length = 0;

    await poller.pollOnce();

    assert.match(notifier.answers[0].text, /eski/i);
    assert.ok(
      notifier.messages.some((m) => m.includes("işlenemedi")),
      "owner 'onayladım' sanıp beklememeli",
    );
    assert.equal(approvals.consume().ok, false);
  });

  it("bekleyen istek yokken basmak da bildirilir", async () => {
    const { poller, notifier } = build([[press("ga:id9:y", 1)]]);
    await poller.pollOnce();
    assert.match(notifier.answers[0].text, /Bekleyen istek yok/i);
  });
});

describe("metin komutu yedeği", () => {
  it("/gate-approve butonsuz da onaylar", async () => {
    const { poller, approvals } = build([[message("/gate-approve id1", 1)]]);
    await approvals.request({ clientId: "c" });

    const result = await poller.pollOnce();
    assert.equal(result.handled, 1);
    assert.equal(approvals.consume().ok, true);
  });

  it("/gate-approve argümansız bekleyen tek isteği onaylar", async () => {
    const { poller, approvals } = build([[message("/gate-approve", 1)]]);
    await approvals.request({ clientId: "c" });

    await poller.pollOnce();
    assert.equal(approvals.consume().ok, true);
  });

  it("/gate-deny reddeder", async () => {
    const { poller, approvals } = build([[message("/gate-deny", 1)]]);
    await approvals.request({ clientId: "c" });

    await poller.pollOnce();
    assert.equal(approvals.consume().ok, false);
    assert.equal(approvals.isPending(), false);
  });

  it("/gate-status bekleyen isteği gösterir", async () => {
    const { poller, approvals, notifier } = build([[message("/gate-status", 1)]]);
    await approvals.request({ clientId: "c" });
    notifier.messages.length = 0;

    await poller.pollOnce();
    assert.match(notifier.messages[0], /Onay bekleyen istek: id1/);
  });
});

describe("mesaj ve buton BİR ARADA", () => {
  it("aynı turda ikisi de işlenir, offset ikisini de kapsar", async () => {
    const { poller, approvals, notifier } = build([[
      message("/gate-status", 5),
      press("ga:id1:y", 6),
    ]]);
    await approvals.request({ clientId: "c" });
    notifier.messages.length = 0;

    const result = await poller.pollOnce();
    assert.equal(result.received, 2);
    assert.equal(result.handled, 2);
    assert.equal(approvals.consume().ok, true);
  });
});
