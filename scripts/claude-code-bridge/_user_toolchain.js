/**
 * EXEC-AGENT-USER-TOOLCHAIN-PATH-1 — doğan süreçlerin PATH'ine kullanıcı araç zinciri (SRP).
 *
 * ## Sorun
 *
 * systemd servisleri çıplak PATH ile başlar (`/usr/local/sbin:/usr/local/bin:
 * /usr/sbin:/usr/bin:/snap/bin`). Kullanıcının araçları ise etkileşimli kabukta
 * `~/.bashrc` ile PATH'e girer: nvm Node (`~/.nvm/versions/node/vX/bin`), pnpm
 * (`~/.local/share/pnpm`), uv (`~/.local/bin`). Bridge'in açtığı Claude CLI ve
 * onun Bash aracı bu yüzden `/usr/bin/node` (sistem, eski sürüm) bulur, `pnpm`
 * / `uv` için "command not found" alır; projeler bunu kancalarında tek tek
 * yamalıyordu.
 *
 * ## Çözüm
 *
 * Servis birimine dokunmadan (systemd, PM2 ve elle başlatmada aynı davranış),
 * süreç doğarken ortam kurulur: çalışma dizininden yukarı doğru ilk `.nvmrc`
 * nvm'in kurulu sürümlerine çözülür (yoksa / kurulu değilse nvm `default`
 * takma adı), o sürümün `bin`'i + pnpm + `~/.local/bin` PATH'in ÖNÜNE konur.
 * Yalnız var olan dizinler eklenir — Docker'da (ev dizininde bunların hiçbiri
 * yok) davranış değişmez. nvm.sh hiç çalıştırılmaz: dosya sistemi okunur.
 *
 * Python aynası: `backend/features/backlog_executor/_user_toolchain.py`
 * (git + `.executor/worktree-hook`). Ortak tablo:
 * `scripts/tests/fixtures/user_toolchain_parity.json`.
 */

import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve as resolvePath } from "node:path";

// PATH hiç yoksa (execvp'nin kendi varsayılanı devreden çıkmasın diye) kullanılan taban.
export const SYSTEM_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin";

const VERSION_DIR_RE = /^v(\d+)\.(\d+)\.(\d+)$/;
const NUMERIC_SPEC_RE = /^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?$/;
// `default`, `lts/*`, `lts/iron` — tek segment ya da `lts/<ad>`; `..` asla.
const ALIAS_RE = /^(?:lts\/)?[A-Za-z0-9_*][A-Za-z0-9_.*-]*$/;
const MAX_ALIAS_DEPTH = 5;

function isDir(path) {
  try {
    return statSync(path).isDirectory();
  } catch {
    return false;
  }
}

function compareVersions(a, b) {
  for (let i = 0; i < 3; i += 1) {
    if (a.parts[i] !== b.parts[i]) return a.parts[i] - b.parts[i];
  }
  return 0;
}

/** `.nvmrc` içeriğinden sürüm tanımı: ilk boş/yorum olmayan satır, `#` sonrası atılır. */
export function parseNvmrc(text) {
  for (const raw of String(text || "").split(/\r?\n/)) {
    const line = raw.split("#")[0].trim();
    if (line) return line;
  }
  return "";
}

/** nvm sürüm tanımını (`26`, `v20.9`, `lts/*`, `node` …) kurulu bir sürüme çözer. */
export class NodeVersionResolver {
  /** @param {string} nvmDir */
  constructor(nvmDir) {
    this._nvmDir = nvmDir;
  }

  /** Kurulu sürümler (`bin` dizini olanlar), artan sırada. */
  installed() {
    const base = join(this._nvmDir, "versions", "node");
    let names;
    try {
      names = readdirSync(base);
    } catch {
      return [];
    }
    return names
      .map((name) => ({ name, m: VERSION_DIR_RE.exec(name) }))
      .filter(({ name, m }) => m && isDir(join(base, name, "bin")))
      .map(({ name, m }) => ({ name, parts: m.slice(1, 4).map(Number) }))
      .sort(compareVersions);
  }

  /** @returns {string|null} sürüm dizini adı (`v26.13.1`) */
  resolve(spec, depth = 0) {
    const s = String(spec || "").trim();
    if (!s || s === "system" || depth > MAX_ALIAS_DEPTH) return null;
    const all = this.installed();
    if (s === "node" || s === "stable") return all.length ? all[all.length - 1].name : null;
    const num = NUMERIC_SPEC_RE.exec(s);
    if (num) {
      const want = num.slice(1, 4).map((p) => (p === undefined ? null : Number(p)));
      const hits = all.filter((v) => want.every((p, i) => p === null || v.parts[i] === p));
      return hits.length ? hits[hits.length - 1].name : null;
    }
    if (!ALIAS_RE.test(s) || s.includes("..")) return null;
    let target;
    try {
      target = readFileSync(join(this._nvmDir, "alias", s), "utf-8");
    } catch {
      return null;
    }
    return this.resolve(target, depth + 1);
  }

  /** Bir sürüm dizini adının `bin` yolu. */
  binDir(version) {
    return join(this._nvmDir, "versions", "node", version, "bin");
  }
}

/** Kullanıcı araç dizinlerini PATH'in önüne koyan ortam kurucusu. */
export class UserToolchainPath {
  /**
   * @param {object} opts
   * @param {string} opts.home
   * @param {string} [opts.nvmDir]     varsayılan `<home>/.nvm`
   * @param {string} [opts.pnpmHome]   varsayılan `<home>/.local/share/pnpm`
   */
  constructor({ home, nvmDir = "", pnpmHome = "" }) {
    this._home = home;
    this._nvm = new NodeVersionResolver(nvmDir || join(home, ".nvm"));
    this._pnpmHome = pnpmHome || join(home, ".local", "share", "pnpm");
    this._localBin = join(home, ".local", "bin");
  }

  /** Kaynak ortamdaki HOME / NVM_DIR / PNPM_HOME'dan (yoksa süreç sahibinin evi). */
  static fromEnv(env = {}) {
    return new UserToolchainPath({
      home: env.HOME || homedir(),
      nvmDir: env.NVM_DIR || "",
      pnpmHome: env.PNPM_HOME || "",
    });
  }

  /** cwd'den köke doğru ilk `.nvmrc`'nin sürüm tanımı; yoksa "". */
  nvmrcSpec(cwd) {
    if (!cwd) return "";
    let dir = resolvePath(cwd);
    for (;;) {
      const file = join(dir, ".nvmrc");
      if (existsSync(file)) {
        try {
          return parseNvmrc(readFileSync(file, "utf-8"));
        } catch {
          return "";
        }
      }
      const parent = dirname(dir);
      if (parent === dir) return "";
      dir = parent;
    }
  }

  /** Projenin Node sürümü: `.nvmrc` (kuruluysa) → nvm `default` → null (sistem node). */
  nodeVersionFor(cwd) {
    return this._nvm.resolve(this.nvmrcSpec(cwd)) || this._nvm.resolve("default");
  }

  /** cwd için seçilen Node `bin`'i (yoksa "") ve PATH'in önüne gelecek, var olan dizinler. */
  plan(cwd) {
    const version = this.nodeVersionFor(cwd);
    const nodeBin = version ? this._nvm.binDir(version) : "";
    const dirs = [nodeBin, this._pnpmHome, this._localBin].filter((d) => d && isDir(d));
    return { nodeBin: dirs.includes(nodeBin) ? nodeBin : "", dirs };
  }

  /**
   * Ortamın kopyası: PATH = araç dizinleri + (önceki PATH'ten onlar çıkarılmış hali).
   * `NVM_BIN` seçilen Node'a, `PNPM_HOME` (boşsa) pnpm dizinine ayarlanır.
   */
  apply(env, cwd) {
    const out = { ...env };
    const { nodeBin, dirs } = this.plan(cwd);
    const base = String(env.PATH || "") || SYSTEM_DEFAULT_PATH;
    const rest = base.split(":").filter((p) => p && !dirs.includes(p));
    out.PATH = [...dirs, ...rest].join(":");
    if (nodeBin) out.NVM_BIN = nodeBin;
    if (!out.PNPM_HOME && dirs.includes(this._pnpmHome)) out.PNPM_HOME = this._pnpmHome;
    return out;
  }
}
