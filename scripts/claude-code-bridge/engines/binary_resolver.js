/**
 * EXEC-ENGINE-PLUGGABLE-001 — motor ikilisinin yolu (SRP).
 *
 * systemd birimlerinin PATH'i dardır (`/usr/bin:/bin`); kullanıcı kurulumlu CLI'ler
 * (`~/.local/bin/cursor-agent`, `~/.local/bin/agy`, npm global `codex`/`gemini`)
 * orada görünmez. Arama sırası: ortamın PATH'i → `BRIDGE_ENGINE_PATH` (iki nokta
 * ile ayrılmış ek dizinler) → `$HOME/.local/bin`. Bulunamazsa null — çağıran bunu
 * "kurulu değil" açık hatasına çevirir (sessiz düşüş yok).
 */

import { accessSync, constants, statSync } from "fs";
import { delimiter, isAbsolute, join } from "path";

function defaultIsExecutable(path) {
  try {
    accessSync(path, constants.X_OK);
    return statSync(path).isFile();
  } catch {
    return false;
  }
}

export class BinaryResolver {
  /**
   * @param {object}   [opts]
   * @param {string[]} [opts.extraDirs]    PATH'ten sonra bakılacak dizinler
   * @param {Function} [opts.isExecutable] test kancası (path) → bool
   */
  constructor({ extraDirs = [], isExecutable = defaultIsExecutable } = {}) {
    this._extraDirs = extraDirs.filter((d) => typeof d === "string" && isAbsolute(d));
    this._isExecutable = isExecutable;
  }

  /** Ortamdan kurulum: `BRIDGE_ENGINE_PATH` + `$HOME/.local/bin`. */
  static fromEnv(env = {}) {
    const extra = String(env.BRIDGE_ENGINE_PATH || "").split(delimiter).filter(Boolean);
    if (env.HOME) extra.push(join(env.HOME, ".local", "bin"));
    return new BinaryResolver({ extraDirs: extra });
  }

  /**
   * @param {string} name  ikili adı (yol ayırıcı içeremez)
   * @param {object} env   aranacak PATH'i taşıyan ortam
   * @returns {string|null} mutlak yol
   */
  resolve(name, env = {}) {
    if (!name || name.includes("/") || name.includes("\\")) return null;
    const dirs = [...String(env.PATH || "").split(delimiter).filter(Boolean), ...this._extraDirs];
    for (const dir of dirs) {
      if (!isAbsolute(dir)) continue;   // göreli PATH girdisi cwd'ye göre çözülür — atla
      const candidate = join(dir, name);
      if (this._isExecutable(candidate)) return candidate;
    }
    return null;
  }
}
