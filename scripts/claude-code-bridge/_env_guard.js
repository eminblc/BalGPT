/**
 * EXEC-ENV-GUARD-1 — Bare (tek-atımlı, sahipsiz) oturumlarda `.env` dosyalarına
 * erişimi kodla kapatır.
 *
 * ## Neden
 *
 * `.env` yasağı bugüne kadar yalnız `buildInitPrompt()`'un KESİN YASAKLAR
 * bloğundaydı. `bare=true` çağrılar init prompt'u hiç almaz (PERF-INIT-1);
 * bugün bu yolu yalnız backlog executor kullanır (madde oturumları +
 * birleştirme ajanı). Yani insan gözetimi en az olan oturumlar yasağı hiç
 * görmüyordu. Üstelik executor
 * `bypassPermissions` ile koşar ve proje dizininde çalışır — sampleapp'da
 * `apps/api/.env` gibi gerçek sırlar taşıyan dosyaların yanında.
 *
 * ## Nasıl
 *
 * Bridge, bare oturumun CLI'sine `--settings` ile bir PreToolUse kancası verir
 * (`hooks/env_guard.mjs`). Kanca kararı bu modüldeki saf fonksiyonlardan alır:
 * dosya araçlarında yol, Bash'te komut metni incelenir; korunan bir dosyaya
 * değiniyorsa `deny` döner. Kanca kararı `bypassPermissions` kipinde de
 * geçerlidir. `permissions.deny` kuralı KULLANILMAZ: deny istisna tanımaz,
 * `.env.example` gibi sır taşımayan şablonları da kapatırdı.
 *
 * Kapsam dışı (bilinçli): uygulamanın KENDİ `.env` yüklemesi (`prisma`,
 * `dotenv`, test koşucuları) araç girdisinde dosya adı geçmediği için serbesttir
 * — yasak ajanın dosya içeriğini görmesine yöneliktir. Süreç ortamı ayrıca
 * `_spawn_env.js` beyaz listesiyle süzülür.
 */

import { basename } from "path";
import { trimTrailingChar } from "./_text.js";

/** Sır taşımayan, depoya girmesi beklenen şablon ekleri. */
const TEMPLATE_SUFFIXES = ["example", "sample", "template", "dist", "defaults"];

const GLOB_CHARS = /[*?[\]{}]/;

/**
 * Dosya adı korunan bir env dosyası mı?
 * Korunan: `.env`, `.env.<x>` (şablon ekleri hariç), `<ad>.env`, ve `.env`
 * ile başlayan glob (`.env*`). Şablon: `.env.example`, `.env.production.sample`.
 */
export function isProtectedEnvName(name) {
  if (typeof name !== "string" || name.length === 0) return false;
  const base = basename(trimTrailingChar(name, "/"));
  if (base.startsWith(".env") && GLOB_CHARS.test(base)) return true;
  const lastSegment = base.split(".").pop().toLowerCase();
  if (base === ".env") return true;
  if (base.startsWith(".env.")) return !TEMPLATE_SUFFIXES.includes(lastSegment);
  if (/^[A-Za-z0-9_][^/]*\.env$/.test(base)) return true;
  return false;
}

/** Kabuk komutunun herhangi bir sözcüğü korunan env dosyasına değiniyor mu? */
export function commandTouchesEnvFile(command) {
  if (typeof command !== "string" || command.length === 0) return false;
  return command
    .split(/[\s'"`;|&<>()=,:]+/)
    .filter(Boolean)
    .some((token) => isProtectedEnvName(token));
}

const PATH_FIELDS = {
  Read: ["file_path"],
  Edit: ["file_path"],
  MultiEdit: ["file_path"],
  Write: ["file_path"],
  NotebookEdit: ["notebook_path"],
  Grep: ["path", "glob"],
  Glob: ["pattern"],
};

export const DENY_REASON =
  "`.env` dosyalarına erişim bu oturumda yasak (EXEC-ENV-GUARD-1): okuma, yazma, " +
  "listeleme ve kabukta değinme dahil. Değer gerekiyorsa `.env.example`'a ya da " +
  "kodun yapılandırma okuyan yerine bak; ortam değişkeni eklemek/değiştirmek gerekiyorsa " +
  "bunu yapma, sahibine bırakılacak not olarak yaz.";

/**
 * Araç çağrısı korunan bir env dosyasına dokunuyorsa ret gerekçesi, yoksa null.
 * @param {string} toolName
 * @param {Record<string, unknown>} toolInput
 * @returns {string|null}
 */
export function decideEnvAccess(toolName, toolInput) {
  const input = toolInput && typeof toolInput === "object" ? toolInput : {};
  if (toolName === "Bash") {
    return commandTouchesEnvFile(input.command) ? DENY_REASON : null;
  }
  const fields = PATH_FIELDS[toolName] || [];
  return fields.some((f) => isProtectedEnvName(input[f])) ? DENY_REASON : null;
}

/**
 * CLI'ye `--settings` ile verilecek ayar nesnesi.
 * @param {string} nodePath  Kancayı koşacak node yürütülebiliri (mutlak yol)
 * @param {string} hookPath  `hooks/env_guard.mjs` mutlak yolu
 */
export function buildEnvGuardSettings(nodePath, hookPath) {
  const quote = (s) => `'${String(s).replace(/'/g, `'\\''`)}'`;
  return {
    hooks: {
      PreToolUse: [
        {
          matcher: "Bash|Read|Edit|MultiEdit|Write|NotebookEdit|Grep|Glob",
          hooks: [{ type: "command", command: `${quote(nodePath)} ${quote(hookPath)}`, timeout: 10 }],
        },
      ],
    },
  };
}
