/**
 * RCC-CTXBUG-1 — Bridge'in istek-kapsamlı (request-scoped) proje bağlamı.
 *
 * Sorun (bkz. docs/guides/remote-cc-api.md §14): `/query`'ye gönderilen
 * `project_path` yalnızca Claude Code CLI alt-sürecinin `cwd`'sini ayarlıyordu;
 * init_prompt'a giren proje kimliği (`agentIntro`, `coreFilesSection`) ve
 * "Bu Görev İçin İlgili Dosyalar" eşlemesi (`.claude-routes.json`) ise HER ZAMAN
 * `data/active_context.json`'daki global `active_project`ten türetiliyordu.
 * Sonuç: remote_cc'den `project_id=X` ile gelen çağrı, doğru dizinde ama başka
 * bir projenin (çoğu zaman 99-root'un) kimliğiyle çalışıyordu.
 *
 * Sorumluluk ayrımı (SRP):
 *   - ProjectContextResolver → HANGİ proje? (istekteki açık `project_path` mi,
 *     yoksa `active_context.json`'daki global `active_project` mi)
 *   - ProjectPromptSections  → seçilen projeye göre init_prompt parçalarını üret
 *     (agentIntro / coreFilesSection / workDir / .claude-routes.json yolu)
 *
 * Öncelik kuralı: istekte AÇIK bir `project_path` varsa o kazanır; yoksa eski
 * `active_context.json` davranışına düşülür. `project_path` göndermeyen çağıranlar
 * (WhatsApp/Telegram'ın proje seçmediği durum, scheduler, web chat) bu değişiklikten
 * etkilenmez — bkz. test/project_context.test.js "fallback" senaryoları.
 *
 * Neden ayrı dosya: server.js `/restart` kritik zincirinin parçası (bkz. CLAUDE.md)
 * ve `app.listen()` yan etkisi olmadan import edilemediği için bu mantık orada
 * gömülü kaldığı sürece test edilemiyordu. Ayrı modül hem OCP'ye uygun (mevcut
 * fonksiyonu büyütmek yerine yeni birim) hem `node --test` ile doğrudan test
 * edilebilir.
 */

import { existsSync, lstatSync, readFileSync, realpathSync, statSync } from "fs";
import { basename, join, resolve } from "path";

const CLAUDE_MD_FILE = "CLAUDE.md";
const ROUTES_FILE    = ".claude-routes.json";

/**
 * İki yol aynı dizini mi gösteriyor? Symlink katmanları çözülerek karşılaştırılır;
 * çözülemezse (yol yoksa) string normalizasyonuna düşülür.
 * Gerekçe: `/query` gelen `project_path`'i realpathSync ile kanonikleştiriyor,
 * `active_context.json`'daki yol ise ham yazılmış olabilir — kanonikleştirmeden
 * karşılaştırmak "aynı proje"yi "farklı proje" sanmaya yol açardı.
 */
function isSamePath(a, b) {
  if (!a || !b) return false;
  const norm = (p) => {
    const abs = resolve(p);
    try { return realpathSync(abs); } catch { return abs; }
  };
  return norm(a) === norm(b);
}

/** Dizindeki CLAUDE.md içeriğini döndürür; yoksa veya symlink ise "" (güvenlik). */
function readProjectClaudeMd(projectPath) {
  try {
    const claudeMdPath = join(projectPath, CLAUDE_MD_FILE);
    if (!existsSync(claudeMdPath)) return "";
    // Symlink'lenmiş CLAUDE.md ile keyfi dosya okutma girişimi — içerik atlanır.
    if (lstatSync(claudeMdPath).isSymbolicLink()) return "";
    return readFileSync(claudeMdPath, "utf-8");
  } catch {
    return "";
  }
}

export class ProjectContextResolver {
  /**
   * @param {{rootDir: string}} deps rootDir: 99-root kökü (server.js ROOT_DIR).
   *   Bir "proje" DEĞİLDİR: açıkça bu yol istenirse ana ajan kimliği kullanılır.
   */
  constructor({ rootDir }) {
    this.rootDir = rootDir;
  }

  /**
   * active_context.json'dan proje bilgisi okur (eski server.js::readActiveProjectInfo —
   * davranışı birebir korunmuştur).
   * CMD-PROJ-MERGE-1: tek state alanı `active_project`; `active_root_project`
   * yalnızca henüz migrate olmamış dosyalar için okuma fallback'i.
   * @returns {{id, name, path, claudeMd}|null}
   */
  fromContext(ctx) {
    try {
      const proj = ctx?.active_project || ctx?.active_root_project;
      if (!proj?.path) return null;
      const claudeMdPath = join(proj.path, CLAUDE_MD_FILE);
      if (!existsSync(claudeMdPath)) return { id: proj.id, name: proj.name, path: proj.path, claudeMd: "" };
      if (lstatSync(claudeMdPath).isSymbolicLink()) return null;
      return {
        id:       proj.id,
        name:     proj.name,
        path:     proj.path,
        claudeMd: readFileSync(claudeMdPath, "utf-8"),
      };
    } catch {
      return null;
    }
  }

  /**
   * Açık bir dizinden proje bilgisi üretir. Proje DB'si Bridge'de yok; `id`/`name`
   * dizin adından türetilir (proje dizinleri zaten slug ile adlandırılıyor).
   * Var olmayan / dizin olmayan yol → null: runClaude() de böyle bir yolda
   * cwd'yi ROOT_DIR'a düşürüyor (server.js), kimlik de aynı şekilde köke düşsün.
   * @returns {{id, name, path, claudeMd}|null}
   */
  fromPath(projectPath) {
    try {
      if (!projectPath) return null;
      const abs = resolve(projectPath);
      if (!existsSync(abs) || !statSync(abs).isDirectory()) return null;
      const name = basename(abs);
      return { id: name, name, path: abs, claudeMd: readProjectClaudeMd(abs) };
    } catch {
      return null;
    }
  }

  /**
   * İstek için geçerli projeyi belirler.
   *
   * @param {object|null} ctx active_context.json içeriği
   * @param {string} explicitProjectPath istekte AÇIKÇA gelen `project_path`
   *   (doğrulanmış/kanonik hâli). `/query`'nin CMD-PROJ-MERGE-1 fallback'iyle
   *   active_context'ten türetilen yol buraya GEÇİRİLMEZ — aksi hâlde "açık istek"
   *   ile "global bağlam" ayrımı kaybolurdu.
   * @returns {{project: ({id,name,path,claudeMd}|null), requestScoped: boolean}}
   *   requestScoped=true → proje bu isteğe özgü seçildi (global bağlamdan değil);
   *   project=null && requestScoped=true → istek açıkça kökü hedefliyor (ana ajan).
   */
  resolve(ctx, explicitProjectPath = "") {
    const fromCtx = this.fromContext(ctx);

    // Açık bir project_path yok → eski davranış: global active_project.
    if (!explicitProjectPath) return { project: fromCtx, requestScoped: false };

    // Açık yol zaten global aktif projeyle aynı → context kaydını kullan:
    // orada gerçek proje adı/id'si var (dizin adından türetilmiş hâlinden iyi),
    // ve init_prompt WhatsApp kanalındakiyle birebir aynı kalır.
    if (fromCtx && isSamePath(fromCtx.path, explicitProjectPath)) {
      return { project: fromCtx, requestScoped: false };
    }

    // Açıkça kök isteniyor (remote_cc `/chat` project_id'siz çağrılarda _ROOT_DIR
    // gönderir) → ana ajan kimliği. Global aktif projeye DÜŞÜLMEZ: bu çağrının
    // amacı zaten global bağlamdan izole olmak (RCC-CHAT-PROJECT-1).
    if (isSamePath(explicitProjectPath, this.rootDir)) {
      return { project: null, requestScoped: true };
    }

    return { project: this.fromPath(explicitProjectPath), requestScoped: true };
  }
}

export class ProjectPromptSections {
  /** @param {{rootDir: string}} deps */
  constructor({ rootDir }) {
    this.rootDir = rootDir;
  }

  /**
   * Seçilen projeye göre init_prompt'un proje-bağımlı parçalarını üretir.
   * Metinler server.js'ten birebir taşınmıştır — proje YOKKEN çıktı, bu değişiklik
   * öncesiyle karakter karakter aynıdır.
   * @param {{id,name,path,claudeMd}|null} project
   */
  build(project) {
    // PERF-OPT-5: aktif proje varken tam root CLAUDE.md gereksiz; base prompt
    // kritik tüm kuralları barındırıyor, proje CLAUDE.md'si project'ten geliyor.
    const hasProject = !!(project?.path);
    const workDir = hasProject ? project.path : this.rootDir;
    // Context routes: proje aktifse o projenin .claude-routes.json'u
    const contextRoutesPath = join(workDir, ROUTES_FILE);

    // Ajan rolü ve proje kök dizini: proje aktifse o projenin ajanı gibi davran
    const agentIntro = hasProject
      ? `Sen **${project.name}** projesinin AI ajanısın. Claude Code CLI üzerinden çalışıyorsun.
Proje kök dizini: ${workDir}
**ÖNEMLİ:** Tüm dosya okuma/yazma/düzenleme işlemleri yalnızca bu dizinde yapılmalı. Başka projelere veya dizinlere dokunma. Kullanıcı "backlog", "CLAUDE.md", "BACKLOG.md" gibi dosyaları sorduğunda bu dizindeki dosyaları kullan.`
      : `Sen kişisel AI ajanısın. Claude Code CLI üzerinden çalışıyorsun.
Proje kök dizini: ${this.rootDir}`;

    // Temel dosyalar: proje aktifse o projeye göre
    const coreFilesSection = hasProject
      ? `## Temel Dosyalar (${project.name} projesi)
- \`${workDir}/CLAUDE.md\`       → Proje kuralları
- \`${workDir}/BACKLOG.md\`      → Açık iş listesi
- Tüm değişiklikler **yalnızca** \`${workDir}\` dizininde yapılmalı`
      : `## Temel Dosyalar
- CLAUDE.md              → Proje kuralları
- BACKLOG.md             → Açık iş listesi
- GUARDRAILS.md          → Yasak komutlar listesi
- scripts/backend/       → FastAPI uygulaması
- outputs/logs/          → Loglar`;

    return { hasProject, workDir, contextRoutesPath, agentIntro, coreFilesSection };
  }
}
