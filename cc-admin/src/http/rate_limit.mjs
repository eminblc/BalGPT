/**
 * IP bazlı hız sınırı ve kimlik doğrulama kilidi.
 *
 * 99-root'un `guards/remote_cc_rate_limiter.py` + `remote_cc_auth_repo`
 * ikilisinin karşılığı, tek farkla: burada kalıcılık YOK (bellekte tutulur).
 * Gerekçe — cc_admin tek süreçlidir ve yeniden başladığında zaten her şeyi
 * sıfırdan kurar; SQLite bağımlılığı eklemek, kurulum yüzeyini onarım
 * kanalının tolere edebileceğinden fazla genişletirdi. Servisi yeniden
 * başlatarak kilidi sıfırlamak ise ancak makineye erişimi olanın yapabileceği
 * bir şeydir; saldırgan için erişilebilir bir kaçış yolu değildir.
 */

export class RateLimiter {
  /**
   * @param {{limit: number, windowMs?: number, now?: () => number}} opts
   */
  constructor({ limit, windowMs = 60_000, now = () => Date.now() }) {
    this._limit = limit;
    this._window = windowMs;
    this._now = now;
    this._hits = new Map();   // key → number[] (zaman damgaları)
  }

  /** @returns {{allowed: boolean, retryAfterSeconds: number}} */
  check(key) {
    const now = this._now();
    const cutoff = now - this._window;
    const hits = (this._hits.get(key) ?? []).filter((t) => t > cutoff);

    if (hits.length >= this._limit) {
      this._hits.set(key, hits);
      const retryAfter = Math.max(1, Math.ceil((hits[0] + this._window - now) / 1000));
      return { allowed: false, retryAfterSeconds: retryAfter };
    }

    hits.push(now);
    this._hits.set(key, hits);
    if (this._hits.size > 1000) this.#prune(cutoff);
    return { allowed: true, retryAfterSeconds: 0 };
  }

  #prune(cutoff) {
    for (const [key, hits] of this._hits) {
      const fresh = hits.filter((t) => t > cutoff);
      if (fresh.length) this._hits.set(key, fresh);
      else this._hits.delete(key);
    }
  }
}

/**
 * Art arda başarısız `client_credentials` denemelerinde IP kilidi.
 *
 * Eşik aşıldığında çağıran taraf owner'a bildirim göndermelidir — kilit
 * sessiz kalırsa, deneme yapıldığını fark etmenin başka yolu yoktur
 * (RCC-6'daki aynı gerekçe).
 */
export class AuthLockout {
  constructor({ threshold = 3, lockoutMinutes = 15, now = () => Date.now() }) {
    this._threshold = threshold;
    this._lockoutMs = lockoutMinutes * 60_000;
    this._now = now;
    this._state = new Map();  // ip → {count, lockedUntil}
  }

  isLocked(ip) {
    const entry = this._state.get(ip);
    if (!entry) return false;
    if (entry.lockedUntil > this._now()) return true;
    if (entry.lockedUntil) this._state.delete(ip);
    return false;
  }

  lockedMinutesRemaining(ip) {
    const entry = this._state.get(ip);
    if (!entry?.lockedUntil) return 0;
    return Math.max(0, Math.ceil((entry.lockedUntil - this._now()) / 60_000));
  }

  /** @returns {{count: number, locked: boolean}} */
  recordFailure(ip) {
    const entry = this._state.get(ip) ?? { count: 0, lockedUntil: 0 };
    entry.count += 1;
    if (entry.count >= this._threshold) entry.lockedUntil = this._now() + this._lockoutMs;
    this._state.set(ip, entry);
    return { count: entry.count, locked: entry.lockedUntil > this._now() };
  }

  reset(ip) {
    this._state.delete(ip);
  }
}
