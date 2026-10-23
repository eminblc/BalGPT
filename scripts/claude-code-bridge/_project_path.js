/**
 * Proje dizini doğrulaması (C2 / G1 kuralları, SRP) — `/query` ve `/engine/query`
 * için tek kaynak (EXEC-ENGINE-PLUGGABLE-001, EXEC-ENGINE-PATHPOLICY-1).
 *
 * İzinli kökler: ROOT_DIR ve ayarlıysa PROJECTS_DIR. İki giriş vardır:
 *
 *   - `resolve(projectPath)` — istekte AÇIKÇA verilen yol: `..` segmenti yok,
 *     dizin var, symlink'ler `realpath` ile çözülür ve GERÇEK hedef izinli
 *     köklerden birinin altında olmalıdır. Başarıda gerçek yol döner.
 *   - `resolveActiveProject(projectPath)` — `/query`'nin CMD-PROJ-MERGE-1
 *     fallback'i (active_context.json'daki aktif proje): `..` yok, dizin var,
 *     son bileşen symlink DEĞİL ve `resolve()` edilmiş yol izinli kök altında.
 *     `realpath` uygulanmaz; başarıda `resolve()` edilmiş yol döner. Bu, taşımadan
 *     önceki satır içi kuralın birebir aynısıdır (sıkılaştırma ayrı iş).
 *
 * `(gerçekYol + "/").startsWith(kök + "/")` → hem kökün kendisini hem alt dizinleri
 * kabul eder; "root-evil" gibi benzer adlı kardeş dizini reddeder.
 * Hata metinleri istemciye `{ error }` gövdesiyle 400 olarak gider — metinler
 * sözleşmedir, değiştirilmez.
 */

import { existsSync, lstatSync, realpathSync } from "fs";
import { resolve } from "path";

const DEFAULT_FS = Object.freeze({
  exists: existsSync,
  realpath: realpathSync,
  isSymlink: (path) => lstatSync(path).isSymbolicLink(),
});

export const PathError = Object.freeze({
  REQUIRED: "project_path gerekli",
  INVALID: "Geçersiz proje dizini",
  NOT_FOUND: "Proje dizini bulunamadı",
  UNRESOLVABLE: "Proje dizini çözümlenemedi",
  OUTSIDE: "Proje dizini izin verilen alanın dışında",
});

const hasParentSegment = (path) => path.split("/").includes("..");

export class ProjectPathPolicy {
  /**
   * @param {object} opts
   * @param {string} opts.rootDir
   * @param {string} [opts.projectsDir]
   * @param {object} [opts.fs]  test kancası: { exists(path), realpath(path), isSymlink(path) }
   */
  constructor({ rootDir, projectsDir = "", fs = DEFAULT_FS }) {
    this._roots = [resolve(rootDir) + "/", ...(projectsDir ? [resolve(projectsDir) + "/"] : [])];
    this._fs = { ...DEFAULT_FS, ...fs };
  }

  /** @returns {boolean} yol izinli köklerden birinin kendisi ya da altı mı */
  isInsideRoots(path) {
    return this._roots.some((root) => (path + "/").startsWith(root));
  }

  /** @returns {{ok: true, path: string} | {ok: false, error: string}} */
  resolve(projectPath) {
    if (!projectPath) return { ok: false, error: PathError.REQUIRED };
    // JSON gövdesinden dize dışı değer (dizi, sayı, nesne) gelebilir — tür karışıklığıyla
    // (ör. ["<izinli yol>"] → String() → kabul) yol kabul edilmez.
    if (typeof projectPath !== "string" || hasParentSegment(projectPath)) {
      return { ok: false, error: PathError.INVALID };
    }
    const resolved = resolve(projectPath);
    if (!this._fs.exists(resolved)) return { ok: false, error: PathError.NOT_FOUND };
    let real;
    try {
      real = this._fs.realpath(resolved);
    } catch {
      return { ok: false, error: PathError.UNRESOLVABLE };
    }
    if (!this.isInsideRoots(real)) return { ok: false, error: PathError.OUTSIDE };
    return { ok: true, path: real };
  }

  /** @returns {{ok: true, path: string} | {ok: false}} */
  resolveActiveProject(projectPath) {
    if (!projectPath || typeof projectPath !== "string" || hasParentSegment(projectPath)) {
      return { ok: false };
    }
    const resolved = resolve(projectPath);
    if (!this._fs.exists(resolved) || this._fs.isSymlink(resolved) || !this.isInsideRoots(resolved)) {
      return { ok: false };
    }
    return { ok: true, path: resolved };
  }
}
