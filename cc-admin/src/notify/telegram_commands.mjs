/**
 * Telegram komut dinleyicisi — kapının İKİNCİ (API'den bağımsız) kolu.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN VAR
 * ══════════════════════════════════════════════════════════════════════
 * owner'in şartı: "Telegram çökerse API'yle, API'ye ulaşamazsam Telegram'la."
 * İki kolun tek bir arıza noktasını paylaşmaması gerekiyor. Bu yüzden bu
 * döngü:
 *   • doğrudan `api.telegram.org`a bağlanır (99-root'un botu/`:8010`'u YOK),
 *   • cc_admin HTTP sunucusundan bağımsızdır (sunucu 503 dönerken de çalışır),
 *   • **hard kilidi de açabilir** — API'nin yapamadığı tek şey.
 *
 * ══════════════════════════════════════════════════════════════════════
 * VARLIK SIZDIRMAMA
 * ══════════════════════════════════════════════════════════════════════
 * Yalnızca yapılandırılmış `chat_id`den gelen mesajlar işlenir. Başkasından
 * gelen mesaja "yetkisiz" bile denmez, sessizce yok sayılır: bot token'ını
 * tahmin/sızıntı yoluyla bulan biri, botun ne işe yaradığını yanıtlardan
 * öğrenememeli. (99-root'un honeypot kararıyla aynı mantık.)
 *
 * ══════════════════════════════════════════════════════════════════════
 * ÇÖKMEZ, SUSMAZ
 * ══════════════════════════════════════════════════════════════════════
 * Döngü servisin İÇİNDE ama ayrıdır: bir hata (ağ, 409 conflict, bozuk JSON)
 * yakalanır, denetim kaydına yazılır ve `retryDelayMs` sonra yeniden denenir.
 * Servisi asla düşürmez — bu kanalın görevi, her şey bozukken ayakta kalmak.
 *
 * `offset` diske yazılır: servis yeniden başladığında işlenmiş komutlar
 * TEKRAR işlenmez ("/gate-close"ın restart sonrası kendini tekrarlaması,
 * açtığın kapıyı arkandan kapatırdı).
 */

import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { GateError } from "../gate/gate_service.mjs";

const DEFAULT_POLL_SECONDS = 30;
const DEFAULT_RETRY_MS = 5_000;

export class TelegramCommandPoller {
  /**
   * @param {object} deps
   * @param {string} deps.botToken
   * @param {string} deps.chatId              yalnızca bu sohbetten komut kabul edilir
   * @param {import("../gate/gate_service.mjs").GateService} deps.gate
   * @param {import("../audit/audit_log.mjs").AuditLog} deps.audit
   * @param {{send(text: string): Promise<boolean>}} deps.notifier  yanıt kanalı
   * @param {string} deps.offsetPath
   * @param {typeof fetch} [deps.fetchImpl]   test için (DIP)
   */
  constructor({
    botToken, chatId, gate, audit, notifier, offsetPath,
    fetchImpl = globalThis.fetch, pollSeconds = DEFAULT_POLL_SECONDS,
    retryDelayMs = DEFAULT_RETRY_MS, sleepImpl = null,
  }) {
    this._token = botToken || "";
    this._chatId = String(chatId || "");
    this._gate = gate;
    this._audit = audit;
    this._notifier = notifier;
    this._offsetPath = offsetPath;
    this._fetch = fetchImpl;
    this._pollSeconds = pollSeconds;
    this._retryDelayMs = retryDelayMs;
    this._sleep = sleepImpl || ((ms) => new Promise((r) => setTimeout(r, ms).unref?.()));
    this._running = false;
    this._controller = null;
    this._loop = null;
  }

  get enabled() {
    return Boolean(this._token && this._chatId);
  }

  get running() {
    return this._running;
  }

  // Komut kaydının (aşağıda) kullandığı okuma yüzeyi.
  get gate() {
    return this._gate;
  }

  get notifier() {
    return this._notifier;
  }

  /** Arka plan döngüsünü başlatır (await EDİLMEZ). */
  start() {
    if (this._running || !this.enabled) return false;
    this._running = true;
    this._loop = this.#loop();
    this._audit?.write("telegram_poller_started", { chat_id: mask(this._chatId) });
    return true;
  }

  async stop() {
    this._running = false;
    try { this._controller?.abort(); } catch { /* zaten kapalı */ }
    try { await this._loop; } catch { /* döngü zaten hata yutar */ }
  }

  async #loop() {
    while (this._running) {
      try {
        await this.pollOnce();
      } catch (err) {
        if (!this._running) return;
        this._audit?.write("telegram_poll_error", { error: String(err?.message || err) });
        await this._sleep(this._retryDelayMs);
      }
    }
  }

  /**
   * Tek bir `getUpdates` turu — testlerin doğrudan çağırdığı birim.
   * @returns {Promise<{received: number, handled: number}>}
   */
  async pollOnce() {
    const offset = this.#readOffset();
    const url = `https://api.telegram.org/bot${this._token}/getUpdates` +
      `?timeout=${this._pollSeconds}&allowed_updates=%5B%22message%22%5D` +
      (offset ? `&offset=${offset}` : "");

    this._controller = new AbortController();
    const resp = await this._fetch(url, { signal: this._controller.signal });
    if (!resp.ok) throw new Error(`getUpdates HTTP ${resp.status}`);

    const doc = await resp.json();
    if (!doc?.ok || !Array.isArray(doc.result)) throw new Error("getUpdates yanıtı beklenen biçimde değil");

    let handled = 0;
    let maxUpdateId = offset ? offset - 1 : 0;
    for (const update of doc.result) {
      if (typeof update?.update_id === "number" && update.update_id > maxUpdateId) maxUpdateId = update.update_id;
      // Yetkisiz gönderene YANIT YOK (modül docstring'i).
      const message = update?.message;
      if (!message || String(message.chat?.id ?? "") !== this._chatId) continue;
      if (await this.#handle(String(message.text ?? ""))) handled++;
    }
    if (doc.result.length) this.#writeOffset(maxUpdateId + 1);

    return { received: doc.result.length, handled };
  }

  /** @returns {Promise<boolean>} tanınan bir komut muydu */
  async #handle(rawText) {
    const text = rawText.trim();
    if (!text.startsWith("/")) return false;

    // "/gate-close@ccadminbot hard sebep" → ["/gate-close", "hard", "sebep"]
    const [head, ...args] = text.split(/\s+/);
    const command = head.split("@")[0].toLowerCase();
    const handler = COMMANDS[command];
    if (!handler) return false;

    this._audit?.write("telegram_command", { command, args: args.length });
    try {
      const reply = await handler(this, args);
      if (reply) await this._notifier.send(reply);
    } catch (err) {
      this._audit?.write("telegram_command_error", { command, error: String(err?.message || err) });
      await this._notifier.send(`❌ cc_admin: ${command} çalıştırılamadı — ${err?.message || err}`);
    }
    return true;
  }

  #readOffset() {
    try {
      if (!existsSync(this._offsetPath)) return 0;
      const value = JSON.parse(readFileSync(this._offsetPath, "utf-8"))?.offset;
      return Number.isFinite(value) && value > 0 ? value : 0;
    } catch {
      return 0;
    }
  }

  #writeOffset(offset) {
    try {
      mkdirSync(dirname(this._offsetPath), { recursive: true, mode: 0o750 });
      writeFileSync(this._offsetPath, JSON.stringify({ offset }), { mode: 0o600 });
    } catch (err) {
      // Offset yazılamazsa komut tekrar işlenebilir; bu yüzden görünür olmalı.
      this._audit?.write("telegram_offset_write_failed", { error: String(err?.message || err) });
    }
  }
}

// ══════════════════════════════════════════════════════════════════════
// Komut kaydı (OCP: yeni komut = yeni girdi, döngüye dokunulmaz)
// ══════════════════════════════════════════════════════════════════════

const COMMANDS = {
  /** Hard kilidi de açar — API'nin yapamadığı tek şey (`force: true`). */
  "/gate-open": async (poller, args) => {
    let state;
    try {
      state = await poller.gate.open({ via: "telegram", actor: "telegram", force: true });
    } catch (err) {
      if (err instanceof GateError) return `❌ cc_admin kapısı açılamadı: ${err.message}`;
      throw err;
    }
    return state.changed
      ? "🔓 cc_admin kapısı AÇILDI (Telegram)."
      : "ℹ️ cc_admin kapısı zaten açıktı.";
  },

  /** `/gate-close` → soft · `/gate-close hard [sebep]` → panik kilidi. */
  "/gate-close": async (poller, args) => {
    const hard = args[0]?.toLowerCase() === "hard";
    const reason = (hard ? args.slice(1) : args).join(" ");
    const state = await poller.gate.close({ hard, reason, via: "telegram", actor: "telegram" });
    if (!state.changed) return `ℹ️ cc_admin kapısı zaten kapalıydı (${state.hard ? "hard" : "soft"}).`;
    return state.hard
      ? "🔒 cc_admin kapısı HARD (panik) kilidiyle kapatıldı. API ile AÇILAMAZ; /gate-open yaz."
      : "🔒 cc_admin kapısı kapatıldı (soft). Çalışan görevler devam ediyor.";
  },

  "/gate-status": async (poller) => {
    const state = poller.gate.state();
    const since = state.since ? new Date(state.since * 1000).toISOString() : "?";
    const queue = typeof poller.notifier?.queueLength === "function" ? poller.notifier.queueLength() : 0;
    return (
      `${state.open ? "🔓 AÇIK" : state.hard ? "🔒 KAPALI — HARD (panik)" : "🔒 KAPALI (soft)"}\n` +
      `Bu durumdan beri: ${since}\n` +
      (state.reason ? `Sebep: ${state.reason}\n` : "") +
      `Gönderilemeyen bildirim: ${queue}`
    );
  },
};

function mask(value) {
  const text = String(value);
  return text.length <= 4 ? "***" : `***${text.slice(-4)}`;
}
