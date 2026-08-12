/**
 * RCC-CTXBUG-1 — istek kapsamlı (request-scoped) proje bağlamı testleri.
 *
 * Çalıştırma:  node --test scripts/claude-code-bridge/test/
 * Bağımlılık yok (yalnızca node:test + node:assert) — npm install gerektirmez.
 *
 * İki senaryo bu dosyanın ana konusudur:
 *   (a) explicit → istekte `project_path` varsa init_prompt O projeye ait olmalı,
 *   (b) fallback → `project_path` yoksa init_prompt eskisi gibi
 *       active_context.json'daki global active_project'e ait olmalı.
 */

import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync, symlinkSync, realpathSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { readFileSync } from "node:fs";

import { ProjectContextResolver, ProjectPromptSections } from "../_project_context.js";

const __dirname = dirname(fileURLToPath(import.meta.url));

// ── Test fixture: gerçek dizinler (fs davranışı mock'lanmıyor) ───────────────
let TMP, ROOT_DIR, PROJ_A, PROJ_B, PROJ_NO_MD, PROJ_SYMLINK_MD;
let resolver, sections;

before(() => {
  TMP = realpathSync(mkdtempSync(join(tmpdir(), "rcc-ctxbug-")));
  ROOT_DIR        = join(TMP, "99-root");
  PROJ_A          = join(TMP, "projects", "alpha-app");
  PROJ_B          = join(TMP, "projects", "beta-app");
  PROJ_NO_MD      = join(TMP, "projects", "no-claude-md");
  PROJ_SYMLINK_MD = join(TMP, "projects", "symlinked-md");
  [ROOT_DIR, PROJ_A, PROJ_B, PROJ_NO_MD, PROJ_SYMLINK_MD].forEach(d => mkdirSync(d, { recursive: true }));

  writeFileSync(join(ROOT_DIR, "CLAUDE.md"), "# 99-root kuralları\n");
  writeFileSync(join(ROOT_DIR, ".claude-routes.json"), "{}");
  writeFileSync(join(PROJ_A, "CLAUDE.md"), "# alpha-app kuralları\n");
  writeFileSync(join(PROJ_B, "CLAUDE.md"), "# beta-app kuralları\n");
  writeFileSync(join(PROJ_B, ".claude-routes.json"), "{}");
  // Gizli dosyayı CLAUDE.md gibi gösteren symlink — içeriği okunmamalı
  writeFileSync(join(TMP, "gizli.txt"), "SIZMAMALI");
  symlinkSync(join(TMP, "gizli.txt"), join(PROJ_SYMLINK_MD, "CLAUDE.md"));

  resolver = new ProjectContextResolver({ rootDir: ROOT_DIR });
  sections = new ProjectPromptSections({ rootDir: ROOT_DIR });
});

after(() => { rmSync(TMP, { recursive: true, force: true }); });

const ctxWith = (path, name, id) => ({
  active_project: { id, name, path },
  last_actions: [{ ts: "2026-08-13T00:00:00+03:00", summary: "test", tool: "Bash" }],
});

// ── (b) FALLBACK — project_path GÖNDERMEYEN çağrılar (WhatsApp/Telegram/web) ──

describe("fallback: project_path yok → eski active_context.json davranışı", () => {
  it("global aktif proje varsa init_prompt o projeye ait olur", () => {
    const ctx = ctxWith(PROJ_A, "Alpha App", "alpha-app");
    const { project, requestScoped } = resolver.resolve(ctx, "");

    assert.equal(requestScoped, false, "global bağlamdan gelen proje request-scoped sayılmamalı");
    assert.equal(project.path, PROJ_A);
    assert.equal(project.name, "Alpha App", "context'teki gerçek proje adı korunmalı");
    assert.equal(project.id, "alpha-app");
    assert.match(project.claudeMd, /alpha-app kuralları/);

    const s = sections.build(project);
    assert.equal(s.hasProject, true);
    assert.equal(s.workDir, PROJ_A);
    assert.equal(s.contextRoutesPath, join(PROJ_A, ".claude-routes.json"));
    assert.match(s.agentIntro, /Sen \*\*Alpha App\*\* projesinin AI ajanısın/);
    assert.match(s.coreFilesSection, /## Temel Dosyalar \(Alpha App projesi\)/);
  });

  it("global aktif proje yoksa kök ajan kimliği kullanılır", () => {
    const { project, requestScoped } = resolver.resolve(null, "");
    assert.equal(project, null);
    assert.equal(requestScoped, false);

    const s = sections.build(project);
    assert.equal(s.hasProject, false);
    assert.equal(s.workDir, ROOT_DIR);
    assert.equal(s.contextRoutesPath, join(ROOT_DIR, ".claude-routes.json"));
    assert.match(s.agentIntro, /Sen kişisel AI ajanısın/);
    assert.match(s.coreFilesSection, /GUARDRAILS\.md/);
  });

  it("eski active_root_project alanı hâlâ okunur (CMD-PROJ-MERGE-1 fallback)", () => {
    const ctx = { active_root_project: { id: "alpha-app", name: "Alpha App", path: PROJ_A } };
    const { project, requestScoped } = resolver.resolve(ctx, "");
    assert.equal(project.path, PROJ_A);
    assert.equal(requestScoped, false);
  });

  it("CLAUDE.md symlink ise proje yok sayılır (mevcut güvenlik davranışı korunur)", () => {
    const ctx = ctxWith(PROJ_SYMLINK_MD, "Symlinked", "symlinked-md");
    const { project } = resolver.resolve(ctx, "");
    assert.equal(project, null);
  });
});

// ── (a) EXPLICIT — istekte project_path var (remote_cc /chat -p <proje>) ─────

describe("explicit: project_path verildi → o proje önceliklidir", () => {
  it("global aktif proje BAŞKAYKEN bile istekteki proje kazanır (RCC-CTXBUG-1)", () => {
    const ctx = ctxWith(PROJ_A, "Alpha App", "alpha-app");   // global: A
    const { project, requestScoped } = resolver.resolve(ctx, PROJ_B); // istek: B

    assert.equal(requestScoped, true);
    assert.equal(project.path, PROJ_B);
    assert.equal(project.name, "beta-app");
    assert.match(project.claudeMd, /beta-app kuralları/);

    const s = sections.build(project);
    assert.equal(s.workDir, PROJ_B);
    // Bildirilen belirti: routes hint yanlış projeden geliyordu.
    assert.equal(s.contextRoutesPath, join(PROJ_B, ".claude-routes.json"));
    assert.notEqual(s.contextRoutesPath, join(ROOT_DIR, ".claude-routes.json"));
    assert.notEqual(s.contextRoutesPath, join(PROJ_A, ".claude-routes.json"));
    // Kimlik metni de A'yı değil B'yi tanımlamalı
    assert.match(s.agentIntro, /Sen \*\*beta-app\*\* projesinin AI ajanısın/);
    assert.ok(!s.agentIntro.includes("Alpha App"), "global projenin adı kimlik metnine sızmamalı");
    assert.match(s.coreFilesSection, new RegExp(`${PROJ_B}/BACKLOG\\.md`));
  });

  it("hiç global proje yokken de istekteki proje kullanılır", () => {
    const { project, requestScoped } = resolver.resolve(null, PROJ_B);
    assert.equal(requestScoped, true);
    assert.equal(project.name, "beta-app");
    assert.match(sections.build(project).agentIntro, /beta-app/);
  });

  it("istekteki yol global aktif projeyle AYNIYSA context kaydı kullanılır", () => {
    // WhatsApp kanalı (_bridge_client.py) aktif projeyi hem context'e yazar hem
    // project_path olarak gönderir — bu durumda çıktı eskisiyle birebir aynı kalmalı:
    // gerçek proje adı (dizin adı değil) ve requestScoped=false.
    const ctx = ctxWith(PROJ_A, "Alpha App", "alpha-app");
    const { project, requestScoped } = resolver.resolve(ctx, PROJ_A);
    assert.equal(requestScoped, false, "aynı proje → 'Aktif Bağlam' bölümü değişmemeli");
    assert.equal(project.name, "Alpha App", "dizin adına (alpha-app) düşülmemeli");
    assert.equal(project.id, "alpha-app");
  });

  it("sondaki eğik çizgi aynı projeyi farklı sanmaya yol açmaz", () => {
    const ctx = ctxWith(PROJ_A, "Alpha App", "alpha-app");
    const { project, requestScoped } = resolver.resolve(ctx, PROJ_A + "/");
    assert.equal(requestScoped, false);
    assert.equal(project.name, "Alpha App");
  });

  it("açıkça ROOT_DIR isteniyorsa ana ajan kimliği kullanılır, global projeye düşülmez", () => {
    // remote_cc /chat, project_id verilmediğinde _ROOT_DIR gönderir (RCC-CHAT-PROJECT-1):
    // amacı WhatsApp'ın global bağlamından izole olmak.
    const ctx = ctxWith(PROJ_A, "Alpha App", "alpha-app");
    const { project, requestScoped } = resolver.resolve(ctx, ROOT_DIR);
    assert.equal(project, null);
    assert.equal(requestScoped, true);

    const s = sections.build(project);
    assert.match(s.agentIntro, /Sen kişisel AI ajanısın/);
    assert.equal(s.contextRoutesPath, join(ROOT_DIR, ".claude-routes.json"));
  });

  it("CLAUDE.md'si olmayan proje: kimlik korunur, içerik boş", () => {
    const { project } = resolver.resolve(null, PROJ_NO_MD);
    assert.equal(project.name, "no-claude-md");
    assert.equal(project.claudeMd, "");
  });

  it("CLAUDE.md symlink ise içerik okunmaz ama kimlik korunur", () => {
    // cwd zaten bu dizin olacağı için kimliği köke düşürmek daha yanıltıcı olurdu;
    // symlink hedefinin içeriği yine de prompt'a girmez.
    const { project } = resolver.resolve(null, PROJ_SYMLINK_MD);
    assert.equal(project.name, "symlinked-md");
    assert.equal(project.claudeMd, "", "symlink hedefinin içeriği prompt'a sızmamalı");
  });

  it("var olmayan yol → kök kimliği (runClaude cwd fallback'i ile tutarlı)", () => {
    const { project, requestScoped } = resolver.resolve(null, join(TMP, "yok-boyle-bir-dizin"));
    assert.equal(project, null);
    assert.equal(requestScoped, true);
  });

  it("dosya (dizin değil) → kök kimliği", () => {
    const { project } = resolver.resolve(null, join(TMP, "gizli.txt"));
    assert.equal(project, null);
  });
});

// ── Bağlantı (wiring) — server.js gerçekten bu yolu kullanıyor mu? ───────────
// buildInitPrompt server.js içinde gömülü (app.listen yan etkisi olmadan import
// edilemiyor); bu yüzden çağrı zinciri kaynak düzeyinde doğrulanıyor. Amaç: parametre
// ileride sessizce düşerse (RCC-CTXBUG-1'in tam olarak kendisi) testin kırmızıya dönmesi.

describe("wiring: server.js /query → buildInitPrompt", () => {
  const src = readFileSync(join(__dirname, "..", "server.js"), "utf-8");

  it("explicitProjectPath snapshot'ı CMD-PROJ-MERGE-1 fallback'inden ÖNCE alınır", () => {
    const snapshotAt = src.indexOf("const explicitProjectPath = safeProjectPath;");
    const fallbackAt = src.indexOf("if (!safeProjectPath) {");
    assert.ok(snapshotAt > 0, "explicitProjectPath snapshot'ı bulunamadı");
    assert.ok(fallbackAt > 0, "CMD-PROJ-MERGE-1 fallback bloğu bulunamadı");
    assert.ok(snapshotAt < fallbackAt,
      "snapshot fallback'ten sonra alınırsa global proje 'açık istek' sanılır — RCC-CTXBUG-1 geri gelir");
  });

  it("her iki buildInitPrompt çağrısı da explicitProjectPath geçirir (ilk deneme + retry)", () => {
    // (?<!function ) → tanım satırını sayma, yalnızca çağrılar
    const calls = src.match(/(?<!function )buildInitPrompt\([^)]*\)/g) || [];
    assert.equal(calls.length, 2, `beklenen 2 çağrı, bulunan ${calls.length}`);
    calls.forEach(c => assert.ok(c.includes("explicitProjectPath"), `parametre eksik: ${c}`));
  });

  it("buildInitPrompt bu değeri resolver'a iletir", () => {
    assert.match(src, /_projectResolver\.resolve\(activeCtx, explicitProjectPath\)/);
  });

  it("proje-bağımlı prompt bölümleri _projectSections üzerinden üretilir", () => {
    assert.match(src, /_projectSections\.build\(activeProject\)/);
    assert.ok(!/const agentIntro = hasActiveProject/.test(src),
      "eski gömülü agentIntro kopyası kalmış — iki kaynak birbirinden ayrışır");
  });
});
