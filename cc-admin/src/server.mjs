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
import { buildAudit, buildNotifier, buildConfirmServices } from "./container.mjs";
import { ClaudeCliRunner } from "./cli/runner.mjs";
import { CfAccessGuard, CloudflareAccessVerifier } from "./http/cf_access.mjs";
import { ClientCredentialsVerifier, JwtService } from "./http/jwt.mjs";
import { AuthLockout, RateLimiter } from "./http/rate_limit.mjs";
import { createApp } from "./http/app.mjs";
import { JobService } from "./jobs/job_service.mjs";

const PURGE_INTERVAL_MS = 60_000;

function ensureDirs(config) {
  for (const dir of [config.stateDir, config.approvalsDir, config.sessionsDir, config.workdir, config.logDir]) {
    try {
      mkdirSync(dir, { recursive: true, mode: 0o750 });
    } catch (err) {
      console.error(`[cc-admin] dizin oluşturulamadı: ${dir} — ${err.message}`);
    }
  }
}

export function buildServer(config) {
  const audit = buildAudit(config);
  const notifier = buildNotifier(config);
  const { tickets, approvals } = buildConfirmServices(config);

  const deps = {
    config,
    audit,
    notifier,
    tickets,
    approvals,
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
  };
  deps.runner = new ClaudeCliRunner({ config, cliEnv: cliEnvFor(config), audit });

  return { deps, server: createServer(createApp(deps)) };
}

async function main() {
  const config = loadConfig();

  try {
    assertServerConfig(config);
  } catch (err) {
    console.error(`[cc-admin] ${err.message}`);
    process.exit(1);
  }

  if (config.bypassCf) {
    console.warn("[cc-admin] UYARI: CC_ADMIN_BYPASS_CF=true — Cloudflare Access doğrulaması KAPALI (yalnızca geliştirme).");
  }

  ensureDirs(config);
  const { deps, server } = buildServer(config);

  const purgeTimer = setInterval(() => {
    const removed = deps.approvals.purgeExpired();
    if (removed) deps.audit.write("approvals_purged", { removed });
  }, PURGE_INTERVAL_MS);
  purgeTimer.unref();

  server.listen(config.port, config.host, async () => {
    console.log(`[cc-admin] dinliyor: http://${config.host}:${config.port}`);
    deps.audit.write("service_started", { host: config.host, port: config.port, cli: config.cliPath, workdir: config.workdir });
    await deps.notifier.send(`🟢 cc_admin servisi başladı (${config.host}:${config.port}).`);
  });

  const shutdown = (signal) => {
    deps.audit.write("service_stopping", { signal });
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
