/**
 * Doğrudan Telegram bildirimi — cc_admin'in tek çıkış kanalı.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN localhost:8010 KULLANILMAZ
 * ══════════════════════════════════════════════════════════════════════
 * 99-root'un `/telegram/send` ucu üzerinden göndermek daha az kod olurdu ama
 * cc_admin'in var oluş sebebiyle çelişirdi: bu kanal, **99-root çöktüğünde**
 * kullanılacak onarım kanalıdır. Bildirimi 99-root üzerinden geçirmek,
 * "ana ajan öldü" mesajının da ölmesi demektir. Bu yüzden `api.telegram.org`'a
 * doğrudan HTTPS + AYRI bir bot token'ı (99-root'un botu değil).
 *
 * ══════════════════════════════════════════════════════════════════════
 * AĞ YOKKEN: diske kuyrukla, ilk başarılı gönderimde boşalt
 * ══════════════════════════════════════════════════════════════════════
 * Ağ kesintisi tam da bildirimin en kritik olduğu an olabilir (ör. ajan
 * arayüzü indirdi). Gönderilemeyen mesaj JSONL kuyruğuna yazılır; sonraki
 * başarılı gönderimde önce kuyruk boşaltılır (kronolojik sıra korunur).
 *
 * Kuyruk İKİ sınırla birden çevrilidir — sonsuz büyüyüp diski doldurması,
 * çözmeye çalıştığı sorundan daha kötü olurdu:
 *   • `MAX_QUEUE` satır (200)
 *   • `maxQueueBytes` bayt (varsayılan 2 MB)
 * İkincisi gereksiz görünebilir ama değil: satır sınırı KARAKTER üzerinden
 * kurulmuş bir üst sınıra dayanıyordu (`MAX_MESSAGE_CHARS` 3800) ve UTF-8'de
 * bir karakter 4 bayta kadar çıkar — Türkçe + emoji içeren bildirimlerde
 * "200 satır" 3 MB'a kadar büyüyebilirdi. İki durumda da EN ESKİ kayıtlar
 * atılır: kuyruğun amacı en güncel durumu iletmektir.
 */

import { appendFileSync, existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { DEFAULT_REDACTOR } from "../audit/redact.mjs";

const MAX_QUEUE = 200;
const MAX_QUEUE_BYTES = 2 * 1024 * 1024;
const MAX_MESSAGE_CHARS = 3800;   // Telegram sınırı 4096

export class TelegramNotifier {
  /**
   * @param {object} opts
   * @param {string} opts.botToken   cc_admin'e AİT bot token (99-root'unki değil)
   * @param {string} opts.chatId
   * @param {string} opts.queuePath  Gönderilemeyen mesajların JSONL kuyruğu
   * @param {number} [opts.timeoutMs]
   * @param {number} [opts.maxQueueBytes] Kuyruk dosyası üst sınırı (bayt)
   * @param {typeof fetch} [opts.fetchImpl] Test için enjekte edilebilir (DIP)
   */
  constructor({ botToken, chatId, queuePath, timeoutMs = 10000, maxQueueBytes = MAX_QUEUE_BYTES, fetchImpl = globalThis.fetch, redactor = DEFAULT_REDACTOR }) {
    this._token = botToken || "";
    this._chatId = chatId || "";
    this._queuePath = queuePath;
    this._timeoutMs = timeoutMs;
    this._maxQueueBytes = maxQueueBytes > 0 ? maxQueueBytes : MAX_QUEUE_BYTES;
    this._fetch = fetchImpl;
    this._redactor = redactor;
  }

  get enabled() {
    return Boolean(this._token && this._chatId);
  }

  /** Gönderilemeyen mesajların yazıldığı yol — ret mesajında owner'e söylenir. */
  get queuePath() {
    return this._queuePath;
  }

  /**
   * Mesajı gönderir; başarısızsa kuyruğa yazar.
   * @returns {Promise<boolean>} gerçekten gönderildi mi
   */
  async send(text) {
    // Sır maskeleme bildirimlerde de uygulanır: BLOCK mesajı komutun TAM
    // metnini taşır ve komut bir API anahtarı içerebilir. owner eylemi onaylar,
    // sırrı görmesi gerekmez; jetonun HMAC'i zaten ham metne bağlıdır.
    const [safe] = this._redactor.redact(String(text ?? ""));
    const body = safe.length > MAX_MESSAGE_CHARS ? `${safe.slice(0, MAX_MESSAGE_CHARS)}…` : safe;

    if (!this.enabled) {
      this.#enqueue(body, "yapılandırma eksik (token/chat_id)");
      return false;
    }

    const sent = await this.#post(body);
    if (!sent.ok) {
      this.#enqueue(body, sent.error);
      return false;
    }
    await this.#flush();
    return true;
  }

  /**
   * Satır içi butonlu mesaj — kapı onay akışının [Evet]/[Hayır] sorusu.
   *
   * Butonlu gönderim BAŞARISIZ olursa mesaj düz metin olarak kuyruğa yazılır:
   * kuyruk boşaltması normal `sendMessage` ile yapılır ve butonu yeniden
   * üretemez. Bu kabul edilebilir, çünkü çağıran taraf (`GateApprovalService`)
   * buton gönderilemediğinde metin komutu (`/gate-approve <id>`) yolunu
   * salık veren bir yedek mesaj gönderir — onay tek bir arayüze bağlı kalmaz.
   *
   * @param {string} text
   * @param {Array<Array<{text: string, callback_data: string}>>} inlineKeyboard
   * @returns {Promise<boolean>} gerçekten gönderildi mi
   */
  async sendKeyboard(text, inlineKeyboard) {
    const [safe] = this._redactor.redact(String(text ?? ""));
    const body = safe.length > MAX_MESSAGE_CHARS ? `${safe.slice(0, MAX_MESSAGE_CHARS)}…` : safe;

    if (!this.enabled) {
      this.#enqueue(body, "yapılandırma eksik (token/chat_id)");
      return false;
    }

    const sent = await this.#post(body, { reply_markup: { inline_keyboard: inlineKeyboard } });
    if (!sent.ok) {
      this.#enqueue(body, sent.error);
      return false;
    }
    await this.#flush();
    return true;
  }

  /**
   * Buton basıldığında Telegram istemcisindeki bekleme animasyonunu kapatır.
   * Başarısızlığı YUTULUR: onay zaten kaydedilmiştir, kullanıcı arayüzü
   * detayı yüzünden akış bozulmamalı.
   */
  async answerCallback(callbackQueryId, text = "") {
    if (!this.enabled || !callbackQueryId) return false;
    const result = await this.#call("answerCallbackQuery", {
      callback_query_id: String(callbackQueryId),
      ...(text ? { text: String(text).slice(0, 200) } : {}),
    });
    return result.ok;
  }

  /** Kuyrukta bekleyen mesaj sayısı (teşhis için). */
  queueLength() {
    return this.#readQueue().length;
  }

  #post(text, extra = {}) {
    return this.#call("sendMessage", {
      chat_id: this._chatId,
      text,
      disable_web_page_preview: true,
      ...extra,
    });
  }

  async #call(method, payload) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), this._timeoutMs);
    try {
      const resp = await this._fetch(`https://api.telegram.org/bot${this._token}/${method}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
      if (!resp.ok) return { ok: false, error: `HTTP ${resp.status}` };
      return { ok: true };
    } catch (err) {
      return { ok: false, error: err?.name === "AbortError" ? "zaman aşımı" : String(err?.message || err) };
    } finally {
      clearTimeout(timer);
    }
  }

  async #flush() {
    const pending = this.#readQueue();
    if (!pending.length) return;
    const remaining = [];
    for (let i = 0; i < pending.length; i++) {
      const entry = pending[i];
      const result = await this.#post(`[kuyruktan • ${entry.ts}]\n${entry.text}`);
      if (!result.ok) { remaining.push(...pending.slice(i)); break; }
    }
    this.#writeQueue(remaining);
  }

  #enqueue(text, reason) {
    try {
      mkdirSync(dirname(this._queuePath), { recursive: true });
      const queue = this.#readQueue();
      queue.push({ ts: new Date().toISOString(), text, reason });
      // Satır ve bayt sınırlarının İKİSİ de `#writeQueue` içinde uygulanır —
      // kuyruğa yazan tek yol orası olduğu için sınırın atlanabileceği bir
      // çağrı yolu kalmaz.
      this.#writeQueue(queue);
    } catch (err) {
      console.error(`[cc-admin] bildirim kuyruğa yazılamadı: ${err.message}`);
    }
  }

  #readQueue() {
    try {
      if (!existsSync(this._queuePath)) return [];
      return readFileSync(this._queuePath, "utf-8")
        .split("\n")
        .filter((l) => l.trim())
        .map((l) => { try { return JSON.parse(l); } catch { return null; } })
        .filter(Boolean);
    } catch {
      return [];
    }
  }

  #writeQueue(entries) {
    try {
      mkdirSync(dirname(this._queuePath), { recursive: true });
      const kept = this.#trimToBytes(entries.slice(-MAX_QUEUE));
      writeFileSync(this._queuePath, kept.map((e) => JSON.stringify(e)).join("\n") + (kept.length ? "\n" : ""), { mode: 0o600 });
    } catch (err) {
      console.error(`[cc-admin] bildirim kuyruğu yazılamadı: ${err.message}`);
    }
  }

  /**
   * Bayt sınırına sığana kadar EN ESKİ kayıtları atar.
   * Tek bir kayıt bile sınırı aşıyorsa yine de tutulur: boş bir kuyruk,
   * "kaybedilmiş ama en azından en yenisi elimizde" durumundan kötüdür.
   */
  #trimToBytes(entries) {
    const lines = entries.map((e) => JSON.stringify(e));
    let total = lines.reduce((sum, l) => sum + Buffer.byteLength(l) + 1, 0);
    let start = 0;
    while (total > this._maxQueueBytes && start < lines.length - 1) {
      total -= Buffer.byteLength(lines[start]) + 1;
      start++;
    }
    return start ? entries.slice(start) : entries;
  }
}

/**
 * Bildirim gönderemeyen (devre dışı) sürüm — testler ve kuru çalıştırma için.
 * `send()` **false** döner: KARAR 3 gereği çağıran, "gönderildi" varsayamaz.
 */
export class NullNotifier {
  get enabled() { return false; }
  get queuePath() { return ""; }
  async send() { return false; }
  // LSP: `TelegramNotifier` ile aynı yüzey. Eksik bırakılsaydı çağıran taraf
  // `typeof x === "function"` kontrolüne mecbur kalır, iki notifier
  // birbirinin yerine geçemezdi.
  async sendKeyboard() { return false; }
  async answerCallback() { return false; }
  queueLength() { return 0; }
}
