/**
 * systemd "enabled" durumu denetleyicisi — reboot kademesini koşullu şekilde
 * BLOCK'a yükseltmek için kullanılır (bkz. `patterns.mjs`'teki
 * `PowerRebootGuardRule` / `lockout_patterns.json`'daki `LOCK-POWER-REBOOT-UNSAFE`).
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN VAR
 * ══════════════════════════════════════════════════════════════════════
 * `reboot` / `systemctl reboot` / `shutdown -r` normalde CONFIRM'dir (makine
 * kendi kendine geri gelir — `/etc/crypttab` yok, LUKS yok, açılışta konsolda
 * passphrase istenmiyor). Ama bu yalnızca cc-admin.service VE
 * cloudflared.service `enabled` İSE doğrudur; biri enabled değilse reboot
 * sonrası kanal geri gelmez — bu, BLOCK'un asıl korumak istediği senaryodur.
 *
 * ══════════════════════════════════════════════════════════════════════
 * FAIL-CLOSED
 * ══════════════════════════════════════════════════════════════════════
 * `systemctl is-enabled <unit>` beklenen (enabled/disabled/masked/…) bir
 * durum sözcüğü DIŞINDA bir şeyle başarısız olursa (systemctl yok, izin
 * hatası, zaman aşımı) `SystemdEnablementChecker` HATA FIRLATIR — sessizce
 * "enabled" ya da "disabled" varsaymaz. Çağıran (`patterns.mjs`) hatayı
 * BLOCK'a çevirir.
 *
 * ══════════════════════════════════════════════════════════════════════
 * ENJEKTE EDİLEBİLİRLİK
 * ══════════════════════════════════════════════════════════════════════
 * `unit_glob.mjs`teki `SystemdUnitExpander`/`FakeUnitExpander` ikilisiyle
 * aynı Protocol deseni: `isEnabled(unit) -> boolean`. Üretimde gerçek
 * `systemctl`, testlerde `FakeEnablementChecker` — `LockoutMatcher` ikisini
 * de aynı sözleşmeyle görür (DIP).
 */

import { execFileSync } from "node:child_process";

/** `systemctl is-enabled` çıktısında görülebilecek bilinen durum sözcükleri. */
const KNOWN_STATES = new Set([
  "enabled", "enabled-runtime", "disabled", "static", "masked", "masked-runtime",
  "indirect", "generated", "transient", "bad", "not-found", "linked", "linked-runtime", "alias",
]);

export class EnablementCheckError extends Error {
  constructor(unit, cause) {
    super(`systemd enabled durumu okunamadı: ${unit} (${cause})`);
    this.name = "EnablementCheckError";
    this.unit = unit;
  }
}

/**
 * Gerçek `systemctl is-enabled` ile denetler.
 *
 * `execFileSync` sıfırdan farklı çıkış kodunda İSTİSNA fırlatır ve
 * `is-enabled` "disabled"/"masked"/… durumları için TAM OLARAK bunu yapar
 * (yalnızca "enabled" 0 ile döner) — bu yüzden hata yakalanır ve
 * `err.stdout`taki durum sözcüğü okunur. Yalnızca `KNOWN_STATES` dışında bir
 * çıktı (ya da hiç çıktı yok — systemctl bulunamadı, izin hatası, zaman
 * aşımı) gerçek bir başarısızlık sayılır ve fırlatılır.
 */
export class SystemdEnablementChecker {
  constructor({ binary = "systemctl", timeoutMs = 5000 } = {}) {
    this._binary = binary;
    this._timeoutMs = timeoutMs;
  }

  isEnabled(unit) {
    try {
      const stdout = execFileSync(this._binary, ["is-enabled", unit], {
        timeout: this._timeoutMs, encoding: "utf-8", stdio: ["ignore", "pipe", "pipe"],
      });
      return stdout.trim() === "enabled";
    } catch (err) {
      const state = typeof err.stdout === "string" ? err.stdout.trim() : "";
      if (state && KNOWN_STATES.has(state)) return state === "enabled";
      throw new EnablementCheckError(unit, err.message || String(err));
    }
  }
}

/** Testler için sabit tablo — `SystemdEnablementChecker` ile aynı sözleşme (LSP). */
export class FakeEnablementChecker {
  /**
   * @param {Record<string, boolean>} states  unit adı → enabled mi (belirtilmeyen = false).
   * @param {boolean} shouldFail true → her çağrıda hata fırlatır (fail-closed testi).
   */
  constructor(states = {}, { shouldFail = false } = {}) {
    this._states = states;
    this._shouldFail = shouldFail;
    this.calls = [];
  }

  isEnabled(unit) {
    this.calls.push(unit);
    if (this._shouldFail) throw new EnablementCheckError(unit, "test: kontrol kapalı");
    return Boolean(this._states[unit]);
  }
}
