/**
 * Boşta kalma otomatik kapatması — kapı kendini unutmasın.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN MUTLAK SÜRE DEĞİL, BOŞTALIK
 * ══════════════════════════════════════════════════════════════════════
 * "Açıldıktan 30 dk sonra kapan" kuralı, 30 dakikayı geçen bir onarım
 * oturumunun TAM ORTASINDA kapıyı kapatırdı — hem de kapanmanın en pahalı
 * olduğu anda, çünkü kapıyı yeniden açmak owner'in telefonuna gitmeyi
 * gerektirir ve o sırada onarılmaya çalışılan şey tam da bildirim yolu
 * olabilir. Ölçü bu yüzden SON ETKİNLİKTEN itibaren tutulur: çalışıldığı
 * sürece kapı açık kalır, iş bitince kendiliğinden kapanır.
 *
 * ══════════════════════════════════════════════════════════════════════
 * SOFT KAPATMA — ÇALIŞAN İŞİ ÖLDÜRMEZ
 * ══════════════════════════════════════════════════════════════════════
 * Kapanış `hard: false` ile yapılır: `GateService` sözleşmesi gereği soft
 * kapatma uçuştaki job'ı KESMEZ, yalnızca yeni istekleri 503'e düşürür. Bir
 * zaman aşımının, saatlerdir süren bir onarım işini yarıda kesmesi kabul
 * edilemez.
 *
 * Ayrıca çalışan job'ın KENDİSİ etkinlik sayılır (`busy()`): uzun süren tek
 * bir `/chat` çağrısı sırasında yeni HTTP isteği gelmez, ama kapı o sırada
 * fiilen kullanılmaktadır.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN ONAY AKIŞINA BAĞLI
 * ══════════════════════════════════════════════════════════════════════
 * Onay akışı kapalıyken (varsayılan) kapı "bugünkü gibi" davranmalıdır —
 * yani kendiliğinden kapanmamalı. Aksi hâlde bu sürüme geçiş, owner'in
 * fark etmediği bir davranış değişikliği getirirdi. İkisi birlikte açılır.
 */

const DEFAULT_IDLE_SECONDS = 1800;
const DEFAULT_TICK_MS = 30_000;

export class IdleCloser {
  /**
   * @param {object} deps
   * @param {import("./gate_service.mjs").GateService} deps.gate
   * @param {import("./activity.mjs").ActivityTracker} deps.activity
   * @param {boolean} deps.enabled
   * @param {number} [deps.idleSeconds]
   * @param {() => boolean} [deps.busy]      çalışan job var mı
   * @param {() => void} [deps.onClose]      kapanışta bekleyen onayı düşürmek için
   * @param {import("../audit/audit_log.mjs").AuditLog} [deps.audit]
   * @param {() => number} [deps.now]
   * @param {number} [deps.tickMs]
   */
  constructor({
    gate, activity, enabled, idleSeconds = DEFAULT_IDLE_SECONDS, busy = () => false,
    onClose = null, audit = null, now = () => Date.now(), tickMs = DEFAULT_TICK_MS,
  }) {
    this._gate = gate;
    this._activity = activity;
    this._enabled = Boolean(enabled) && idleSeconds > 0;
    this._idleMs = idleSeconds * 1000;
    this._busy = busy;
    this._onClose = onClose;
    this._audit = audit;
    this._now = now;
    this._tickMs = tickMs;
    this._timer = null;
  }

  get enabled() {
    return this._enabled;
  }

  get idleSeconds() {
    return Math.floor(this._idleMs / 1000);
  }

  /**
   * `/gate` yanıtındaki `idle_close_seconds`.
   * @returns {number|null} kapanışa kalan saniye; kurulu değilse `null`
   *          (akış kapalı ya da kapı zaten kapalı).
   */
  secondsRemaining() {
    if (!this._enabled) return null;
    let open;
    try { open = this._gate.state().open; } catch { return null; }
    if (!open) return null;
    // Çalışan iş varken sayaç başa döner: kapı fiilen kullanılıyor.
    if (this.#isBusy()) return this.idleSeconds;
    return Math.max(0, Math.ceil((this._idleMs - this._activity.idleMs()) / 1000));
  }

  start() {
    if (!this._enabled || this._timer) return false;
    this._timer = setInterval(() => { this.tick().catch(() => { /* döngü susmaz */ }); }, this._tickMs);
    this._timer.unref?.();
    return true;
  }

  stop() {
    if (this._timer) clearInterval(this._timer);
    this._timer = null;
  }

  /**
   * Tek tur — testlerin doğrudan çağırdığı birim.
   * @returns {Promise<boolean>} kapı bu turda kapatıldı mı
   */
  async tick() {
    if (!this._enabled) return false;
    if (!this._gate.state().open) return false;
    if (this.#isBusy()) return false;

    const idle = this._activity.idleMs();
    if (idle < this._idleMs) return false;

    const minutes = Math.round(idle / 60_000);
    try {
      await this._gate.close({
        hard: false,
        reason: `${minutes} dakikadır kullanılmadı — otomatik kapanış`,
        via: "idle",
        actor: "idle_closer",
      });
    } catch (err) {
      this._audit?.write("gate_idle_close_failed", { error: String(err?.message || err) });
      return false;
    }

    this._audit?.write("gate_idle_closed", { idle_seconds: Math.round(idle / 1000) });
    // Kapanan kapının bekleyen onayı taşınmaz: yeniden açmak yeniden sormayı
    // gerektirir, yoksa saatler önce verilmiş bir "Evet" hâlâ geçerli olurdu.
    try { this._onClose?.(); } catch { /* temizlik akışı durdurmaz */ }
    return true;
  }

  #isBusy() {
    try { return Boolean(this._busy()); } catch { return false; }
  }
}
