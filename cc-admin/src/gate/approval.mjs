/**
 * Kapı onay akışı — "admin açılsın mı?" sorusunun durum makinesi.
 *
 * ══════════════════════════════════════════════════════════════════════
 * AKIŞ
 * ══════════════════════════════════════════════════════════════════════
 *   1. Uzaktaki istemci `POST /gate/request` (client_credentials ZORUNLU).
 *   2. Buradan owner'in telefonuna [Evet]/[Hayır] butonlu bildirim gider.
 *      Mesaj KİM / NEREDEN / NE yazar — kör onay onay değildir.
 *   3. owner "Evet"e basar → istek `approved` olur.
 *   4. İstemci `POST /gate/open` çağırır; onay TÜKETİLİR ve kapı açılır.
 *   5. Kapı boşta kalınca kapanır (bkz. `idle_closer.mjs`).
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN `/gate/request` KİMLİK İSTER
 * ══════════════════════════════════════════════════════════════════════
 * Kimliksiz olsaydı, adresi bilen HERKES owner'in telefonuna bildirim
 * yağdırabilirdi. Bunun asıl zararı rahatsızlık değil, ALIŞKANLIK: art arda
 * gelen bildirimler insanı "Evet"e refleksle basmaya alıştırır ve onay
 * mekanizması tam da işe yarayacağı gün bir formaliteye dönüşür. Bu yüzden
 * bildirim üretmek credential gerektirir ve ayrıca sıkı hız sınırına tabidir.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN TEK SLOT
 * ══════════════════════════════════════════════════════════════════════
 * Kapı tektir: aynı anda iki bekleyen onay, owner'in telefonunda hangi butonun
 * neyi onayladığı belirsiz iki mesaj demektir. Yeni istek eskisinin ÜZERİNE
 * yazar ve eski istek düşer — belirsiz iki onay yerine tek ve güncel bir soru.
 *
 * Dayanak KAPININ tekliğidir, `maxConcurrentJobs` DEĞİL. (Varsayılan 1'den
 * 3'e çıktı; bu docstring eskiden ona da yaslanıyordu.) Sonuç: iki istemci
 * kapıyı aynı anda isterse ikincisi birincinin sorusunu düşürür ve birinci
 * `stale_request` alır. Açılan tek bir kapı olduğu için bu doğru davranıştır
 * — ama artık "nasılsa tek iş koşuyor" varsayımıyla değil.
 *
 * ══════════════════════════════════════════════════════════════════════
 * İKİ PENCERE (bilinçli)
 * ══════════════════════════════════════════════════════════════════════
 *   • CEVAP penceresi  — owner'in butona basması için (`windowSeconds`).
 *     Dolarsa istek düşer; istemci yeniden istemek zorunda kalır.
 *   • KULLANIM penceresi — "Evet"ten sonra istemcinin `/gate/open` çağırması
 *     için, aynı süre kadar. Tek pencere olsaydı 119. saniyede verilen onay
 *     istemciye 1 saniye bırakırdı; onay verilmiş ama kullanılamamış olurdu.
 */

import { randomBytes } from "node:crypto";

const DEFAULT_WINDOW_SECONDS = 120;

/** Telegram callback_data ön eki — 64 baytlık sınıra rahat sığar. */
export const CALLBACK_PREFIX = "ga";

/**
 * Onay kimliği: 8 onaltılık hane, CSPRNG'den (Sonar S2245). Kimlik eski butonun yeni isteği
 * onaylayamamasının dayanağıdır; `Math.random` çıktıları kestirilebilir olduğundan kullanılmaz.
 */
function defaultApprovalId() {
  return randomBytes(4).toString("hex");
}

export class GateApprovalService {
  /**
   * @param {object} deps
   * @param {boolean} deps.required        akış açık mı (`false` → bugünkü davranış)
   * @param {number} [deps.windowSeconds]
   * @param {{send(text: string): Promise<boolean>, sendKeyboard?: Function}} [deps.notifier]
   * @param {import("../audit/audit_log.mjs").AuditLog} [deps.audit]
   * @param {() => number} [deps.now]
   * @param {() => string} [deps.idGen]    test için belirlenebilir kimlik
   */
  constructor({
    required, windowSeconds = DEFAULT_WINDOW_SECONDS, notifier = null, audit = null,
    now = () => Date.now(), idGen = null,
  }) {
    this._required = Boolean(required);
    this._window = windowSeconds > 0 ? windowSeconds : DEFAULT_WINDOW_SECONDS;
    this._notifier = notifier;
    this._audit = audit;
    this._now = now;
    this._idGen = idGen || defaultApprovalId;
    this._pending = null;
  }

  get required() {
    return this._required;
  }

  get windowSeconds() {
    return this._window;
  }

  /**
   * Onay isteği oluşturur ve owner'e sorar.
   *
   * Akış KAPALIYKEN (varsayılan) bildirim GÖNDERİLMEZ ve istek doğrudan
   * onaylanmış sayılır: istemci sözleşmesi her iki yapılandırmada da aynı
   * kalsın diye (`request` → `open`), ama owner'in telefonu gereksiz mesaj
   * almasın diye.
   *
   * @param {{clientId?: string, ip?: string, ray?: string, reason?: string}} spec
   * @returns {Promise<{id: string, expiresIn: number, asked: boolean}>}
   */
  async request({ clientId = "?", ip = "?", ray = "", reason = "" } = {}) {
    const id = this._idGen();
    const cleanReason = String(reason ?? "").replace(/\s+/g, " ").trim().slice(0, 300);
    const createdAt = this._now();

    this._pending = {
      id,
      status: this._required ? "pending" : "approved",
      reason: cleanReason,
      clientId: String(clientId || "?"),
      ip: String(ip || "?"),
      ray: String(ray || ""),
      createdAt,
      expiresAt: createdAt + this._window * 1000,
      decidedBy: this._required ? "" : "approval_disabled",
      decidedAt: this._required ? 0 : createdAt,
    };

    this.#audit("gate_approval_requested", {
      id, client_id: this._pending.clientId, ip: this._pending.ip,
      ray: this._pending.ray, reason: cleanReason, asked: this._required,
    });

    if (!this._required) return { id, expiresIn: this._window, asked: false };

    await this.#ask(this._pending);
    return { id, expiresIn: this._window, asked: true };
  }

  /**
   * owner "Evet" dedi.
   * @returns {{ok: boolean, error?: string, record?: object}}
   */
  approve(id, by = "telegram") {
    const found = this.#match(id);
    if (!found.ok) return found;

    const record = this._pending;
    record.status = "approved";
    record.decidedBy = by;
    record.decidedAt = this._now();
    // KULLANIM penceresi buradan başlar (modül docstring'i).
    record.expiresAt = record.decidedAt + this._window * 1000;

    this.#audit("gate_approval_granted", { id: record.id, by, client_id: record.clientId, ip: record.ip });
    return { ok: true, record };
  }

  /** owner "Hayır" dedi — istek düşer. */
  deny(id, by = "telegram") {
    const found = this.#match(id);
    if (!found.ok) return found;

    const record = this._pending;
    record.status = "denied";
    record.decidedBy = by;
    record.decidedAt = this._now();
    this._pending = null;

    this.#audit("gate_approval_denied", { id: record.id, by, client_id: record.clientId, ip: record.ip });
    return { ok: true, record };
  }

  /** `/gate` yanıtındaki `approval_pending` alanı. */
  isPending() {
    const record = this.#fresh();
    return Boolean(record && record.status === "pending");
  }

  /** Cevap bekleyen isteğin kimliği (Telegram metin komutları için). */
  pendingId() {
    const record = this.#fresh();
    return record && record.status === "pending" ? record.id : "";
  }

  /**
   * Onay varsa TÜKETİR (tek kullanımlık) ve true döner.
   * Akış kapalıysa her zaman true — kapı bugünkü gibi çalışır.
   */
  consume() {
    if (!this._required) return { ok: true, record: null };
    const record = this.#fresh();
    if (!record) return { ok: false, error: "approval_required" };
    if (record.status !== "approved") return { ok: false, error: "approval_required" };
    this._pending = null;
    return { ok: true, record };
  }

  /** Kapı kapandığında bekleyen onayı düşürür — kapalı kapının onayı taşınmaz. */
  clear() {
    this._pending = null;
  }

  /** Süresi dolmamış kayıt; dolduysa temizler. */
  #fresh() {
    if (!this._pending) return null;
    if (this._pending.expiresAt < this._now()) {
      this.#audit("gate_approval_expired", { id: this._pending.id, status: this._pending.status });
      this._pending = null;
      return null;
    }
    return this._pending;
  }

  #match(id) {
    const record = this.#fresh();
    if (!record) return { ok: false, error: "no_pending_request" };
    // Kimlik eşleşmesi şart: eski (düşmüş) bir bildirimdeki butona basmak,
    // ARADAN GELEN yeni bir isteği onaylamamalı.
    if (id && record.id !== id) return { ok: false, error: "stale_request" };
    if (record.status === "denied") return { ok: false, error: "already_denied" };
    return { ok: true };
  }

  async #ask(record) {
    const text =
      "🔐 cc_admin kapısının AÇILMASI isteniyor.\n\n" +
      `Kim: ${record.clientId}\n` +
      `Nereden: ${record.ip}${record.ray ? ` · CF-Ray: ${record.ray}` : ""}\n` +
      `Ne: ${record.reason || "(gerekçe verilmedi)"}\n\n` +
      `Bu isteği sen başlatmadıysan HAYIR de.\n` +
      `Onay penceresi: ${this._window} sn (istek no: ${record.id})`;

    const keyboard = [[
      { text: "✅ Evet, aç", callback_data: `${CALLBACK_PREFIX}:${record.id}:y` },
      { text: "❌ Hayır", callback_data: `${CALLBACK_PREFIX}:${record.id}:n` },
    ]];

    try {
      // Buton gönderemeyen notifier'da (ör. NullNotifier, ağ yokken kuyruk)
      // düz metne düşülür: owner `/gate-approve` yazarak yine onaylayabilir.
      if (typeof this._notifier?.sendKeyboard === "function") {
        const sent = await this._notifier.sendKeyboard(text, keyboard);
        if (sent) return true;
      }
      const fallback = await this._notifier?.send?.(
        `${text}\n\nButon gönderilemedi — onaylamak için: /gate-approve ${record.id}`,
      );
      if (!fallback) this.#audit("gate_approval_ask_failed", { id: record.id });
      return Boolean(fallback);
    } catch (err) {
      this.#audit("gate_approval_ask_failed", { id: record.id, error: String(err?.message || err) });
      return false;
    }
  }

  #audit(event, fields) {
    try { this._audit?.write(event, fields); } catch { /* denetim yazımı akışı durdurmaz */ }
  }
}

/**
 * `ga:<id>:y` → `{id, approve: true}` · `ga:<id>:n` → `{id, approve: false}`
 * Tanınmayan veri → null (Telegram'dan gelen her şey doğrulanmadan kullanılmaz).
 */
export function parseCallbackData(data) {
  const parts = String(data ?? "").split(":");
  if (parts.length !== 3 || parts[0] !== CALLBACK_PREFIX) return null;
  const [, id, verdict] = parts;
  // Kimlik bizim ürettiğimiz opak bir jetondur; biçimini ONALTILIK varsaymak
  // gereksiz bir kısıt olurdu. Şart olan, ayraç/kaçış karakteri taşımaması:
  // bu değer log satırlarına ve Telegram metnine gömülüyor.
  if (!/^[0-9a-z]{1,32}$/i.test(id)) return null;
  if (verdict !== "y" && verdict !== "n") return null;
  return { id, approve: verdict === "y" };
}
