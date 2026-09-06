/**
 * BUG-BR-3 / AUDIT-003 — SIGTERM → grace → SIGKILL yükseltmesi (SRP).
 *
 * SIGTERM yakalanabilir bir sinyaldir: CLI süreci (ya da onun alt süreçleri)
 * yanıt vermezse `proc.kill("SIGTERM")` çağrısından sonra da yaşamaya devam
 * eder. Böyle bir süreç `activeProcesses`ten düştüğü anda izlenemez bir zombi
 * olur — RAM'i tutar, `/status` ve `/health` onu görmez.
 *
 * BUG-BR-3 bu yükseltmeyi yalnızca TIMEOUT yoluna eklemişti. AUDIT-003:
 * `/cancel` yolu aynı deliği taşıyordu — endpoint SIGTERM gönderip hemen
 * "öldürüldü" diyordu, direnen süreç ise koşmaya devam ediyor ve Python
 * tarafında job `running` kalıyordu. Kalıp burada toplandı ki iki yol da aynı
 * garantiyi versin ve birim testi yazılabilsin (server.js import edilemez —
 * import anında `app.listen()` çağırır).
 *
 * Sözleşme:
 *   - Zamanlayıcı `unref()`lidir: bekleyen bir yükseltme Bridge'in kapanmasını
 *     geciktirmez.
 *   - Süreç grace dolmadan öldüyse (`exitCode`/`signalCode` artık null değil)
 *     SIGKILL GÖNDERİLMEZ; pid geri dönüşümü nedeniyle yanlış süreci öldürmek
 *     buradaki en ciddi risktir.
 *   - Dönen timer, süreç gerçekten öldüğünde (`exit`/`close`) çağıran tarafından
 *     `clearTimeout` edilmelidir.
 */

/** Süreç hâlâ yaşıyor mu? (Node, ölümden sonra bu alanlardan birini doldurur.) */
function isAlive(proc) {
  return !!proc && proc.exitCode === null && proc.signalCode === null;
}

/**
 * SIGTERM sonrası grace süresi kadar bekler, süreç hâlâ yaşıyorsa SIGKILL yollar.
 *
 * @param {object}   opts.proc      Node ChildProcess (SIGTERM zaten gönderilmiş olmalı)
 * @param {number}   opts.graceMs   SIGTERM'den SIGKILL'e tanınan süre (ms)
 * @param {Function} [opts.onKill]  SIGKILL gönderildiğinde çağrılır (pid) — loglama
 *                                  çağıranın işidir, bu modül log formatını bilmez (DIP)
 * @param {Function} [opts.timerFactory] Test kancası; varsayılan `setTimeout`
 * @returns {object|null} clearTimeout'a verilebilir timer (süreç zaten ölüyse null)
 */
export function scheduleKillEscalation({ proc, graceMs, onKill, timerFactory = setTimeout }) {
  if (!isAlive(proc)) return null;
  const timer = timerFactory(() => {
    if (!isAlive(proc)) return;   // grace içinde kendiliğinden öldü — dokunma
    try { proc.kill("SIGKILL"); } catch (_) {}
    if (onKill) {
      try { onKill(proc.pid); } catch (_) {}
    }
  }, graceMs);
  // Bekleyen bir yükseltme Bridge'in event loop'unu ayakta tutmasın.
  if (timer && typeof timer.unref === "function") timer.unref();
  return timer;
}
