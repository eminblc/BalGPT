/**
 * EXEC-ENV-GUARD-1 / SEC-SKILL-P16A-010 — Bridge'in başlattığı **her** Claude
 * oturumunda sır dosyalarına erişimi kodla kapatır.
 *
 * ## Neden
 *
 * `.env` yasağı başta yalnız `buildInitPrompt()`'un KESİN YASAKLAR bloğundaydı;
 * EXEC-ENV-GUARD-1 kancayı yalnız `bare=true` oturumlara (backlog executor)
 * ekledi. Sahibin kendi oturumları (WhatsApp/Telegram `main`, web chat, rcc
 * `/chat`) da `bypassPermissions` ile koşar ve yasağı yalnız istem satırı
 * olarak görür — bir istem enjeksiyonu (PDF, web sayfası, rcc mesajı) ajanı
 * backend env dosyasını okumaya ikna ederse TOTP_SECRET / SYSTEM_PSSWRD açığa
 * çıkar ve OWNER_TOTP gerektiren her etki OWNER düzeyinde üretilebilir
 * (SEC-SKILL-P16A-010). Ayrıca systemd `EnvironmentFile=` aynı sırları
 * servislerin süreç ortamına koyar: aynı uid'deki ajan `/proc/<pid>/environ`
 * ya da `ps e` ile env dosyasına hiç değinmeden okuyabilirdi.
 *
 * ## Nasıl
 *
 * Bridge, her oturumun CLI'sine `--settings` ile bir PreToolUse kancası verir
 * (`hooks/env_guard.mjs`; argv `_cli_args.js`'te kurulur). Kanca kararı bu
 * modüldeki saf fonksiyonlardan alır: dosya araçlarında normalleştirilmiş yol,
 * Bash'te kabuk tırnak/kaçışları çözülmüş sözcükler incelenir; korunan bir
 * dosyaya (env dosyası ya da süreç ortamı) değiniyorsa `deny` döner. Kanca
 * kararı `bypassPermissions` kipinde de geçerlidir. `permissions.deny` kuralı
 * KULLANILMAZ: deny istisna tanımaz, `.env.example` gibi sır taşımayan
 * şablonları da kapatırdı.
 *
 * ## Sınır (bilinçli)
 *
 * Bu bir **kaza / enjeksiyon frenidir, güvenlik sınırı değildir**: ajanla sırlar
 * aynı uid'de durduğu sürece kabukta dolaylı yollar (`open(".e"+"nv")`,
 * değişkenle kurulan yol, başka bir betiğin okuması) metin incelemesiyle
 * kapatılamaz. Gerçek sınır ajanı sırlara erişimi olmayan ayrı bir uid'de
 * koşturmak + `ProtectProc=invisible` + sırları `LoadCredential=` ile vermektir
 * (sahip kararı, SEC-SKILL-P16A-010 notu).
 *
 * Kapsam dışı: uygulamanın KENDİ env yüklemesi (`prisma`, `dotenv`, test
 * koşucuları) araç girdisinde dosya adı geçmediği için serbesttir. CLI'nin
 * kendi süreç ortamı ayrıca `_spawn_env.js` beyaz listesiyle süzülür.
 */

import { posix } from "path";
import { trimTrailingChar } from "./_text.js";

/** Sır taşımayan, depoya girmesi beklenen şablon ekleri. */
const TEMPLATE_SUFFIXES = ["example", "sample", "template", "dist", "defaults"];

const GLOB_CHARS = /[*?[\]{}]/;

/**
 * Dosya adı korunan bir env dosyası mı?
 * Korunan: `.env`, `.env.<x>` (şablon ekleri hariç), `<ad>.env`, ve `.env`
 * ile başlayan glob (`.env*`). Şablon: `.env.example`, `.env.production.sample`.
 * Yol önce normalleştirilir (SEC-SKILL-P16A-010): `a/.env/.`, `a/b/../.env`
 * aynı dosyadır.
 */
export function isProtectedEnvName(name) {
  if (typeof name !== "string" || name.length === 0) return false;
  const base = posix.basename(trimTrailingChar(posix.normalize(name), "/"));
  if (base.startsWith(".env") && GLOB_CHARS.test(base)) return true;
  const lastSegment = base.split(".").pop().toLowerCase();
  if (base === ".env") return true;
  if (base.startsWith(".env.")) return !TEMPLATE_SUFFIXES.includes(lastSegment);
  if (/^[A-Za-z0-9_][^/]*\.env$/.test(base)) return true;
  return false;
}

/**
 * Süreç ortamı dosyası mı? (`/proc/<pid>/environ`, `/proc/self/task/N/environ`,
 * glob'lu `/proc` yolları). systemd `EnvironmentFile=` env dosyasını servislerin
 * ortamına koyduğu için bunlar env dosyasıyla aynı sırları taşır.
 */
export function isProcessEnvironPath(path) {
  if (typeof path !== "string" || path.length === 0) return false;
  const norm = posix.normalize(path);
  return /^\/proc(\/|$)/.test(norm) && /(^|\/)[^/]*environ[^/]*$/.test(norm);
}

/** Dosya aracının yol alanı korunan bir dosyayı gösteriyor mu? */
export function isProtectedPath(path) {
  return isProtectedEnvName(path) || isProcessEnvironPath(path);
}

const SHELL_BLANKS = new Set([" ", "\t", "\n"]);
const SHELL_OPERATORS = new Set([";", "|", "&", "<", ">", "(", ")"]);
const DQ_ESCAPABLE = new Set(["$", "`", "\"", "\\", "\n"]);

/**
 * Komut metnini kabuk sözcüklerine böler; tırnakları ve kaçışları kabuğun
 * yaptığı gibi çözer (`.e""nv`, `\.env`, `'.env'` → `.env`). Tam bir kabuk
 * ayrıştırıcısı değildir: genişletme (`$X`, `$(…)`) yapılmaz. Tırnaksız
 * işleçler (`;`, `|`, `&`, `<`, `>`, `(`, `)`) tek karakterlik ayrı sözcük
 * olarak döner — komut sınırını görmek için.
 * @param {string} command
 * @returns {string[]}
 */
export function shellWords(command) {
  const words = [];
  let cur = "";
  let started = false;
  let quote = "";
  for (let i = 0; i < command.length; i++) {
    const ch = command[i];
    if (quote === "'") {
      if (ch === "'") quote = ""; else cur += ch;
    } else if (quote === "\"") {
      if (ch === "\"") quote = "";
      else if (ch === "\\" && DQ_ESCAPABLE.has(command[i + 1])) cur += command[++i];
      else cur += ch;
    } else if (ch === "'" || ch === "\"") {
      quote = ch;
      started = true;
    } else if (ch === "\\" && i + 1 < command.length) {
      cur += command[++i];
      started = true;
    } else if (SHELL_BLANKS.has(ch) || SHELL_OPERATORS.has(ch)) {
      if (started) words.push(cur);
      if (SHELL_OPERATORS.has(ch)) words.push(ch);
      cur = "";
      started = false;
    } else {
      cur += ch;
      started = true;
    }
  }
  if (started) words.push(cur);
  return words;
}

/** BSD sözdizimli `ps e…` (tiresiz, `e` içeren seçenek) süreçlerin ortamını basar. */
function psShowsEnvironment(words) {
  for (let i = 0; i < words.length; i++) {
    if (posix.basename(words[i]) !== "ps") continue;
    for (const opt of words.slice(i + 1)) {
      if (SHELL_OPERATORS.has(opt) || !/^-?[A-Za-z]+$/.test(opt)) break;
      if (opt.startsWith("-")) continue;
      if (opt.includes("e")) return true;
    }
  }
  return false;
}

/**
 * Kabuk komutu korunan bir dosyaya değiniyor mu? Sözcükler tırnak/kaçış
 * çözüldükten sonra bir kez daha ayırıcılara bölünür (`open(".env")` gibi
 * gömülü yollar için). `/proc` ile `environ` aynı komutta geçiyorsa
 * (`cd /proc/1 && cat environ`, `/proc/$(pgrep node)/environ`) süreç ortamı
 * okuması sayılır.
 */
export function commandTouchesEnvFile(command) {
  if (typeof command !== "string" || command.length === 0) return false;
  const words = shellWords(command);
  const pieces = words.flatMap((w) => w.split(/[\s'"`;|&<>()=,:]+/)).filter(Boolean);
  if (pieces.some((p) => isProtectedPath(p))) return true;
  const joined = words.join(" ");
  if (/\/proc\b/.test(joined) && joined.includes("environ")) return true;
  return psShowsEnvironment(words);
}

const PATH_FIELDS = {
  Read: ["file_path"],
  Edit: ["file_path"],
  MultiEdit: ["file_path"],
  Write: ["file_path"],
  NotebookEdit: ["notebook_path"],
  Grep: ["path", "glob"],
  Glob: ["pattern", "path"],
};

export const DENY_REASON =
  "`.env` dosyalarına ve süreç ortamına (`/proc/*/environ`, `ps e`) erişim bu oturumda " +
  "yasak (EXEC-ENV-GUARD-1, SEC-SKILL-P16A-010): okuma, yazma, listeleme ve kabukta " +
  "değinme dahil. Değer gerekiyorsa `.env.example`'a ya da " +
  "kodun yapılandırma okuyan yerine bak; ortam değişkeni eklemek/değiştirmek gerekiyorsa " +
  "bunu yapma, sahibine bırakılacak not olarak yaz.";

const isUnderProc = (p) => typeof p === "string" && /^\/proc(\/|$)/.test(posix.normalize(p));

/**
 * Araç çağrısı korunan bir dosyaya dokunuyorsa ret gerekçesi, yoksa null.
 * @param {string} toolName
 * @param {Record<string, unknown>} toolInput
 * @returns {string|null}
 */
export function decideEnvAccess(toolName, toolInput) {
  const input = toolInput && typeof toolInput === "object" ? toolInput : {};
  if (toolName === "Bash") {
    return commandTouchesEnvFile(input.command) ? DENY_REASON : null;
  }
  // `/proc` altında Grep/Glob, `glob: "environ"` gibi ayrı bir alanla ortamları tarayabilir.
  if ((toolName === "Grep" || toolName === "Glob") && isUnderProc(input.path)) return DENY_REASON;
  const fields = PATH_FIELDS[toolName] || [];
  return fields.some((f) => isProtectedPath(input[f])) ? DENY_REASON : null;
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
          // onFailure "block": kanca çökerse ya da 10 sn'yi aşarsa CLI aracı ÇALIŞTIRMAZ
          // (yoksa fail-open — CCA-HOOK-ONFAILURE-1; alanı CLI >= 2.1.295 tanır, bağımlılık 2.1.296).
          hooks: [{ type: "command", command: `${quote(nodePath)} ${quote(hookPath)}`, timeout: 10, onFailure: "block" }],
        },
      ],
    },
  };
}
