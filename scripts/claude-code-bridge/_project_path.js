/**
 * EXEC-ENGINE-PLUGGABLE-001 — çalışma dizini doğrulaması (C2 / G1 kuralları, SRP).
 *
 * `/query`'deki proje dizini denetiminin aynısı: `..` segmenti yok, dizin var,
 * symlink'ler `realpath` ile çözülür ve gerçek hedef izinli köklerden birinin
 * (ROOT_DIR, ayarlıysa PROJECTS_DIR) altında olmalıdır. `/engine/query` bu sınıfı
 * kullanır; `/query`'nin satır içi kopyasına bilinçli olarak dokunulmadı
 * (varsayılan motorun davranışı bit bit aynı kalsın — taşıma ayrı iş).
 */

import { existsSync, realpathSync } from "fs";
import { resolve } from "path";

export class ProjectPathPolicy {
  /**
   * @param {object} opts
   * @param {string} opts.rootDir
   * @param {string} [opts.projectsDir]
   * @param {object} [opts.fs]  test kancası: { exists(path), realpath(path) }
   */
  constructor({ rootDir, projectsDir = "", fs = { exists: existsSync, realpath: realpathSync } }) {
    this._roots = [resolve(rootDir) + "/", ...(projectsDir ? [resolve(projectsDir) + "/"] : [])];
    this._fs = fs;
  }

  /** @returns {{ok: true, path: string} | {ok: false, error: string}} */
  resolve(projectPath) {
    const raw = String(projectPath || "");
    if (!raw) return { ok: false, error: "project_path gerekli" };
    if (raw.split("/").includes("..")) return { ok: false, error: "Geçersiz proje dizini" };
    const resolved = resolve(raw);
    if (!this._fs.exists(resolved)) return { ok: false, error: "Proje dizini bulunamadı" };
    let real;
    try {
      real = this._fs.realpath(resolved);
    } catch {
      return { ok: false, error: "Proje dizini çözümlenemedi" };
    }
    if (!this._roots.some((root) => (real + "/").startsWith(root))) {
      return { ok: false, error: "Proje dizini izin verilen alanın dışında" };
    }
    return { ok: true, path: real };
  }
}
