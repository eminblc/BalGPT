/**
 * cc_admin yapılandırması — TEK env okuma noktası.
 *
 * 99-root'un `scripts/backend/config.py::Settings` kuralının buradaki
 * karşılığı: başka hiçbir modül `process.env`e doğrudan bakmaz. Gerekçe aynı
 * (tek doğrulama noktası, test edilebilirlik, "hangi değişken nerede
 * okunuyor?" sorusunun tek cevabı) ve burada bir de üçüncüsü var: bu
 * değişkenlerin bir kısmı CLI alt sürecine BİLEREK aktarılır (hook'un
 * çalışabilmesi için), hangilerinin aktarıldığı tek yerde görülebilmeli.
 *
 * Değerler `/etc/cc-admin.env` dosyasından systemd `EnvironmentFile=` ile
 * gelir. Bu dosya SIR İÇERİR ve repoda yoktur; `deploy/cc-admin.env.example`
 * yalnızca anahtar adlarını listeler.
 *
 * FAIL-FAST: zorunlu sırlar eksikse servis BAŞLAMAZ (`assertServerConfig`).
 * Eksik sırla açılan bir root-yetkili API, kapalı bir servisten çok daha
 * kötüdür — watchdog "başlatamıyorum" diye bildirim gönderir, owner görür.
 */

import { join } from "node:path";
import { trimTrailingChar } from "./text.mjs";

const num = (value, fallback) => {
  const parsed = Number.parseInt(value ?? "", 10);
  return Number.isFinite(parsed) ? parsed : fallback;
};

const bool = (value, fallback = false) => {
  if (value === undefined || value === "") return fallback;
  return ["1", "true", "yes", "on"].includes(String(value).toLowerCase());
};

const csv = (value) => String(value ?? "").split(",").map((s) => s.trim()).filter(Boolean);

const clamp = (value, min, max) => Math.min(max, Math.max(min, value));

/**
 * PreToolUse hook'unun CLI tarafındaki zaman aşımı — `claude/settings.json`
 * `timeout` ile AYNI olmalı (test: confirm_wait.test.mjs).
 *
 * DOĞRULANAN TEHLİKE (2026-12-07, Claude Code 2.1.282; 2026-12-14'te 2.1.296 ve
 * 2.1.332'de de, `tools/cli_hook_probe.mjs`): `onFailure` yoksa zaman aşımına
 * düşen PreToolUse hook'u SIGTERM ile öldürülür ve araç ÇAĞRISI ÇALIŞIR —
 * fail-open; çöken (exit 1) hook da aynı. CLI tarafındaki kapatma
 * `claude/settings.json`daki `onFailure: "block"` + pin >= 2.1.295'tir
 * (test/cli_hook_contract.test.mjs; CCA-HOOK-ONFAILURE-1). Bu dosyadaki
 * sınır İKİNCİ hattır: hook kararını HER ZAMAN bu sınırdan
 * `HOOK_DEADLINE_MARGIN_SECONDS` önce KENDİSİ verir: onay beklemesi en çok
 * `HOOK_TIMEOUT_SECONDS - HOOK_DEADLINE_MARGIN_SECONDS` sürer, hook'un bekçi
 * zamanlayıcısı da aynı sınırda RED ile çıkar.
 */
export const HOOK_TIMEOUT_SECONDS = 2100;
export const HOOK_DEADLINE_MARGIN_SECONDS = 120;
export const MAX_CONFIRM_WAIT_SECONDS = HOOK_TIMEOUT_SECONDS - HOOK_DEADLINE_MARGIN_SECONDS;

export function loadConfig(env = process.env) {
  const stateDir = env.CC_ADMIN_STATE_DIR || "/var/lib/cc-admin";
  const logDir = env.CC_ADMIN_LOG_DIR || "/var/log/cc-admin";
  const installDir = env.CC_ADMIN_INSTALL_DIR || "/opt/cc-admin";

  return {
    // ── HTTP ────────────────────────────────────────────────────────────
    // BINDSEC: 99-root'un BINDSEC-1 kararıyla aynı — dışarıya açılan tek yol
    // cloudflared'dir, süreç asla 0.0.0.0'ı dinlemez.
    host: env.CC_ADMIN_HOST || "127.0.0.1",
    port: num(env.CC_ADMIN_PORT, 8014),
    publicUrl: trimTrailingChar(env.CC_ADMIN_PUBLIC_URL || "https://cc-admin.example.invalid", "/"),

    // ── Cloudflare Access ───────────────────────────────────────────────
    cfTeamDomain: env.CC_ADMIN_CF_TEAM_DOMAIN || "",
    cfAud: env.CC_ADMIN_CF_AUD || "",
    // YALNIZCA yerel geliştirme. Üretimde true olması, kapıyı internete
    // açık bırakmak demektir; `assertServerConfig` bunu ayrıca uyarır.
    bypassCf: bool(env.CC_ADMIN_BYPASS_CF, false),

    // ── Kimlik doğrulama (client_credentials → HS256) ───────────────────
    clientId: env.CC_ADMIN_CLIENT_ID || "",
    clientSecret: env.CC_ADMIN_CLIENT_SECRET || "",
    jwtSecret: env.CC_ADMIN_JWT_SECRET || "",
    tokenTtlMinutes: num(env.CC_ADMIN_TOKEN_TTL_MINUTES, 30),
    allowedScopes: csv(env.CC_ADMIN_ALLOWED_SCOPES || "chat,jobs:read"),

    // ── Onay jetonları ──────────────────────────────────────────────────
    confirmSecret: env.CC_ADMIN_CONFIRM_SECRET || "",
    // Bekleme kipinde bu değer ONAYDAN SONRAKİ pencere olarak kalır: onaylanmış
    // ama tüketilmemiş parmak izi en çok bu kadar yaşar (confirm.mjs redeem).
    // Eski (beklemesiz) kipte onay turunun kendi penceresidir.
    confirmTtlSeconds: num(env.CC_ADMIN_CONFIRM_TTL_SECONDS, 300),
    // CCA-CONFIRM-WAIT — BLOCK/CONFIRM'e takılan araç çağrısı REDDEDİLMEZ; hook
    // aynı çağrıda en çok bu kadar onay bekler (varsayılan 30 dk), sonra RED.
    // 0 → eski kip (hemen reddet, ajan sonra tekrar dener). Üst sınır hook'un
    // CLI zaman aşımının payla altıdır (bkz. HOOK_TIMEOUT_SECONDS) — aşan değer
    // kırpılır, aksi hâlde CLI hook'u öldürür ve araç onaysız çalışırdı.
    confirmWaitSeconds: clamp(num(env.CC_ADMIN_CONFIRM_WAIT_SECONDS, 1800), 0, MAX_CONFIRM_WAIT_SECONDS),
    confirmPollMs: clamp(num(env.CC_ADMIN_CONFIRM_POLL_MS, 1000), 10, 10_000),
    // Hook'un bekçi zamanlayıcısı: bu süre dolunca hook ne olursa olsun RED ile
    // çıkar. Yalnız AŞAĞI çekilebilir (test/teşhis); üst sınır sabittir.
    hookWatchdogSeconds: clamp(num(env.CC_ADMIN_HOOK_WATCHDOG_SECONDS, MAX_CONFIRM_WAIT_SECONDS), 1, MAX_CONFIRM_WAIT_SECONDS),

    // ── Kapı onay akışı (gate/approval.mjs, gate/idle_closer.mjs) ────────
    // VARSAYILAN KAPALI — bilinçli. Onay akışını açmak, kapıyı açma yetkisini
    // Telegram'a bağlar; Telegram (ya da ona giden ağ yolu) çöktüğünde geriye
    // yalnızca break-glass kodu kalır. owner ikinci erişim yolunu (Tailscale,
    // bkz. deploy/second-access-path.md) kurup KANITLADIKTAN sonra açacak.
    // Kapalıyken kapı bugünkü gibi davranır: `/gate/open` doğrudan açar,
    // boşta kalma kapanışı da devreye girmez.
    gateApprovalRequired: bool(env.CC_ADMIN_GATE_APPROVAL_REQUIRED, false),
    // owner'in butona basması için pencere; "Evet"ten sonra istemcinin
    // `/gate/open` çağırması için AYNI süre kadar ikinci pencere açılır.
    gateApprovalWindowSeconds: num(env.CC_ADMIN_GATE_APPROVAL_WINDOW_SECONDS, 120),
    // Boştalık tabanlı kapanış (mutlak süre DEĞİL): son GERÇEK kullanımdan
    // itibaren sayılır, çalışan job varken sayaç işlemez.
    gateIdleCloseSeconds: num(env.CC_ADMIN_GATE_IDLE_CLOSE_SECONDS, 1800),
    gateIdleTickSeconds: num(env.CC_ADMIN_GATE_IDLE_TICK_SECONDS, 30),
    // Panik kilidi gözcüsü: elle konan `DISABLED` bayrağı da çalışan işi keser
    // (gate/hard_lock_watcher.mjs). Onay akışından bağımsız, her zaman açık.
    gateHardLockTickSeconds: num(env.CC_ADMIN_GATE_HARD_LOCK_TICK_SECONDS, 2),
    // `/gate/request` kendi başına owner'in telefonunu çaldırır — genel hız
    // sınırından çok daha dar tutulur (bildirim yorgunluğu = refleks onay).
    gateRequestRatePerMinute: num(env.CC_ADMIN_GATE_REQUEST_RATE_PER_MIN, 3),
    // Break-glass: DÜZ METİN DEĞİL, scrypt hash'i (bkz. gate/break_glass.mjs).
    // Üretmek için: node bin/cc-admin-break-glass.mjs
    breakGlassHash: env.CC_ADMIN_BREAK_GLASS_HASH || "",
    breakGlassRatePerMinute: num(env.CC_ADMIN_BREAK_GLASS_RATE_PER_MIN, 3),

    // ── Giden bağlantı (bkz. net/happy_eyeballs.mjs) ─────────────────────
    // IPv4/IPv6 paralel denemesinde aileler arası bekleme. Node varsayılanı
    // 250 ms; bu makinenin v6 yolu ~1.2 sn'de yanıt verdiği için v4 rahatça
    // kazanır, v6 onarılırsa yine kullanılabilir kalır.
    connectAttemptTimeoutMs: num(env.CC_ADMIN_CONNECT_ATTEMPT_TIMEOUT_MS, 250),

    // ── Telegram (AYRI bot — 99-root'unki DEĞİL) ─────────────────────────
    telegramBotToken: env.CC_ADMIN_TELEGRAM_BOT_TOKEN || "",
    telegramChatId: env.CC_ADMIN_TELEGRAM_CHAT_ID || "",
    // Komut dinleyicisi (getUpdates): kapının API'den bağımsız ikinci kolu.
    // Kapatmak, hard kilidin TEK açma yolunu (dosyayı silmek dışında) yok
    // eder — yalnızca bilinçli olarak kapatılmalı.
    telegramCommandsEnabled: bool(env.CC_ADMIN_TELEGRAM_COMMANDS, true),
    telegramPollSeconds: num(env.CC_ADMIN_TELEGRAM_POLL_SECONDS, 30),

    // ── Yollar ──────────────────────────────────────────────────────────
    stateDir,
    logDir,
    installDir,
    approvalsDir: env.CC_ADMIN_APPROVALS_DIR || join(stateDir, "approvals"),
    // İkinci bildirim yolunun bırakma kutusu. Kurulumda root:ccadmin 0730
    // (yaz+geç, OKUMA YOK) olarak kurulur; okuyup silen taraf root'tur
    // (emergency-logs). Bkz. notify/approval_spool.mjs.
    approvalSpoolDir: env.CC_ADMIN_APPROVAL_SPOOL_DIR || join(stateDir, "approval_spool"),
    // Oturum → {client_id, ip, cf-ray} bağlamı; onay sayfasının "isteyen"
    // alanı (guard/session_context.mjs).
    sessionContextDir: env.CC_ADMIN_SESSION_CONTEXT_DIR || join(stateDir, "session_context"),
    sessionsDir: env.CC_ADMIN_SESSIONS_DIR || join(stateDir, "sessions"),
    workdir: env.CC_ADMIN_WORKDIR || join(stateDir, "workspace"),
    // Kapı durum dosyası = mevcut DISABLED bayrağı (bkz. gate/gate_service.mjs).
    disabledFlag: env.CC_ADMIN_DISABLED_FLAG || join(stateDir, "DISABLED"),
    telegramOffsetPath: env.CC_ADMIN_TELEGRAM_OFFSET_PATH || join(stateDir, "telegram_offset.json"),
    auditPath: env.CC_ADMIN_AUDIT_PATH || join(logDir, "audit.jsonl"),
    notifyQueuePath: env.CC_ADMIN_NOTIFY_QUEUE || join(stateDir, "notify_queue.jsonl"),

    // ── Günlük boyutu ───────────────────────────────────────────────────
    // Rotasyon kod içindedir (logrotate kurulumuna bağlı DEĞİL — bkz.
    // audit/rotation.mjs). Toplam üst sınır ≈ maxBytes × (keep + 1);
    // varsayılan 16 MB × 5 yedek ≈ 96 MB. `0` → rotasyon kapalı (sınırsız
    // büyüme; yalnızca bilinçli olarak seçilmeli).
    auditMaxBytes: num(env.CC_ADMIN_AUDIT_MAX_BYTES, 16 * 1024 * 1024),
    auditKeep: num(env.CC_ADMIN_AUDIT_BACKUPS, 5),
    // İkinci, bağımsız denetim izi: her audit satırı systemd journal'a da
    // yazılır. audit.jsonl `ccadmin`e ait bir dizindedir — yani DENETLENEN
    // taraf onu silebilir; journal'a yazamaz. Kapatmak, tek izi denetlenenin
    // eline bırakmak demektir (bkz. audit/journal.mjs).
    auditJournal: bool(env.CC_ADMIN_AUDIT_JOURNAL, true),
    auditJournalTag: env.CC_ADMIN_AUDIT_JOURNAL_TAG || "cc-admin-audit",
    // Telegram kuyruğu satır sayısıyla zaten sınırlıydı (200); bayt sınırı
    // ikinci frendir — UTF-8'de tek satır 3800 KARAKTER olup çok daha fazla
    // BAYT tutabilir (emoji 4 bayt).
    notifyQueueMaxBytes: num(env.CC_ADMIN_NOTIFY_QUEUE_MAX_BYTES, 2 * 1024 * 1024),
    patternsPath: env.CC_ADMIN_PATTERNS_PATH || join(installDir, "lockout_patterns.json"),
    hookPath: env.CC_ADMIN_HOOK_PATH || join(installDir, "hooks", "pre_tool_use.mjs"),

    // ── Claude Code CLI ─────────────────────────────────────────────────
    // KENDİ node_modules'ü, KENDİ pinlenmiş sürümü: 99-root'un `/cli-update`
    // komutu yalnızca `scripts/claude-code-bridge/node_modules`a dokunur;
    // oradaki bir sürüm regresyonu (bkz. CLI-BINPKG-1 olayı) bu kanalı
    // düşürmemeli — onarım kanalının bağımlılığı onarılan sistemden ayrıdır.
    chatEngine: (env.CC_ADMIN_CHAT_ENGINE ?? "claude-code").trim(),
    cliPath: env.CC_ADMIN_CLI_PATH || join(installDir, "node_modules", "@anthropic-ai", "claude-code", "bin", "claude.exe"),
    // PreToolUse kancasının KAYIT yeri. `--settings` ile verilir; varsayılan
    // kök sahipli kurulum dizinindedir. Ajan çalışma alanındaki
    // `.claude/settings*.json` dosyalarına güvenilmez (SEC-SKILL-P16A-026).
    settingsPath: env.CC_ADMIN_SETTINGS_PATH || join(installDir, "claude", "settings.json"),
    model: env.CC_ADMIN_MODEL || "",
    maxTurns: num(env.CC_ADMIN_MAX_TURNS, 300),
    timeoutMs: num(env.CC_ADMIN_TIMEOUT_MS, 3_600_000),
    killGraceMs: num(env.CC_ADMIN_KILL_GRACE_MS, 10_000),
    anthropicApiKey: env.ANTHROPIC_API_KEY || "",

    // ── Sınırlar ────────────────────────────────────────────────────────
    rateLimitPerMinute: num(env.CC_ADMIN_RATE_LIMIT_PER_MIN, 60),
    tokenRateLimitPerMinute: num(env.CC_ADMIN_TOKEN_RATE_LIMIT_PER_MIN, 5),
    authFailureThreshold: num(env.CC_ADMIN_AUTH_FAIL_THRESHOLD, 3),
    authLockoutMinutes: num(env.CC_ADMIN_AUTH_LOCKOUT_MINUTES, 15),
    // Eşzamanlılık 3 (eskiden 1). Tek işlik tavan, SÜREN bir teşhis yüzünden
    // İKİNCİ ve acil isteğin 429 busy yemesine yol açıyordu — bu kanalın
    // varlık sebebi acil onarım olduğu için yanlış öncelik. owner'in iki
    // oturumu bunu canlı yaşadı.
    //
    // KALAN RİSK, BİLİNÇLİ KABUL EDİLDİ: iki root ajanı aynı dosyaya yazarsa
    // onarım işi kendi kendini bozabilir. Kilit YOK; eşzamanlı işleri AYRI
    // conversation_id'ye vermek gerekir. Aynı oturumda ikinci istek zaten
    // `session_busy` ile reddedilir (cli/runner.mjs), yani tavanın koruduğu
    // şey oturum çakışması değil, makine yükü.
    maxConcurrentJobs: num(env.CC_ADMIN_MAX_CONCURRENT_JOBS, 3),
    jobRetentionMinutes: num(env.CC_ADMIN_JOB_RETENTION_MINUTES, 240),
  };
}

/** Servis (HTTP) tarafı için zorunlu alanlar — eksikse süreç başlamaz. */
export function assertServerConfig(config) {
  const missing = [];
  if (!config.clientId) missing.push("CC_ADMIN_CLIENT_ID");
  if (!config.clientSecret || config.clientSecret.length < 24) missing.push("CC_ADMIN_CLIENT_SECRET (≥24 karakter)");
  if (!config.jwtSecret || config.jwtSecret.length < 32) missing.push("CC_ADMIN_JWT_SECRET (≥32 karakter)");
  if (!config.confirmSecret || config.confirmSecret.length < 32) missing.push("CC_ADMIN_CONFIRM_SECRET (≥32 karakter)");
  if (!config.telegramBotToken) missing.push("CC_ADMIN_TELEGRAM_BOT_TOKEN");
  if (!config.telegramChatId) missing.push("CC_ADMIN_TELEGRAM_CHAT_ID");
  if (!config.bypassCf) {
    if (!config.cfTeamDomain) missing.push("CC_ADMIN_CF_TEAM_DOMAIN");
    if (!config.cfAud) missing.push("CC_ADMIN_CF_AUD");
  }
  if (missing.length) {
    throw new Error(
      `cc-admin başlatılamıyor — /etc/cc-admin.env içinde eksik/zayıf ayar: ${missing.join(", ")}`,
    );
  }
}

/** Guard (hook) tarafı için zorunlu alanlar — eksikse hook FAIL-CLOSED davranır. */
export function assertGuardConfig(config) {
  if (!config.confirmSecret || config.confirmSecret.length < 16) {
    throw new Error("cc-admin hook: CC_ADMIN_CONFIRM_SECRET eksik/zayıf — onay jetonu üretilemez");
  }
}

/**
 * CLI alt sürecine aktarılacak değişkenler.
 *
 * PreToolUse hook'u ayrı bir süreçtir ve bu değerler olmadan ne onay jetonu
 * üretebilir ne de Telegram'a haber verebilir — bu yüzden sır taşıyan üç
 * değişken (confirm secret + bot token + chat id) BİLEREK aktarılır. Ek risk
 * yok: alt süreç zaten root yetkili ajandır ve `/etc/cc-admin.env`i
 * okuyabilir. Aktarılmayan tek sır grubu, ajanın hiçbir işine yaramayan
 * kimlik doğrulama sırlarıdır (client_secret / jwt_secret) — onlarla API'ye
 * kendi adına istek üretebilirdi.
 */
export function cliEnvFor(config) {
  return {
    CC_ADMIN_STATE_DIR: config.stateDir,
    CC_ADMIN_LOG_DIR: config.logDir,
    CC_ADMIN_INSTALL_DIR: config.installDir,
    CC_ADMIN_APPROVALS_DIR: config.approvalsDir,
    // Hook, onay isteğini ikinci yola da bırakır ve "isteyen kim" bağlamını
    // okur — iki dizin de alt sürece geçmeli, yoksa hook varsayılan yolları
    // kullanır ve servisin ayarı sessizce yok sayılırdı.
    CC_ADMIN_APPROVAL_SPOOL_DIR: config.approvalSpoolDir,
    CC_ADMIN_SESSION_CONTEXT_DIR: config.sessionContextDir,
    CC_ADMIN_AUDIT_PATH: config.auditPath,
    // Rotasyon ayarları hook sürecine de geçmeli: audit'e yazan İKİ süreç var
    // (servis + her araç çağrısında doğan hook) ve ikisi aynı eşiği
    // uygulamazsa, owner'in ayarladığı sınırı sessizce delen taraf hook olurdu.
    CC_ADMIN_AUDIT_MAX_BYTES: String(config.auditMaxBytes),
    CC_ADMIN_AUDIT_BACKUPS: String(config.auditKeep),
    // Ayna ayarı da hook sürecine geçmeli: engellenen tool çağrısının kaydını
    // yazan taraf hook'tur ve ikinci izde eksik kalacak satır tam olarak odur.
    CC_ADMIN_AUDIT_JOURNAL: config.auditJournal ? "true" : "false",
    CC_ADMIN_AUDIT_JOURNAL_TAG: config.auditJournalTag,
    // Giden bağlantı ayarı da hook sürecine geçmeli: Telegram'a GERÇEKTEN
    // bağlanan taraf odur (bkz. hooks/pre_tool_use.mjs). Aktarılmazsa hook
    // koddaki varsayılanı kullanır ve owner'in `/etc/cc-admin.env`de yaptığı
    // ayar yalnızca servise uygulanır — tam da işe yaramadığı yerde.
    CC_ADMIN_CONNECT_ATTEMPT_TIMEOUT_MS: String(config.connectAttemptTimeoutMs),
    CC_ADMIN_NOTIFY_QUEUE: config.notifyQueuePath,
    CC_ADMIN_NOTIFY_QUEUE_MAX_BYTES: String(config.notifyQueueMaxBytes),
    CC_ADMIN_PATTERNS_PATH: config.patternsPath,
    CC_ADMIN_DISABLED_FLAG: config.disabledFlag,
    CC_ADMIN_PUBLIC_URL: config.publicUrl,
    CC_ADMIN_CONFIRM_SECRET: config.confirmSecret,
    CC_ADMIN_CONFIRM_TTL_SECONDS: String(config.confirmTtlSeconds),
    // Bekleyen hook (CCA-CONFIRM-WAIT): bekleme süresi hook'ta uygulanır.
    CC_ADMIN_CONFIRM_WAIT_SECONDS: String(config.confirmWaitSeconds),
    CC_ADMIN_CONFIRM_POLL_MS: String(config.confirmPollMs),
    CC_ADMIN_TELEGRAM_BOT_TOKEN: config.telegramBotToken,
    CC_ADMIN_TELEGRAM_CHAT_ID: config.telegramChatId,
  };
}
