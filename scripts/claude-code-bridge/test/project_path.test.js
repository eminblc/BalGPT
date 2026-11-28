/**
 * EXEC-ENGINE-PATHPOLICY-1 — `/query`'nin proje dizini denetimi ProjectPathPolicy'ye taşındı.
 *
 * Gerçek dosya sistemiyle (geçici dizin + symlink'ler) sınanır:
 *   1. eşitlik — taşımadan önceki satır içi `/query` kuralı (aşağıda referans kopya)
 *      ile ortak modül, dize girdilerin tamamında aynı sonucu (gerçek yol ya da hata
 *      metni) verir; CMD-PROJ-MERGE-1 fallback'i için de aynı,
 *   2. `/query` için kabul edilen ve reddedilen yollar,
 *   3. bağlantı — server.js `/query` ve `/engine/query` aynı politika örneğini kullanır,
 *      satır içi kopya geri gelmez,
 *   4. EXEC-ENGINE-PATH-REALPATH-1 — aktif proje fallback'inde gerçek yol da izinli kök
 *      altında olmalı: eski kural + bilinçli tek sıkılaştırma (üst bileşen bağıyla kaçış),
 *   5. EXEC-ENGINE-PATH-ISDIR-1 — iki girişte de gerçek yol bir dizin olmalı (dosya ve
 *      dosyayı gösteren bağ reddedilir). Eşitlik ağacında dosya yoktur; bu sıkılaştırma
 *      ayrı bölümde sınanır.
 */

import { after, before, describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  existsSync, lstatSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { PathError, ProjectPathPolicy, missingRequiredProjectPath } from "../_project_path.js";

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

// EXEC-ENGINE-PATH-REALPATH-1: eski kuralın kabul ettiği yol, gerçek yolu da izinli
// kök altındaysa kabul edilir (sıkılaştırma bu tek koşuldur; dönen yol değişmez).
function realpathTightened(accepted, roots) {
  if (!accepted) return "";
  const real = realpathSync(accepted);
  return roots.some((root) => (real + "/").startsWith(root)) ? accepted : "";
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
  symlinkSync(outside, join(root, "up-link"));                 // kök İÇİNDEKİ bağ, hedef kök dışında
  mkdirSync(join(outside, "deep"), { recursive: true });
  mkdirSync(join(projects, "app", "child"), { recursive: true });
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
    escapeViaParentLink: join(root, "up-link", "deep"),       // son bileşen bağ değil, üst bileşen kaçırıyor
    innerChild: join(root, "inner", "child"),                 // üst bileşen bağ, hedef kök içinde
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
        assert.equal(current.ok ? current.path : "", realpathTightened(legacyActive(input, roots), roots), `fark: ${name} (${input})`);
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
    assert.deepEqual(policyWith(projects).resolveActiveProject(p.sub), { ok: true, path: p.sub });
  });

  it("aktif proje: üst bileşeni kök içine giden bağ olan yol kabul, yol çözülmeden döner", () => {
    assert.deepEqual(policyWith(projects).resolveActiveProject(p.innerChild), { ok: true, path: p.innerChild });
  });

  it("aktif proje: kök bir bağın altındaysa meşru proje yine kabul (kökler de çözülür)", () => {
    const aliasRoot = join(base, "root-alias");
    if (!existsSync(aliasRoot)) symlinkSync(root, aliasRoot);
    const policy = new ProjectPathPolicy({ rootDir: aliasRoot });
    assert.deepEqual(policy.resolveActiveProject(join(aliasRoot, "sub")), { ok: true, path: join(aliasRoot, "sub") });
    assert.deepEqual(policy.resolveActiveProject(join(aliasRoot, "up-link", "deep")), { ok: false });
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

  it("aktif proje: üst bileşendeki bağla kök dışına kaçış reddedilir (EXEC-ENGINE-PATH-REALPATH-1)", () => {
    const policy = policyWith(projects);
    // Eski kural bunu kabul ediyordu: son bileşen bağ değil, resolve() edilmiş yol kök altında.
    assert.equal(legacyActive(p.escapeViaParentLink, legacyAllowedRoots(root, projects)), p.escapeViaParentLink);
    assert.deepEqual(policy.resolveActiveProject(p.escapeViaParentLink), { ok: false });
    // Açık project_path yolu zaten realpath ile reddediyordu.
    assert.deepEqual(policy.resolve(p.escapeViaParentLink), { ok: false, error: PathError.OUTSIDE });
  });

  it("aktif proje: çözülemeyen gerçek yol reddedilir", () => {
    const policy = new ProjectPathPolicy({
      rootDir: root,
      projectsDir: projects,
      fs: { realpath: () => { throw new Error("ELOOP"); } },
    });
    assert.deepEqual(policy.resolveActiveProject(p.app), { ok: false });
  });

  it("aktif proje: symlink (kök içinde kalsa da) ve kök dışı reddedilir", () => {
    const policy = policyWith(projects);
    assert.equal(policy.resolveActiveProject(p.inner).ok, false);
    assert.equal(policy.resolveActiveProject(p.escape).ok, false);
    assert.equal(policy.resolveActiveProject(p.outside).ok, false);
  });
});

describe("proje yolu yalnız dizin (EXEC-ENGINE-PATH-ISDIR-1)", () => {
  let file;
  let fileLink;
  let fileUnderLinkedParent;

  before(() => {
    file = join(root, "note.txt");
    writeFileSync(file, "");
    fileLink = join(root, "note-link");
    symlinkSync(file, fileLink);                                   // kök içindeki dosyayı gösteren bağ
    writeFileSync(join(projects, "app", "readme.md"), "");
    fileUnderLinkedParent = join(root, "inner", "readme.md");      // üst bileşen bağ, son bileşen dosya
  });

  it("açık project_path: dosya ve dosyayı gösteren bağ NOT_DIRECTORY ile reddedilir", () => {
    const policy = policyWith(projects);
    for (const input of [file, fileLink, fileUnderLinkedParent]) {
      assert.deepEqual(policy.resolve(input), { ok: false, error: PathError.NOT_DIRECTORY }, input);
    }
  });

  it("açık project_path: kök dışındaki dosya önce kök denetimine takılır (OUTSIDE)", () => {
    const secret = join(outside, "secret.txt");
    if (!existsSync(secret)) writeFileSync(secret, "");
    assert.deepEqual(policyWith(projects).resolve(secret), { ok: false, error: PathError.OUTSIDE });
  });

  it("aktif proje: dosya, dosyayı gösteren bağ ve bağlı üst bileşen altındaki dosya reddedilir", () => {
    const policy = policyWith(projects);
    for (const input of [file, fileLink, fileUnderLinkedParent]) {
      assert.deepEqual(policy.resolveActiveProject(input), { ok: false }, input);
    }
  });

  it("dizin denetimi hata verirse (yarış, izin) yol reddedilir", () => {
    const policy = new ProjectPathPolicy({
      rootDir: root,
      projectsDir: projects,
      fs: { isDirectory: () => { throw new Error("EACCES"); } },
    });
    assert.deepEqual(policy.resolve(p.app), { ok: false, error: PathError.NOT_DIRECTORY });
    assert.deepEqual(policy.resolveActiveProject(p.app), { ok: false });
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

describe("EXEC-BRIDGE-ROOTS-1: executor isteği aktif proje yedeğine düşmez", () => {
  it("require_project_path=true ve yol yok → eksik sayılır (400 REQUIRED)", () => {
    assert.equal(missingRequiredProjectPath({ require_project_path: true }), true);
    assert.equal(missingRequiredProjectPath({ require_project_path: true, project_path: "" }), true);
  });

  it("yol varsa ya da bayrak yoksa/true değilse eski davranış (yedek serbest)", () => {
    assert.equal(missingRequiredProjectPath({ require_project_path: true, project_path: "/x" }), false);
    assert.equal(missingRequiredProjectPath({}), false);
    assert.equal(missingRequiredProjectPath({ require_project_path: "true" }), false);
    assert.equal(missingRequiredProjectPath(), false);
  });

  it("server.js /query denetimi fallback'ten ÖNCE yapar ve REQUIRED döner", () => {
    const src = readFileSync(join(__dirname, "..", "server.js"), "utf-8");
    const start = src.indexOf('app.post("/query"');
    const body = src.slice(start, src.indexOf("\napp.post(", start + 1));
    const guard = body.indexOf("missingRequiredProjectPath({ project_path, require_project_path })");
    assert.ok(guard > 0, "/query'de zorunlu yol denetimi yok");
    assert.ok(guard < body.indexOf("resolveActiveProject("), "denetim aktif proje yedeğinden sonra");
    assert.match(body.slice(guard, guard + 200), /PathError\.REQUIRED/);
  });

  it("PROJECTS_DIRS env'i politikaya verilir", () => {
    const src = readFileSync(join(__dirname, "..", "server.js"), "utf-8");
    assert.match(src, /process\.env\.PROJECTS_DIRS/);
    assert.match(src, /projectsDirs: PROJECTS_DIRS/);
  });

  it("roots: PROJECTS_DIR + PROJECTS_DIRS birleşir, tekrar atılır", () => {
    const policy = new ProjectPathPolicy({ rootDir: "/r", projectsDir: "/p", projectsDirs: "/q:/p,/r" });
    assert.deepEqual(policy.roots, ["/r", "/p", "/q"]);
  });
});
