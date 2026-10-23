/**
 * EXEC-ENGINE-PATHPOLICY-1 — `/query`'nin proje dizini denetimi ProjectPathPolicy'ye taşındı.
 *
 * Gerçek dosya sistemiyle (geçici dizin + symlink'ler) sınanır:
 *   1. eşitlik — taşımadan önceki satır içi `/query` kuralı (aşağıda referans kopya)
 *      ile ortak modül, dize girdilerin tamamında aynı sonucu (gerçek yol ya da hata
 *      metni) verir; CMD-PROJ-MERGE-1 fallback'i için de aynı,
 *   2. `/query` için kabul edilen ve reddedilen yollar,
 *   3. bağlantı — server.js `/query` ve `/engine/query` aynı politika örneğini kullanır,
 *      satır içi kopya geri gelmez.
 */

import { after, before, describe, it } from "node:test";
import assert from "node:assert/strict";
import { existsSync, lstatSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { PathError, ProjectPathPolicy } from "../_project_path.js";

const __dirname = dirname(fileURLToPath(import.meta.url));

// ── Referans: taşımadan önceki satır içi /query kuralı (server.js, bfa1ef4) ───
function legacyAllowedRoots(rootDir, projectsDir) {
  return [resolve(rootDir) + "/", ...(projectsDir ? [resolve(projectsDir) + "/"] : [])];
}

function legacyExplicit(projectPath, roots) {
  if (projectPath.split("/").includes("..")) return { error: "Geçersiz proje dizini" };
  const resolved = resolve(projectPath);
  if (!existsSync(resolved)) return { error: "Proje dizini bulunamadı" };
  let realPath;
  try {
    realPath = realpathSync(resolved);
  } catch {
    return { error: "Proje dizini çözümlenemedi" };
  }
  if (!roots.some((root) => (realPath + "/").startsWith(root))) {
    return { error: "Proje dizini izin verilen alanın dışında" };
  }
  return { path: realPath };
}

function legacyActive(rootProjPath, roots) {
  if (rootProjPath && !rootProjPath.split("/").includes("..")) {
    const resolvedRootProj = resolve(rootProjPath);
    if (
      existsSync(resolvedRootProj) &&
      !lstatSync(resolvedRootProj).isSymbolicLink() &&
      roots.some((root) => (resolvedRootProj + "/").startsWith(root))
    ) {
      return resolvedRootProj;
    }
  }
  return "";
}

// ── Geçici ağaç ──────────────────────────────────────────────────────────────
let base;
let root;
let projects;
let outside;
const p = {};

before(() => {
  base = realpathSync(mkdtempSync(join(tmpdir(), "pathpolicy-")));
  root = join(base, "root");
  projects = join(base, "projects");
  outside = join(base, "outside");
  for (const d of [root, join(root, "sub"), projects, join(projects, "app"), outside, join(base, "root-evil")]) {
    mkdirSync(d, { recursive: true });
  }
  symlinkSync(outside, join(projects, "escape"));             // kök dışına çıkan bağ
  symlinkSync(join(projects, "app"), join(root, "inner"));    // kök içinde kalan bağ
  symlinkSync(join(base, "missing"), join(projects, "dangling"));
  symlinkSync(projects, join(base, "projects-link"));         // kök DIŞINDAKİ bağ, hedef kök içinde
  mkdirSync(join(outside, "deep"), { recursive: true });
  Object.assign(p, {
    rootItself: root,
    rootTrailing: root + "/",
    sub: join(root, "sub"),
    app: join(projects, "app"),
    appDot: join(projects, ".", "app"),
    escape: join(projects, "escape"),
    escapeDeep: join(projects, "escape", "deep"),
    inner: join(root, "inner"),
    dangling: join(projects, "dangling"),
    viaOuterLink: join(base, "projects-link", "app"),
    sibling: join(base, "root-evil"),
    outside,
    missing: join(projects, "nope"),
    dotdot: join(projects, "app") + "/../app",
    relative: "relative/dir",
  });
});

after(() => rmSync(base, { recursive: true, force: true }));

const policyWith = (projectsDir) => new ProjectPathPolicy({ rootDir: root, projectsDir });

describe("ProjectPathPolicy ≡ eski satır içi /query denetimi (gerçek dosya sistemi)", () => {
  for (const projectsDir of ["PROJECTS", ""]) {
    it(`açık project_path — PROJECTS_DIR ${projectsDir ? "ayarlı" : "boş"}`, () => {
      const dir = projectsDir ? projects : "";
      const roots = legacyAllowedRoots(root, dir);
      const policy = policyWith(dir);
      for (const [name, input] of Object.entries(p)) {
        const legacy = legacyExplicit(input, roots);
        const current = policy.resolve(input);
        const asLegacy = current.ok ? { path: current.path } : { error: current.error };
        assert.deepEqual(asLegacy, legacy, `fark: ${name} (${input})`);
      }
    });

    it(`aktif proje fallback'i — PROJECTS_DIR ${projectsDir ? "ayarlı" : "boş"}`, () => {
      const dir = projectsDir ? projects : "";
      const roots = legacyAllowedRoots(root, dir);
      const policy = policyWith(dir);
      for (const [name, input] of Object.entries({ ...p, empty: "", undef: undefined })) {
        const current = policy.resolveActiveProject(input);
        assert.equal(current.ok ? current.path : "", legacyActive(input, roots), `fark: ${name} (${input})`);
      }
    });
  }
});

describe("/query proje dizini — kabul edilen yollar", () => {
  it("izinli kök altındaki dizin ve kökün kendisi gerçek yoluyla kabul edilir", () => {
    const policy = policyWith(projects);
    assert.deepEqual(policy.resolve(p.app), { ok: true, path: p.app });
    assert.deepEqual(policy.resolve(p.rootItself), { ok: true, path: root });
    assert.deepEqual(policy.resolve(p.rootTrailing), { ok: true, path: root });
  });

  it("hedefi kök içinde kalan symlink çözülmüş gerçek yolla kabul edilir", () => {
    assert.deepEqual(policyWith(projects).resolve(p.inner), { ok: true, path: p.app });
  });

  it("aktif proje: kök altındaki symlink olmayan dizin kabul", () => {
    assert.deepEqual(policyWith(projects).resolveActiveProject(p.app), { ok: true, path: p.app });
  });
});

describe("/query proje dizini — reddedilen yollar (hata metni sözleşmedir)", () => {
  const cases = [
    ["'..' segmenti", "dotdot", PathError.INVALID],
    ["olmayan dizin", "missing", PathError.NOT_FOUND],
    ["kök dışına çıkan symlink", "escape", PathError.OUTSIDE],
    ["kök dışı symlink'in altı", "escapeDeep", PathError.OUTSIDE],
    ["kırık symlink", "dangling", PathError.NOT_FOUND],
    ["benzer adlı kardeş dizin (root-evil)", "sibling", PathError.OUTSIDE],
    ["kök dışı dizin", "outside", PathError.OUTSIDE],
  ];
  for (const [label, key, error] of cases) {
    it(label, () => assert.deepEqual(policyWith(projects).resolve(p[key]), { ok: false, error }));
  }

  it("PROJECTS_DIR boşsa yalnız ROOT_DIR izinli", () => {
    assert.deepEqual(policyWith("").resolve(p.app), { ok: false, error: PathError.OUTSIDE });
  });

  it("dize dışı project_path tür karışıklığıyla kabul edilmez", () => {
    const policy = policyWith(projects);
    for (const value of [[p.app], 42, { path: p.app }, true]) {
      assert.deepEqual(policy.resolve(value), { ok: false, error: PathError.INVALID }, JSON.stringify(value));
      assert.equal(policy.resolveActiveProject(value).ok, false);
    }
  });

  it("aktif proje: symlink (kök içinde kalsa da) ve kök dışı reddedilir", () => {
    const policy = policyWith(projects);
    assert.equal(policy.resolveActiveProject(p.inner).ok, false);
    assert.equal(policy.resolveActiveProject(p.escape).ok, false);
    assert.equal(policy.resolveActiveProject(p.outside).ok, false);
  });
});

describe("wiring: server.js /query ve /engine/query aynı ProjectPathPolicy'yi kullanır", () => {
  const src = readFileSync(join(__dirname, "..", "server.js"), "utf-8");
  const queryStart = src.indexOf('app.post("/query"');
  const queryBody = src.slice(queryStart, src.indexOf("\napp.post(", queryStart + 1));

  it("tek politika örneği kurulur ve /engine/query'ye o verilir", () => {
    assert.equal((src.match(/new ProjectPathPolicy\(/g) || []).length, 1);
    assert.match(src, /pathPolicy: _projectPathPolicy,/);
  });

  it("/query açık yolu ve aktif proje fallback'ini politikadan çözer", () => {
    assert.ok(queryStart > 0, "/query rotası bulunamadı");
    assert.match(queryBody, /_projectPathPolicy\.resolve\(project_path\)/);
    assert.match(queryBody, /_projectPathPolicy\.resolveActiveProject\(rootProjPath\)/);
  });

  it("satır içi kopya geri gelmez (realpath / izinli kök listesi /query'de yok)", () => {
    assert.ok(!/realpathSync|allowedRoots|isSymbolicLink/.test(queryBody), "satır içi dizin denetimi kalmış");
  });
});
