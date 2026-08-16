/**
 * Etkinlik izleyici — "kapı en son ne zaman GERÇEKTEN kullanıldı?"
 *
 * `IdleCloser` bu tek soruya dayanır, bu yüzden ayrı bir sorumluluk olarak
 * durur (SRP): kaydeden taraf HTTP katmanıdır, karar veren taraf kapıdır.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEYİN ETKİNLİK SAYILMADIĞI, NEYİN SAYILDIĞINDAN DAHA ÖNEMLİ
 * ══════════════════════════════════════════════════════════════════════
 * İki uç, "kullanım" gibi görünüp aslında kullanım OLMAYAN trafik üretir:
 *
 *   • `/health` — watchdog makinenin içinden saniyeler aralığıyla çağırır.
 *   • `/gate`   — uzaktaki istemci kapının durumunu yoklarken çağırır.
 *
 * Bunlar etkinlik sayılsaydı boşta kalma ASLA gerçekleşmezdi: kapı bir kez
 * açıldıktan sonra watchdog'un kendi nabzı onu sonsuza dek açık tutardı.
 * Bu yüzden `app.mjs` yalnızca kapı muafiyeti OLMAYAN ve loopback'e özel
 * OLMAYAN uçlarda `touch()` çağırır — yani gerçek iş: `/chat`, `/jobs`,
 * `/confirm`.
 */

export class ActivityTracker {
  /** @param {{now?: () => number}} [opts] */
  constructor({ now = () => Date.now() } = {}) {
    this._now = now;
    this._last = now();
  }

  /** Gerçek bir kullanım gerçekleşti. */
  touch() {
    this._last = this._now();
    return this._last;
  }

  get lastActivityMs() {
    return this._last;
  }

  /** Son etkinlikten bu yana geçen süre (ms). */
  idleMs() {
    return Math.max(0, this._now() - this._last);
  }
}
