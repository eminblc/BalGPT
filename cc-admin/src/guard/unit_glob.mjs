/**
 * systemd unit joker (glob) genişletici — kalıp eşleştirmenin en kritik parçası.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN VAR: joker tuzağı
 * ══════════════════════════════════════════════════════════════════════
 * `systemctl` unit argümanlarında glob kabul eder ve genişletmeyi KENDİSİ
 * yapar (kabuk değil — bu yüzden `systemctl stop 'c*'` tırnak içinde de
 * çalışır). Düz metin kalıbı bu yüzden yeterli değildir:
 *
 *   systemctl stop cc-admin.service   → düz kalıp yakalar
 *   systemctl stop 'c*'               → düz kalıp YAKALAMAZ, systemd yine de
 *                                       cc-admin.service'i durdurur
 *
 * Bu modül joker taşıyan her unit argümanını, komut ÇALIŞMADAN ÖNCE
 * `systemctl list-unit-files '<glob>'` ile gerçek unit adlarına genişletir;
 * eşleştirici korunan unit listesini genişletilmiş ad kümesine karşı sınar.
 *
 * ══════════════════════════════════════════════════════════════════════
 * FAIL-CLOSED
 * ══════════════════════════════════════════════════════════════════════
 * Genişletme başarısız olursa (systemctl yok, izin hatası, zaman aşımı)
 * `SystemdUnitExpander` HATA FIRLATIR — sessizce boş liste DÖNMEZ. Boş liste
 * dönseydi joker taşıyan komut "hiçbir korunan unit'e dokunmuyor" sayılır ve
 * serbest geçerdi; tam da önlemek istediğimiz şey bu. Çağıran (`patterns.mjs`)
 * hatayı BLOCK'a çevirir.
 *
 * ══════════════════════════════════════════════════════════════════════
 * ENJEKTE EDİLEBİLİRLİK
 * ══════════════════════════════════════════════════════════════════════
 * Testler gerçek `systemctl` çağıramaz (makineye bağımlı, yavaş, CI'da yok).
 * Bu yüzden genişletici bir Protocol'dür: `expand(glob) -> string[]`.
 * Üretimde `SystemdUnitExpander`, testlerde `FakeUnitExpander` kullanılır —
 * `LockoutMatcher` ikisini de aynı sözleşmeyle görür (DIP).
 */

import { execFileSync } from "node:child_process";

/** Glob sayılan karakterler — systemd `fnmatch` semantiği. */
const GLOB_CHARS = /[*?[\]]/;

export function hasGlob(value) {
  return GLOB_CHARS.test(String(value ?? ""));
}

/**
 * `fnmatch` benzeri glob'u RegExp'e çevirir — genişletilmiş unit adlarını
 * korunan unit desenlerine karşı sınamak için (`cloudflared*` ↔ `cloudflared.service`).
 */
export function globToRegExp(glob) {
  let out = "";
  for (const ch of String(glob)) {
    if (ch === "*") out += "[^\\s]*";
    else if (ch === "?") out += "[^\\s]";
    else out += ch.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }
  return new RegExp(`^${out}$`, "i");
}

export class UnitExpansionError extends Error {
  constructor(glob, cause) {
    super(`systemd unit glob genişletilemedi: ${glob} (${cause})`);
    this.name = "UnitExpansionError";
    this.glob = glob;
  }
}

/**
 * Gerçek `systemctl` ile genişletir.
 *
 * `list-unit-files` BİLEREK `list-units` yerine tercih edildi: `list-units`
 * yalnızca YÜKLÜ unit'leri gösterir, `list-unit-files` diskteki tüm unit
 * dosyalarını. Durdurulmuş ama var olan bir unit'in kaçırılması, kalıbın
 * atlanması demekti. İkisinin birleşimi alınır — `list-units` şablon
 * örneklerini (`foo@bar.service`) de görebilir.
 */
export class SystemdUnitExpander {
  constructor({ binary = "systemctl", timeoutMs = 5000, cache = new Map() } = {}) {
    this._binary = binary;
    this._timeoutMs = timeoutMs;
    this._cache = cache;
  }

  expand(glob) {
    const key = String(glob);
    if (this._cache.has(key)) return this._cache.get(key);

    const names = new Set();
    let lastError = null;
    let anySucceeded = false;

    for (const sub of ["list-unit-files", "list-units"]) {
      try {
        const stdout = execFileSync(
          this._binary,
          [sub, "--all", "--no-legend", "--no-pager", "--plain", key],
          { timeout: this._timeoutMs, encoding: "utf-8", stdio: ["ignore", "pipe", "pipe"] },
        );
        anySucceeded = true;
        for (const line of stdout.split("\n")) {
          const first = line.trim().split(/\s+/)[0];
          if (first && first !== "●") names.add(first.replace(/^●\s*/, ""));
        }
      } catch (err) {
        lastError = err;
      }
    }

    if (!anySucceeded) throw new UnitExpansionError(key, lastError?.message || "bilinmeyen hata");

    const result = [...names];
    this._cache.set(key, result);
    return result;
  }
}

/** Testler için sabit tablo — `SystemdUnitExpander` ile aynı sözleşme (LSP). */
export class FakeUnitExpander {
  /**
   * @param {string[]} units      Sistemde var sayılan unit adları.
   * @param {boolean}  shouldFail true → her çağrıda hata fırlatır (fail-closed testi).
   */
  constructor(units = [], { shouldFail = false } = {}) {
    this._units = units;
    this._shouldFail = shouldFail;
    this.calls = [];
  }

  expand(glob) {
    this.calls.push(glob);
    if (this._shouldFail) throw new UnitExpansionError(glob, "test: genişletme kapalı");
    const re = globToRegExp(glob);
    return this._units.filter((u) => re.test(u) || re.test(u.replace(/\.(service|timer|socket|target|mount)$/, "")));
  }
}
