/**
 * EXEC-AGENT-USER-TOOLCHAIN-PATH-1 — Bridge `UserToolchainPath` ≡ Python `UserToolchainPath`.
 *
 * Ortak tablo `scripts/tests/fixtures/user_toolchain_parity.json`; Python tarafı aynı
 * tabloyu `scripts/tests/test_user_toolchain_parity.py`'de koşar. nvm ağacı gerçek dosya
 * sisteminde (geçici ev dizini) kurulur. Sonda çıplak systemd PATH'iyle doğan bir
 * süreçte `node -v` / `pnpm -v` / `uv --version`'ın kullanıcı araçlarına gittiği
 * sahte çalıştırılabilirlerle doğrulanır.
 */

import { after, describe, it } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { NodeVersionResolver, SYSTEM_DEFAULT_PATH, UserToolchainPath, parseNvmrc } from "../_user_toolchain.js";

const __dirname = dirname(fileURLToPath(import.meta.url));
const TABLE = JSON.parse(
  readFileSync(join(__dirname, "..", "..", "tests", "fixtures", "user_toolchain_parity.json"), "utf-8"),
);
const BARE_SYSTEMD_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/snap/bin";

const homes = [];
after(() => { for (const h of homes) rmSync(h, { recursive: true, force: true }); });

/** Geçici ev: tablodaki kurulu sürümler + takma adlar (+ isteğe bağlı default). */
function makeHome({ defaultAlias = null, pnpm = false, localBin = false } = {}) {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "toolchain-")));
  homes.push(home);
  const nvm = join(home, ".nvm");
  for (const v of TABLE.installed) mkdirSync(join(nvm, "versions", "node", v, "bin"), { recursive: true });
  for (const v of TABLE.broken_installs) mkdirSync(join(nvm, "versions", "node", v), { recursive: true });
  for (const [name, target] of Object.entries(TABLE.aliases)) {
    mkdirSync(dirname(join(nvm, "alias", name)), { recursive: true });
    writeFileSync(join(nvm, "alias", name), `${target}\n`);
  }
  if (defaultAlias) writeFileSync(join(nvm, "alias", "default"), `${defaultAlias}\n`);
  if (pnpm) mkdirSync(join(home, ".local", "share", "pnpm"), { recursive: true });
  if (localBin) mkdirSync(join(home, ".local", "bin"), { recursive: true });
  mkdirSync(join(home, "proj"), { recursive: true });
  return home;
}

describe("NodeVersionResolver — ortak tablo", () => {
  const home = makeHome();
  const resolver = new NodeVersionResolver(join(home, ".nvm"));
  for (const c of TABLE.resolve_cases) {
    it(c.name, () => assert.equal(resolver.resolve(c.spec), c.expect));
  }
});

describe("UserToolchainPath.nodeVersionFor — ortak tablo", () => {
  for (const c of TABLE.select_cases) {
    it(c.name, () => {
      const home = makeHome({ defaultAlias: c.default });
      for (const [rel, text] of Object.entries(c.nvmrc)) {
        mkdirSync(join(home, rel), { recursive: true });
        writeFileSync(join(home, rel, ".nvmrc"), text);
      }
      const cwd = c.cwd ? join(home, c.cwd) : null;
      if (cwd) mkdirSync(cwd, { recursive: true });
      assert.equal(new UserToolchainPath({ home }).nodeVersionFor(cwd), c.expect);
    });
  }
});

describe("UserToolchainPath.apply — PATH sırası (ortak tablo)", () => {
  for (const c of TABLE.path_cases) {
    it(c.name, () => {
      const home = makeHome({
        defaultAlias: c.dirs.includes("node") ? "26" : null,
        pnpm: c.dirs.includes("pnpm"),
        localBin: c.dirs.includes("local_bin"),
      });
      const real = {
        node: join(home, ".nvm", "versions", "node", "v26.13.1", "bin"),
        pnpm: join(home, ".local", "share", "pnpm"),
        local_bin: join(home, ".local", "bin"),
      };
      const path = c.path.replace(/@(\w+)/g, (_, key) => real[key]);
      const env = new UserToolchainPath({ home }).apply({ PATH: path }, join(home, "proj"));
      assert.deepEqual(env.PATH.split(":"), c.expect.map((p) => real[p] ?? p));
    });
  }
});

describe("UserToolchainPath — ortam ayrıntıları", () => {
  it("NVM_BIN seçilen Node'a, PNPM_HOME boşsa pnpm dizinine ayarlanır; kaynak ortam değişmez", () => {
    const home = makeHome({ defaultAlias: "26", pnpm: true });
    const src = { PATH: "/usr/bin", HOME: home };
    const env = new UserToolchainPath({ home }).apply(src, join(home, "proj"));
    assert.equal(env.NVM_BIN, join(home, ".nvm", "versions", "node", "v26.13.1", "bin"));
    assert.equal(env.PNPM_HOME, join(home, ".local", "share", "pnpm"));
    assert.deepEqual(src, { PATH: "/usr/bin", HOME: home });
  });

  it("hiçbir araç dizini yoksa (Docker) PATH aynen kalır, NVM_BIN/PNPM_HOME eklenmez", () => {
    const home = realpathSync(mkdtempSync(join(tmpdir(), "toolchain-empty-")));
    homes.push(home);
    const env = new UserToolchainPath({ home }).apply({ PATH: "/usr/bin:/bin" }, home);
    assert.deepEqual(env, { PATH: "/usr/bin:/bin" });
  });

  it("fromEnv: NVM_DIR / PNPM_HOME ortamdan okunur", () => {
    const home = makeHome({ defaultAlias: "20" });
    const otherNvm = join(home, ".nvm");
    const tc = UserToolchainPath.fromEnv({ HOME: "/nonexistent", NVM_DIR: otherNvm });
    assert.equal(tc.nodeVersionFor(null), "v20.20.2");
  });

  it("parseNvmrc: ilk anlamlı satır", () => {
    assert.equal(parseNvmrc("\n\n  v26 \n"), "v26");
    assert.equal(parseNvmrc("# yalnız yorum\n"), "");
    assert.equal(SYSTEM_DEFAULT_PATH.split(":").includes("/usr/bin"), true);
  });
});

describe("Çıplak systemd PATH'iyle doğan süreç kullanıcı araçlarını görür", () => {
  function fakeTool(dir, name, output) {
    mkdirSync(dir, { recursive: true });
    const file = join(dir, name);
    writeFileSync(file, `#!/bin/sh\necho ${output}\n`);
    chmodSync(file, 0o755);
  }

  it("node -v → .nvmrc sürümü, pnpm -v ve uv --version çalışır", () => {
    const home = makeHome({ defaultAlias: "26", pnpm: true, localBin: true });
    fakeTool(join(home, ".nvm", "versions", "node", "v20.20.2", "bin"), "node", "v20.20.2");
    fakeTool(join(home, ".nvm", "versions", "node", "v26.13.1", "bin"), "node", "v26.13.1");
    fakeTool(join(home, ".local", "share", "pnpm"), "pnpm", "10.0.0");
    fakeTool(join(home, ".local", "bin"), "uv", "uv-0.9.0");
    writeFileSync(join(home, "proj", ".nvmrc"), "20\n");

    const cwd = join(home, "proj");
    const env = new UserToolchainPath({ home }).apply({ PATH: BARE_SYSTEMD_PATH, HOME: home }, cwd);
    const run = (cmd) => execFileSync("/bin/sh", ["-c", cmd], { cwd, env, encoding: "utf-8" }).trim();
    assert.equal(run("node -v"), "v20.20.2");
    assert.equal(run("pnpm -v"), "10.0.0");
    assert.equal(run("uv --version"), "uv-0.9.0");
    // .nvmrc'siz dizinde nvm default'u
    const envDefault = new UserToolchainPath({ home }).apply({ PATH: BARE_SYSTEMD_PATH, HOME: home }, home);
    assert.equal(execFileSync("/bin/sh", ["-c", "node -v"], { cwd: home, env: envDefault, encoding: "utf-8" }).trim(), "v26.13.1");
  });
});
