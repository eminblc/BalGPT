/**
 * Panik kilidi gözcüsü — elle konan bayrak da çalışan işi keser.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN VAR
 * ══════════════════════════════════════════════════════════════════════
 * Çalışan job'ı yalnızca `GateService.close({hard:true})` keser (API ya da
 * Telegram yolu). Ama panik anında en kısa yol `sudo touch DISABLED`'dır ve
 * README'nin kendisi onu tarif eder: dosya hard sayılır, yeni istekler 503
 * olur, ajanın araç çağrıları hook'ta reddedilir — fakat `close()` hiç
 * çağrılmadığı için uçuştaki CLI süreci yaşamaya, token harcamaya ve
 * (hook'a takılmayan) çıktı üretmeye devam ederdi. Gözcü, durumun TEK kaynağı
 * olan bayrak dosyasını yoklar ve hard kilit görünce `canceller.cancelAll()`
 * çağırır; böylece "hard kilit = çalışan iş iptal" sözü hangi yoldan
 * kurulursa kurulsun geçerlidir.
 *
 * Durumsuzdur: her turda "hard mı, çalışan var mı" bakılır. Geçiş (kenar)
 * izlenmez; böylece servis zaten hard kilitliyken başlasa da, ya da kilit
 * konduktan sonra bir şekilde bir oturum doğsa da kesilir. Çalışan yoksa
 * tur bedavadır (bir `existsSync`) ve iz yazılmaz.
 */

const DEFAULT_TICK_MS = 2_000;

export class HardLockWatcher {
  /**
   * @param {object} deps
   * @param {import("./gate_service.mjs").GateService} deps.gate
   * @param {{cancelAll(): number}} deps.canceller
   * @param {import("../audit/audit_log.mjs").AuditLog} [deps.audit]
   * @param {number} [deps.tickMs]
   */
  constructor({ gate, canceller, audit = null, tickMs = DEFAULT_TICK_MS }) {
    this._gate = gate;
    this._canceller = canceller;
    this._audit = audit;
    this._tickMs = tickMs;
    this._timer = null;
  }

  start() {
    if (this._timer) return false;
    this._timer = setInterval(() => { this.tick(); }, this._tickMs);
    this._timer.unref?.();
    return true;
  }

  stop() {
    if (this._timer) clearInterval(this._timer);
    this._timer = null;
  }

  /**
   * Tek tur — testlerin doğrudan çağırdığı birim.
   * @returns {number} bu turda kesilen oturum sayısı
   */
  tick() {
    let state;
    try { state = this._gate.state(); } catch { return 0; }
    if (state.open || !state.hard) return 0;

    let cancelled = 0;
    try { cancelled = this._canceller.cancelAll() ?? 0; } catch { cancelled = 0; }
    if (cancelled > 0) {
      try { this._audit?.write("gate_hard_lock_cancelled", { cancelled, reason: state.reason }); } catch { /* denetim akışı durdurmaz */ }
    }
    return cancelled;
  }
}
