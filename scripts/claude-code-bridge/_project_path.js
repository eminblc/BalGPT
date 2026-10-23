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
 *     son bileşen symlink DEĞİL, `resolve()` edilmiş yol izinli kök altında VE
 *     `realpath` ile çözülmüş gerçek yol da izinli kök altında
 *     (EXEC-ENGINE-PATH-REALPATH-1: üst bileşendeki bir bağ kökün dışına
 *     kaçıramaz). Başarıda `resolve()` edilmiş yol döner (taşımadan önceki
 *     sözleşme); realpath yalnız denetimdir.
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
    // EXEC-ENGINE-PATH-REALPATH-1: son bileşen bağ değil ama ÜST bileşenlerden biri
    // bağ olabilir (ör. <kök>/link → /dış, yol <kök>/link/proje). Gerçek hedef de
    // izinli kök altında olmalı.
    if (!this._isInsideRealRoots(this._realpathOrNull(resolved))) return { ok: false };
    return { ok: true, path: resolved };
  }

  /**
   * Gerçek yol, köklerin GERÇEK yollarından birinin altında mı? Kök kendisi bir bağın
   * altındaysa (ör. /home/x → /data/x) meşru proje reddedilmesin diye kök de çözülür;
   * çözülemeyen kök yazıldığı gibi kullanılır.
   */
  _isInsideRealRoots(real) {
    if (typeof real !== "string") return false;
    return this._roots.some((root) => {
      const lexical = root.slice(0, -1);
      return (real + "/").startsWith((this._realpathOrNull(lexical) ?? lexical) + "/");
    });
  }

  /** @returns {string|null} gerçek yol; çözülemiyorsa null (döngü, yarış, izin) */
  _realpathOrNull(path) {
    try {
      return this._fs.realpath(path);
    } catch {
      return null;
    }
  }
}
