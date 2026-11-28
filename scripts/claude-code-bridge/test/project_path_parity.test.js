/**
 * EXEC-ENGINE-PATH-PARITY-1 — Bridge `ProjectPathPolicy.resolve()` ≡ Python `BridgePathPolicy.check()`.
 *
 * Ortak tablo `scripts/tests/fixtures/project_path_parity.json`; Python tarafı aynı
 * tabloyu `scripts/tests/test_bridge_path_parity.py`'de koşar. Ağaç gerçek dosya
 * sisteminde (geçici dizin + sembolik bağlar) kurulur. Ret nedeni tablodaki adla
 * (`PathError` anahtarının küçük harflisi) karşılaştırılır.
 */

import { after, before, describe, it } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { PathError, ProjectPathPolicy, parseProjectRoots } from "../_project_path.js";

const __dirname = dirname(fileURLToPath(import.meta.url));
const TABLE = JSON.parse(
  readFileSync(join(__dirname, "..", "..", "tests", "fixtures", "project_path_parity.json"), "utf-8"),
);
const REJECTION_BY_MESSAGE = new Map(Object.entries(PathError).map(([key, message]) => [message, key.toLowerCase()]));

let base;

before(() => {
  base = realpathSync(mkdtempSync(join(tmpdir(), "pathparity-")));
  const { dirs, files, symlinks } = TABLE.tree;
  for (const rel of dirs) mkdirSync(join(base, rel), { recursive: true });
  for (const rel of files) writeFileSync(join(base, rel), "");
  for (const [link, target] of Object.entries(symlinks)) symlinkSync(join(base, target), join(base, link));
});

after(() => rmSync(base, { recursive: true, force: true }));

function policyFor(config) {
  const cfg = TABLE.configs[config];
  const projectsDirs = (cfg.projects_dirs ?? []).map((rel) => join(base, rel)).join(cfg.sep ?? ":");
  return new ProjectPathPolicy({ rootDir: join(base, cfg.root), projectsDir: cfg.projects ? join(base, cfg.projects) : "", projectsDirs });
}

describe("parseProjectRoots() — ortak ayrıştırma tablosu (Python parse_project_roots ile aynı; EXEC-BRIDGE-ROOTS-1)", () => {
  for (const c of TABLE.parse_cases) {
    it(c.name, () => assert.deepEqual(parseProjectRoots(c.projects_dir, c.projects_dirs), c.expect));
  }
});

describe("ProjectPathPolicy.resolve() — ortak eşitlik tablosu (Python ile aynı karar)", () => {
  for (const c of TABLE.cases) {
    it(c.name, () => {
      const input = c.raw ? c.input : `${base}/${c.input}`;
      const result = policyFor(c.config).resolve(input);
      const decision = result.ok
        ? { expect: "ok", path: result.path }
        : { expect: REJECTION_BY_MESSAGE.get(result.error) ?? `bilinmeyen: ${result.error}` };
      const expected = c.expect === "ok" ? { expect: "ok", path: join(base, c.path) } : { expect: c.expect };
      assert.deepEqual(decision, expected, `${c.name} (${input})`);
    });
  }

  it("tablo her ret nedenini en az bir kez sınar (unresolvable hariç: dosya sisteminde kurulamaz)", () => {
    const seen = new Set(TABLE.cases.map((c) => c.expect));
    for (const name of REJECTION_BY_MESSAGE.values()) {
      if (name !== "unresolvable") assert.ok(seen.has(name), `tabloda ${name} durumu yok`);
    }
  });
});
