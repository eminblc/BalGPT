#!/usr/bin/env node
/**
 * cc-admin servisi — giriş noktası (port 8014, yalnızca 127.0.0.1).
 *
 * Sorumluluk: yapılandırmayı yükle, bağımlılıkları kur (composition root),
 * HTTP sunucusunu ayağa kaldır, periyodik bakım görevlerini başlat. İş
 * mantığı yok — o `http/app.mjs` ve `guard/`, `cli/`, `jobs/` altında.
 *
 * FAIL-FAST: zorunlu sırlar eksikse süreç 1 ile çıkar. systemd `Restart=always`
 * nedeniyle tekrar denenir, `StartLimitIntervalSec=0` sayesinde asla "start
 * request repeated too quickly" diye pes etmez; watchdog da bunu görüp
 * owner'e bildirir. Yanlış yapılandırılmış bir root API'sinin ayakta kalması,
 * hiç başlamamasından çok daha kötüdür.
 */

import { createServer } from "node:http";
import { mkdirSync } from "node:fs";

import { assertServerConfig, cliEnvFor, loadConfig } from "./config.mjs";
import {
  buildActivity, buildApproval, buildAudit, buildBreakGlass, buildConfirmServices, buildSessionContext,
  buildGate, buildGuard, buildHardLockWatcher, buildIdleCloser, buildNotifier, buildStorageStats,
} from "./container.mjs";
import { ManagedRunner } from "./cli/managed_runner.mjs";
import { ServiceOperations } from "./cli/service_operations.mjs";
import { ClaudeCliRunner } from "./cli/runner.mjs";
import { CodexAdvisor } from "./cli/codex_advisor.mjs";
import { applyConnectStrategy, STRATEGY_HAPPY_EYEBALLS } from "./net/happy_eyeballs.mjs";
import { TelegramCommandPoller } from "./notify/telegram_commands.mjs";
import { CfAccessGuard, CloudflareAccessVerifier } from "./http/cf_access.mjs";
import { ClientCredentialsVerifier, JwtService } from "./http/jwt.mjs";
import { AuthLockout, RateLimiter } from "./http/rate_limit.mjs";
import { createApp } from "./http/app.mjs";
import { JobService } from "./jobs/job_service.mjs";

const PURGE_INTERVAL_MS = 60_000;

function ensureDirs(config) {
  // `approvalSpoolDir` BİLEREK bu listede yok: kurulumda root:ccadmin 0730
  // (liste yok, yalnızca bırakma) olarak açılır ve burada 0750 ile
  // oluşturulsaydı servis onu ccadmin'e ait, LİSTELENEBİLİR bir dizin yapardı
  // — ajanın kendi jetonlarını toplayabileceği hâline. Yoksa `ApprovalSpool`
  // kendi 0700 yedeğini kurar (bkz. notify/approval_spool.mjs).
  for (const dir of [config.stateDir, config.approvalsDir, config.sessionsDir, config.workdir, config.logDir, config.sessionContextDir]) {
    try {
      mkdirSync(dir, { recursive: true, mode: 0o750 });
    } catch (err) {
      console.error(`[cc-admin] dizin oluşturulamadı: ${dir} — ${err.message}`);
    }
  }
}

/**
 * @param {object} config
 * @param {{audit?: object, notifier?: object, runner?: object, storage?: object}} [overrides]
 *        Testlerin sahte bağımlılık geçirdiği kapı. Route tablosu `deps`i
 *        KURULUM anında yakaladığı için, nesneyi sonradan değiştirmek
 *        çalışmaz — enjeksiyon buradan yapılmalı (DIP).
 */
export function buildServer(config, overrides = {}) {
  const audit = overrides.audit ?? buildAudit(config);
  const notifier = overrides.notifier ?? buildNotifier(config);
  const { tickets, approvals } = buildConfirmServices(config);
  const activity = buildActivity();

  const deps = {
    config,
    audit,
    notifier,
    tickets,
    approvals,
    // `/chat` bunu yazar, PreToolUse hook'u okur — onay sayfasındaki
    // "isteyen: client_id · IP/CF-Ray" alanı (guard/session_context.mjs).
    sessionContext: overrides.sessionContext ?? buildSessionContext(config),
    activity,
    storage: overrides.storage ?? buildStorageStats(config),
    // `deps.runner` aşağıda kurulur; kapı onu geç bağlar (bkz. buildGate).
    gate: buildGate(config, { audit, notifier, canceller: { cancelAll: () => deps.runner?.cancelAll?.() ?? 0 } }),
    gateLockout: new AuthLockout({ threshold: config.authFailureThreshold, lockoutMinutes: config.authLockoutMinutes }),
    // Kapı ONAY akışı — yukarıdaki `approvals` (komut onay jetonları) ile
    // KARIŞTIRILMAMALI: o, ajanın tehlikeli komutlarını onaylatır; bu, kapının
    // kendisinin açılmasını onaylatır. Ayrı isim bilinçli.
    gateApproval: overrides.gateApproval ?? buildApproval(config, { notifier, audit }),
    breakGlass: overrides.breakGlass ?? buildBreakGlass(config),
    gateRequestLimiter: new RateLimiter({ limit: config.gateRequestRatePerMinute }),
    breakGlassLimiter: new RateLimiter({ limit: config.breakGlassRatePerMinute }),
    jwt: new JwtService({ secret: config.jwtSecret, ttlMinutes: config.tokenTtlMinutes }),
    credentials: new ClientCredentialsVerifier({ clientId: config.clientId, clientSecret: config.clientSecret }),
    cfGuard: new CfAccessGuard({
      verifier: new CloudflareAccessVerifier({ teamDomain: config.cfTeamDomain, aud: config.cfAud }),
      bypass: config.bypassCf,
    }),
    rateLimiter: new RateLimiter({ limit: config.rateLimitPerMinute }),
    tokenRateLimiter: new RateLimiter({ limit: config.tokenRateLimitPerMinute }),
    authLockout: new AuthLockout({ threshold: config.authFailureThreshold, lockoutMinutes: config.authLockoutMinutes }),
    jobs: new JobService({ retentionMinutes: config.jobRetentionMinutes }),
    runner: null,
    idleCloser: null,
    hardLockWatcher: null,
  };
  const managed = () => new ManagedRunner({
    config, audit, gate: deps.gate, advisor: new CodexAdvisor({ config, audit }),
    operations: new ServiceOperations(),
    makeGuard: (managedOperation, isAbandoned, waitDeadlineAt) => buildGuard(config, {
      managedOperation, isAbandoned, waitDeadlineAt, audit, notifier,
    }),
  });
  const engines = new Map([
    ["managed-codex", managed],
    ["managed-claude", managed],
    ["claude-code", () => new ClaudeCliRunner({
      config, cliEnv: cliEnvFor(config), audit,
      approvalProbe: { isWaiting: (sessionId) => approvals.pendingRecordsForSession(sessionId).length > 0 },
    })],
    ["codex", () => new CodexAdvisor({ config, audit })],
  ]);
  const buildRunner = engines.get(config.chatEngine ?? "claude-code");
  if (!buildRunner) throw new Error("Geçersiz CC_ADMIN_CHAT_ENGINE");
  deps.runner = overrides.runner ?? buildRunner();

  // Geç bağlama: `busy` runner'ı, `onClose` onay servisini okur — ikisi de
  // bu noktada kurulu, ama testler `deps.runner`ı sonradan değiştirebilir.
  deps.idleCloser = buildIdleCloser(config, {
    gate: deps.gate,
    activity,
    audit,
    busy: () => (deps.runner?.activeCount ?? 0) > 0,
    onClose: () => deps.gateApproval.clear(),
  });

  deps.hardLockWatcher = buildHardLockWatcher(config, {
    gate: deps.gate,
    audit,
    canceller: { cancelAll: () => deps.runner?.cancelAll?.() ?? 0 },
  });

  // Route tablosu `deps`i KURULUM anında yakalar (bkz. buildServer docstring'i),
  // bu yüzden `createApp` en sonda çağrılır — yukarıdaki geç bağlamalar
  // tamamlanmadan çağrılsaydı kapı uçları `undefined` görürdü.
  return { deps, server: createServer(createApp(deps)) };
}

async function main() {
  const config = loadConfig();
  if (process.argv.includes("--managed-only") && !["managed-codex","managed-claude"].includes(config.chatEngine)) {
    throw new Error("Yönetim kipi gerekli. Eski motora otomatik geçiş iptal edildi.");
  }

  // ── EN BAŞTA: giden bağlantı stratejisi ──────────────────────────────
  // Süreçte HİÇBİR fetch açılmadan önce uygulanmalı. Bu makinenin IPv6 yolu
  // TCP/443 için kararsız; varsayılan `verbatim` sırasıyla Telegram
  // bildirimleri ve komut dinleyicisi 10 sn'de zaman aşımına düşüyordu — yani
  // kapının ikinci kolu ölüydü. Ayrıntı: net/happy_eyeballs.mjs.
  const netStrategy = applyConnectStrategy({ attemptTimeoutMs: config.connectAttemptTimeoutMs });

  try {
    assertServerConfig(config);
  } catch (err) {
    console.error(`[cc-admin] ${err.message}`);
    process.exit(1);
  }

  if (config.bypassCf) {
    console.warn("[cc-admin] UYARI: CC_ADMIN_BYPASS_CF=true — Cloudflare Access doğrulaması KAPALI (yalnızca geliştirme).");
  }

  if (netStrategy.strategy !== STRATEGY_HAPPY_EYEBALLS) {
    console.warn(`[cc-admin] UYARI: giden bağlantı stratejisi "${netStrategy.strategy}" — ${netStrategy.detail}`);
  }

  ensureDirs(config);
  const { deps, server } = buildServer(config);

  const purgeTimer = setInterval(() => {
    const removed = deps.approvals.purgeExpired();
    if (removed) deps.audit.write("approvals_purged", { removed });
    // Oturum bağlamı onay penceresinden uzun yaşar (job boyunca lazım) ama
    // sonsuza kadar değil — aynı zamanlayıcıda budanır.
    deps.sessionContext?.purgeOlderThan?.();
  }, PURGE_INTERVAL_MS);
  purgeTimer.unref();

  // Kapının ikinci kolu: Telegram komut dinleyicisi. HTTP sunucusundan
  // bağımsız çalışır — sunucu her isteğe 503 dönerken de komut alır, çünkü
  // hard kilidi açabilen tek uzak yol budur.
  const poller = new TelegramCommandPoller({
    botToken: config.telegramBotToken,
    chatId: config.telegramChatId,
    gate: deps.gate,
    audit: deps.audit,
    notifier: deps.notifier,
    // Onay butonlarının ([Evet]/[Hayır]) işlendiği yer burasıdır: buton
    // basımı `callback_query` olarak gelir, HTTP sunucusuna hiç uğramaz.
    approvals: deps.gateApproval,
    offsetPath: config.telegramOffsetPath,
    pollSeconds: config.telegramPollSeconds,
  });

  // Boştalık kapatıcısı yalnızca onay akışı açıkken çalışır (bkz.
  // gate/idle_closer.mjs) — kapalıyken kapı bugünkü gibi elle yönetilir.
  if (deps.idleCloser.start()) {
    console.log(`[cc-admin] boştalık kapanışı açık: ${deps.idleCloser.idleSeconds} sn`);
  }

  // Elle konan panik bayrağı da çalışan işi keser (gate/hard_lock_watcher.mjs).
  deps.hardLockWatcher.start();

  if (config.gateApprovalRequired && !deps.breakGlass.enabled) {
    console.warn(
      "[cc-admin] UYARI: onay akışı AÇIK ama break-glass yapılandırılmamış — " +
      "Telegram çökerse kapı yalnızca sunucuda bayrak dosyası silinerek açılabilir.",
    );
  }
  if (deps.breakGlass.configError) console.warn(`[cc-admin] UYARI: ${deps.breakGlass.configError}`);
  if (config.telegramCommandsEnabled) {
    if (!poller.start()) console.warn("[cc-admin] Telegram komut dinleyicisi başlatılamadı (token/chat_id eksik).");
  } else {
    console.warn("[cc-admin] UYARI: CC_ADMIN_TELEGRAM_COMMANDS=false — hard kilit yalnızca dosya silinerek açılabilir.");
  }

  server.listen(config.port, config.host, async () => {
    const gate = deps.gate.state();
    console.log(`[cc-admin] dinliyor: http://${config.host}:${config.port} — kapı: ${gate.open ? "AÇIK" : gate.hard ? "KAPALI (hard)" : "KAPALI (soft)"}`);
    deps.audit.write("service_started", {
      host: config.host, port: config.port, engine: config.chatEngine, cli: config.chatEngine === "claude-code" ? config.cliPath : "advisor", workdir: config.workdir,
      gate_open: gate.open, gate_hard: gate.hard, telegram_commands: poller.running,
      // HANGİ ağ yolunun seçildiği ize yazılır: "bildirimler neden gitmiyor?"
      // sorusunun cevabı, sessiz bir davranış farkı olarak kalmasın.
      net_strategy: netStrategy.strategy,
      net_fallback: netStrategy.fallback,
      net_attempt_timeout_ms: netStrategy.attemptTimeoutMs,
      node_version: netStrategy.nodeVersion,
      gate_approval_required: config.gateApprovalRequired,
      gate_idle_close_seconds: deps.idleCloser.enabled ? deps.idleCloser.idleSeconds : null,
      break_glass_enabled: deps.breakGlass.enabled,
    });
    // Kapalıyken başlatma bildirimi durumu AÇIKÇA söyler: yeniden başlatmanın
    // kapıyı sessizce açtığını sanmak, bu kanalda en tehlikeli yanılgıdır.
    await deps.notifier.send(
      `🟢 cc_admin servisi başladı (${config.host}:${config.port}).\n` +
      `Kapı: ${gate.open ? "AÇIK" : gate.hard ? "KAPALI — HARD (panik)" : "KAPALI (soft)"}\n` +
      `Telegram komutları: ${poller.running ? "açık" : "KAPALI"}`,
    );
  });

  const shutdown = (signal) => {
    deps.audit.write("service_stopping", { signal });
    // Bilerek beklenmez: stop() reddetmez (hatayı kendisi yutar); süreç server.close ya da
    // 5 sn'lik emniyetle çıkar (Sonar S9383).
    void poller.stop();
    deps.idleCloser.stop();
    deps.hardLockWatcher.stop();
    server.close(() => process.exit(0));
    setTimeout(() => process.exit(0), 5000).unref();
  };
  process.on("SIGTERM", () => shutdown("SIGTERM"));
  process.on("SIGINT", () => shutdown("SIGINT"));
}

// Doğrudan çalıştırıldığında başlat (import edildiğinde değil — testler
// `buildServer`ı kullanır).
if (process.argv[1] && process.argv[1].endsWith("server.mjs")) {
  main().catch((err) => {
    console.error(`[cc-admin] başlatma hatası: ${err?.stack || err}`);
    process.exit(1);
  });
}
