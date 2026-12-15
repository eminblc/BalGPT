/**
 * cc_admin HTTP katmanı — route tablosu + kapı zinciri.
 *
 * ══════════════════════════════════════════════════════════════════════
 * KAPI ZİNCİRİ (sırası önemli)
 * ══════════════════════════════════════════════════════════════════════
 *   1. IP hız sınırı     → 429 + Retry-After (her istek, bilinmeyen uç dahil)
 *   2. Kapı (gate)       → 503 (istisnasız her istek, /health dahil)
 *                          — `gateExempt` uçları hariç: /gate/*, /auth/token
 *   3. IP kilidi         → 429 (`lockoutKey` taşıyan uçlar: /gate/open, /gate/close)
 *   4. Cloudflare Access → 403 (ayrı AUD; /health hariç, bkz. aşağıda)
 *   5. Bearer JWT +scope → 401/403
 *
 * `/health` BİLEREK Cloudflare kapısının dışındadır: watchdog onu makinenin
 * içinden (`127.0.0.1:8014`) çağırır ve elinde Access jetonu yoktur. Süreç
 * yalnızca loopback'i dinlediği için bu uç dışarıdan zaten erişilemez.
 *
 * Kapı kapalıyken `/health` de 503 döner — "tüm istekler 503" şartının
 * birebir uygulanması. Watchdog bu yüzden sağlığı HTTP ile değil
 * `systemctl is-active` ile ölçer; aksi hâlde kill-switch açıkken watchdog
 * servisi sonsuz döngüde yeniden başlatırdı.
 *
 * **Muafiyetler (kendi kendini kilitlememek için):** `/gate/*` uçları kapıyı
 * yönetir, `/auth/token` ise o uçlar için gereken Bearer'ı basar. İkisi de
 * kapalıyken 503 dönseydi, kapatılan kapı bir daha API ile açılamazdı.
 * Muafiyet YALNIZCA 2. adımı atlar; hız sınırı, Cloudflare Access, credential
 * doğrulaması ve IP kilidi aynen işler. Ayrıntı: `gate_routes.mjs`.
 *
 * Framework yok (node:http): tek npm bağımlılığı CLI olan bir kurulum,
 * `npm install` kırılganlığını en aza indirir — bu servisin görevi tam da
 * başka her şey kırıldığında ayakta kalmaktır.
 */

import { existsSync } from "node:fs";
import { ConfirmError } from "../guard/confirm.mjs";
import { headline } from "../guard/decision.mjs";
import { JwtError } from "./jwt.mjs";
import { jobView } from "../jobs/job_service.mjs";
import { pendingConfirmFor } from "../jobs/pending_confirm.mjs";
import { buildGateRoutes } from "./gate_routes.mjs";
import { decisionPage, errorPage, resultPage } from "./confirm_page.mjs";
import { clamp, notifyHealth, notifyQueueDepth, readJson, route, send, sendHtml, storageSnapshot } from "./wire.mjs";
import { trimTrailingChar } from "../text.mjs";

const MAX_WAIT_SECONDS = 120;
/** Long-poll sırasında bekleyen onay turunun yoklanma aralığı (CCA-CONFIRM-WAIT). */
const CONFIRM_POLL_SLICE_SECONDS = 1;
const RETRY_AFTER_BUSY = 30;

/**
 * @param {object} deps
 * @param {object} deps.config
 * @param {import("./jwt.mjs").JwtService} deps.jwt
 * @param {import("./jwt.mjs").ClientCredentialsVerifier} deps.credentials
 * @param {import("./cf_access.mjs").CfAccessGuard} deps.cfGuard
 * @param {import("./rate_limit.mjs").RateLimiter} deps.rateLimiter
 * @param {import("./rate_limit.mjs").RateLimiter} deps.tokenRateLimiter
 * @param {import("./rate_limit.mjs").AuthLockout} deps.authLockout
 * @param {import("../jobs/job_service.mjs").JobService} deps.jobs
 * @param {import("../cli/runner.mjs").ClaudeCliRunner} deps.runner
 * @param {import("../guard/confirm.mjs").ConfirmTicketService} deps.tickets
 * @param {import("../guard/confirm.mjs").ApprovalStore} deps.approvals
 * @param {import("../audit/audit_log.mjs").AuditLog} deps.audit
 * @param {{send(text: string): Promise<boolean>}} deps.notifier
 * @param {import("../gate/gate_service.mjs").GateService} deps.gate
 * @param {import("./rate_limit.mjs").AuthLockout} deps.gateLockout
 */
export function createApp(deps) {
  const routes = [...buildGateRoutes(deps), ...buildRoutes(deps)];
  const startedAt = Date.now();

  return async function handle(req, res) {
    // Taban yalnız göreli istek yolunu ayrıştırmak için; şeması kullanılmaz (Sonar S5332).
    const url = new URL(req.url, "https://cc-admin.local");
    const ip = clientIp(req);
    const path = trimTrailingChar(url.pathname, "/") || "/";

    try {
      // 1 — genel hız sınırı
      const limit = deps.rateLimiter.check(ip);
      if (!limit.allowed) {
        deps.audit.write("rate_limited", { ip, path });
        return send(res, 429, { error: "rate_limited" }, { "Retry-After": String(limit.retryAfterSeconds) });
      }

      const matched = routes.find((r) => r.method === req.method && r.match(path));

      // 2 — kapı (gate). Bilinmeyen uç da 503 alır: kapalı bir servis, hangi
      // yolların var olduğunu kapalıyken sızdırmaz.
      if (!matched?.gateExempt) {
        const gate = deps.gate.state();
        if (!gate.open) {
          deps.audit.write("request_rejected_disabled", { ip, path, hard: gate.hard });
          return send(res, 503, {
            error: "service_disabled",
            hard: gate.hard,
            detail: gate.hard
              ? "cc-admin kapısı HARD (panik) kilidiyle kapalı — API ile açılamaz."
              : "cc-admin kapısı kapalı (soft). POST /gate/open ile açılabilir.",
          });
        }
      }

      if (!matched) return send(res, 404, { error: "not_found" });

      // 3 — IP kilidi (yalnız kapı mutasyon uçları)
      if (matched.lockoutKey && deps.gateLockout.isLocked(ip)) {
        deps.audit.write("gate_locked_attempt", { ip, path });
        return send(res, 429, { error: "too_many_failed_attempts" });
      }

      // 4 — Cloudflare Access
      if (!matched.publicOnLoopback) {
        const access = await deps.cfGuard.check(req);
        if (!access.ok) {
          deps.audit.write("cf_access_denied", { ip, path, reason: access.reason });
          return send(res, 403, { error: "forbidden" });
        }
        req.cfIdentity = access.identity;
      }

      // 5 — Bearer JWT + scope
      if (matched.scope || matched.bearer) {
        const claims = authenticate(req, deps.jwt);
        if (!claims.ok) {
          deps.audit.write("auth_failed", { ip, path, reason: claims.reason });
          if (matched.lockoutKey) await recordGateFailure(deps, ip, path);
          return send(res, 401, { error: "unauthorized" });
        }
        if (matched.scope && !claims.value.scope.includes(matched.scope)) {
          deps.audit.write("scope_denied", { ip, path, required: matched.scope, sub: claims.value.sub });
          return send(res, 403, { error: "insufficient_scope" });
        }
        req.claims = claims.value;
      }

      // 6 — boştalık sayacı. Yalnızca GERÇEK kullanım sayılır; `/health`
      // (watchdog nabzı) ve kapı uçları (istemci yoklaması) `activity: false`
      // taşır — aksi hâlde kapı kendi izleme trafiğiyle sonsuza dek açık
      // kalırdı (bkz. gate/activity.mjs).
      if (matched.activity !== false) deps.activity?.touch?.();

      const params = matched.match(path);
      await matched.handler(req, res, { params, url, ip, startedAt });
    } catch (err) {
      deps.audit.write("request_error", { ip, path, error: String(err?.message || err) });
      if (!res.headersSent) send(res, 500, { error: "internal_error" });
    }
  };
}

// ══════════════════════════════════════════════════════════════════════
// Route tablosu
// ══════════════════════════════════════════════════════════════════════

function buildRoutes(deps) {
  const { config, jobs, runner, tickets, approvals, audit, notifier, jwt, credentials, tokenRateLimiter, authLockout, storage } = deps;

  return [
    // ── /health — CF kapısının dışında (watchdog / yerel teşhis) ─────────
    route("GET", "/health", { publicOnLoopback: true, activity: false }, async (req, res, ctx) => {
      const notify = notifyHealth(notifier);
      send(res, 200, {
        ok: true,
        service: "cc-admin",
        uptime_seconds: Math.floor((Date.now() - ctx.startedAt) / 1000),
        active_cli: runner.activeCount,
        jobs: jobs.listRecent({ limit: 1 }).length,
        notify_queue: notifyQueueDepth(notifier),
        // Sessiz bozulma sinyali — emergency-logs heartbeat'i bunu okur
        // (bkz. wire.mjs::notifyHealth, gate_routes.mjs).
        notify_last_success_at: notify.last_success_at,
        notify_last_error: notify.last_error,
        chat_engine: config.chatEngine ?? "claude-code",
        cli_present: runner.available?.() ?? existsSync(config.cliPath),
        // Watchdog bu ucu makinenin içinden çağırır; disk/audit boyutu burada
        // olduğu için "disk doluyor" sinyali bildirim beklemeden de okunabilir.
        storage: storageSnapshot(storage, audit),
      });
    }),

    // ── /auth/token — client_credentials → kısa ömürlü HS256 ─────────────
    // `gateExempt`: kapalı kapıyı açmanın önkoşulu (modül docstring'i).
    route("POST", "/auth/token", { gateExempt: true }, async (req, res, ctx) => {
      const strict = tokenRateLimiter.check(ctx.ip);
      if (!strict.allowed) {
        return send(res, 429, { error: "rate_limited" }, { "Retry-After": String(strict.retryAfterSeconds) });
      }
      if (authLockout.isLocked(ctx.ip)) {
        audit.write("auth_locked_attempt", { ip: ctx.ip });
        return send(res, 429, { error: "too_many_failed_attempts" });
      }

      const body = await readJson(req);
      // Denetim/bildirim için istemcinin sunduğu client_id YALNIZCA kısa bir
      // dizge olarak yazılır: iç içe nesne/dizi JSON.stringify'da gerçek
      // `"event":"…"` anahtarlarına dönüşür ve emergency-logs kurallarını
      // taklit edebilirdi (SEC-SKILL-P16A-040).
      const presentedClientId = typeof body?.client_id === "string" ? body.client_id.slice(0, 128) : "";
      if (!credentials.verify(body?.client_id, body?.client_secret)) {
        const failure = authLockout.recordFailure(ctx.ip);
        audit.write("auth_invalid_client", { ip: ctx.ip, client_id: presentedClientId, count: failure.count });
        if (failure.locked) {
          await notifier.send(
            `🚨 cc_admin: ${config.authFailureThreshold} başarısız kimlik doğrulama denemesi.\n` +
            `IP: ${ctx.ip}\nclient_id: ${presentedClientId || "(boş)"}\n` +
            `Bu IP ${config.authLockoutMinutes} dakika kilitlendi.`,
          );
        }
        return send(res, 401, { error: "invalid_client" });
      }

      authLockout.reset(ctx.ip);
      const requested = Array.isArray(body?.scope) ? body.scope : [];
      const granted = requested.filter((s) => config.allowedScopes.includes(s));
      const issued = jwt.issue(body.client_id, granted);
      audit.write("auth_token_issued", { ip: ctx.ip, client_id: body.client_id, scope: granted, jti: issued.jti });

      send(res, 200, {
        access_token: issued.token,
        token_type: "bearer",
        expires_in: issued.expiresIn,
        scope: granted,
      });
    }),

    // ── /chat — RCC ile aynı düz alan şekli ─────────────────────────────
    route("POST", "/chat", { scope: "chat" }, async (req, res, ctx) => {
      const body = await readJson(req);
      const message = String(body?.message ?? "").trim();
      if (!message) return send(res, 422, { error: "message_required" });

      const conversationId = sanitizeConversation(body?.conversation_id) || `c${Date.now().toString(36)}`;
      const waitSeconds = clamp(Number(body?.wait_seconds ?? 0), 0, MAX_WAIT_SECONDS);

      if (runner.activeCount >= config.maxConcurrentJobs) {
        // Mesaj tavana göre ÜRETİLİR, sabit değildir: "aynı anda tek görev
        // çalıştırır" cümlesi tavan 1'ken doğruydu ve tavan değişince
        // yanıltıcı olurdu — çağıran, kaç işin koştuğunu bilmeden ne kadar
        // bekleyeceğine karar veremez.
        audit.write("chat_rejected_busy", {
          ip: ctx.ip, client_id: req.claims.sub,
          active: runner.activeCount, limit: config.maxConcurrentJobs,
        });
        return send(res, 429, {
          error: "busy",
          detail: `cc-admin aynı anda en fazla ${config.maxConcurrentJobs} görev çalıştırır; ` +
            `şu an ${runner.activeCount} görev etkin.`,
        }, { "Retry-After": String(RETRY_AFTER_BUSY) });
      }

      const job = jobs.create({
        jobType: "chat",
        paramsSummary: preview(message),
        clientId: req.claims.sub,
        conversationId,
      });
      // Her yönetim işinin turu ayrıdır. Aynı konuşmadaki ikinci iş diğerinin onayını kapatamaz.
      const sessionId = config.chatEngine?.startsWith("managed-") ? "managed_" + job.id
        : `admin_${sanitizeConversation(req.claims.sub) || "client"}_${conversationId}`;

      // Onay sayfasının "isteyen kim?" alanı buradan doldurulur: hook süreci
      // HTTP isteğini hiç görmez (bkz. guard/session_context.mjs).
      deps.sessionContext?.write?.({
        sessionId,
        clientId: req.claims.sub,
        ip: ctx.ip,
        ray: String(req.headers["cf-ray"] ?? ""),
        jobId: job.id,
      });

      audit.write("job_started", { job_id: job.id, session: sessionId, client_id: req.claims.sub, ip: ctx.ip, preview: preview(message) });
      await notifier.send(`🔧 cc_admin görev başladı\nJob: ${job.id}\nOturum: ${sessionId}\nİstek: ${preview(message, 300)}`);

      const running = runJob({ deps, job, sessionId, message, body });

      if (waitSeconds > 0) await Promise.race([running, sleep(waitSeconds * 1000)]);

      const current = jobs.get(job.id) ?? job;
      const result = current.result ? safeParse(current.result) : null;
      send(res, 200, {
        job_id: current.id,
        conversation_id: conversationId,
        status: current.status,
        answer: result?.answer ?? null,
        error: result?.error ?? null,
        confirm_pending: approvals.pendingForSession(sessionId),
        pending_confirm: TERMINAL_VIEW.has(current.status) ? null : pendingConfirmFor(approvals, sessionId),
      });
    }),

    // ── /jobs — long-poll (result JSON-encoded string) ───────────────────
    //
    // `pending_confirm` (CCA-CONFIRM-WAIT): hook bir BLOCK/CONFIRM onayı
    // beklerken iş `running` kalır; çağıran birinci jetonun bağlantısını
    // buradan alır (yalnız job sahibi — `get` sahipliği `sub` ile süzer).
    // `known_confirm` gönderen istemci için long-poll, bekleyen tur AÇILINCA ya
    // da DEĞİŞİNCE erken döner; göndermeyen eski istemci eskisi gibi tam bekler
    // (yoksa tur varken her yoklama anında döner ve sıkı döngü olurdu).
    route("GET", /^\/jobs\/(?<id>[\w-]{1,64})$/, { scope: "jobs:read" }, async (req, res, ctx) => {
      const wait = clamp(Number(ctx.url.searchParams.get("wait") ?? 0), 0, 55);
      const known = ctx.url.searchParams.has("known_confirm")
        ? String(ctx.url.searchParams.get("known_confirm") ?? "")
        : null;
      const job = await waitForJobOrConfirm({ jobs, approvals, id: ctx.params.id, clientId: req.claims.sub, wait, known });
      if (!job) return send(res, 404, { error: "job_not_found" });
      send(res, 200, { ...jobView(job), pending_confirm: pendingView(approvals, job) });
    }),

    // ── /jobs/{id}/cancel — ana RCC sözleşmesi (RCC-JOBCANCEL-1) ─────────
    // Scope `chat`, `jobs:cancel` DEĞİL: işi başlatabilen KENDİ işini
    // durdurabilmeli. Ayrı scope, /etc/cc-admin.env'deki
    // CC_ADMIN_ALLOWED_SCOPES düzenlenmeden çalışmazdı — onarım kanalında
    // iptali bir env düzenlemesine bağlamak, ihtiyaç anında iptalsiz kalmaktır.
    // Sahiplik `sub` ile; başkasının job'ı 404 (varlık kehaneti yok).
    route("POST", /^\/jobs\/(?<id>[\w-]{1,64})\/cancel$/, { scope: "chat" }, async (req, res, ctx) => {
      const found = jobs.requestCancel(ctx.params.id, req.claims.sub);
      if (!found) return send(res, 404, { error: "job_not_found" });
      const { job, outcome } = found;
      let detail = "";
      if (outcome === "cancel_requested" && !runner.cancel(job.run_id)) {
        detail = "CLI süreci bulunamadı; job süreç bitince kapanır.";
      }
      audit.write("job_cancel", { job_id: job.id, client_id: req.claims.sub, ip: ctx.ip, outcome });
      // Bekleyen onay turu iptalle KAPANIR: owner'in telefonundaki bağlantı
      // artık hiçbir şeyi onaylamaz ("bekleyen istek yok").
      if (outcome !== "already_terminal") await closeRounds(deps, job.run_id, "iş iptal edildi");
      send(res, 200, { job_id: job.id, job_type: job.job_type, status: job.status, cancel: outcome, detail });
    }),

    route("GET", "/jobs", { scope: "jobs:read" }, async (req, res, ctx) => {
      const limit = clamp(Number(ctx.url.searchParams.get("limit") ?? 20), 1, 100);
      send(res, 200, { jobs: jobs.listRecent({ limit, clientId: req.claims.sub }).map(jobView) });
    }),

    // ── /confirm/{token} — owner'in Telegram'dan tıkladığı bağlantı ───────
    //
    // GET artık YAN ETKİSİZDİR: karar sayfasını çizer (tam komut, kural
    // gerekçesi, isteyen, kalan süre) ve ONAYLA / REDDET düğmelerini sunar.
    // Eskiden GET'in kendisi onaylıyordu; bkz. `confirm_page.mjs` — hem owner
    // ne onayladığını görmüyordu hem de bir bağlantı önizlemesi jetonu
    // tüketebiliyordu.
    route("GET", /^\/confirm\/(?<token>[\w.-]{16,4096})$/, {}, (req, res, ctx) => showDecision(deps, req, res, ctx)),
    // POST /confirm/{token} — MAKİNE sözleşmesi (JSON), değişmedi.
    route("POST", /^\/confirm\/(?<token>[\w.-]{16,4096})$/, {}, (req, res, ctx) => decide(deps, req, res, ctx, "approve")),
    // Sayfadaki düğmeler bu iki uca POST eder; yanıt biçimi `Accept`e göre.
    route("POST", /^\/confirm\/(?<token>[\w.-]{16,4096})\/approve$/, {}, (req, res, ctx) => decide(deps, req, res, ctx, "approve")),
    route("POST", /^\/confirm\/(?<token>[\w.-]{16,4096})\/reject$/, {}, (req, res, ctx) => decide(deps, req, res, ctx, "reject")),
  ];
}

/** Tarayıcı HTML mi bekliyor? (Düğmeden gelen form POST'u için.) */
function wantsHtml(req) {
  return String(req.headers.accept ?? "").includes("text/html");
}

/** GET /confirm/{token} — yalnızca gösterir, hiçbir şeyi tüketmez. */
async function showDecision(deps, req, res, ctx) {
  const { tickets, approvals, audit } = deps;
  try {
    const payload = tickets.verify(ctx.params.token);
    const record = approvals.view(payload.fp);
    if (!record) throw new ConfirmError("no_pending_request", "Bu jetona ait bekleyen bir istek yok (süresi dolmuş olabilir).");
    if (record.rejected) throw new ConfirmError("rejected", "Bu istek daha önce reddedildi.");
    if (record.redeemed.length >= record.required) {
      return sendHtml(res, 200, resultPage({
        title: "Zaten onaylanmış",
        message: `Bu istek için gereken ${record.required} onayın hepsi verilmiş.`,
        command: record.command_full || record.command_preview,
      }));
    }
    audit.write("confirm_page_viewed", {
      ip: ctx.ip, fingerprint: payload.fp, tier: record.tier,
      identity: req.cfIdentity?.email ?? req.cfIdentity?.sub ?? "?",
    });
    sendHtml(res, 200, decisionPage({ token: ctx.params.token, record }));
  } catch (err) {
    const code = err instanceof ConfirmError ? err.code : "error";
    audit.write("confirm_page_failed", { ip: ctx.ip, code, error: String(err?.message || err) });
    sendHtml(res, 400, errorPage(err.message));
  }
}

/**
 * Onay VEYA ret — tek fonksiyon, çünkü ikisi de aynı jeton doğrulama,
 * aynı denetim ve aynı bildirim iskeletini paylaşır; ayrılsalardı biri
 * güncellenip diğeri unutulurdu (ör. ret yolunda denetim satırı eksik kalması).
 */
async function decide(deps, req, res, ctx, action) {
  const { tickets, approvals, audit, notifier } = deps;
  const html = wantsHtml(req);
  const identity = req.cfIdentity?.email ?? req.cfIdentity?.sub ?? "?";

  try {
    const payload = tickets.verify(ctx.params.token);

    if (action === "reject") {
      const record = approvals.reject(payload, { identity, ip: ctx.ip });
      audit.write("confirm_rejected", {
        ip: ctx.ip, fingerprint: payload.fp, session: payload.sid, tier: payload.t,
        origin_session: record.origin_session ?? "", identity,
      });
      await notifier.send(`⛔️ cc_admin isteği REDDEDİLDİ\n${headline(record.command_preview)}`);
      if (html) {
        return sendHtml(res, 200, resultPage({
          title: "Reddedildi",
          message: "İstek reddedildi. Ajana zaman aşımından farklı bir sinyal gitti; beklemeyi bırakacak.",
          command: record.command_full || record.command_preview,
        }));
      }
      return send(res, 200, { ok: true, rejected: true });
    }

    const { record, satisfied } = approvals.redeem(payload);
    audit.write("confirm_redeemed", {
      ip: ctx.ip, fingerprint: payload.fp, session: payload.sid, tier: payload.t,
      redeemed: record.redeemed.length, required: record.required, satisfied,
      origin_session: record.origin_session ?? "",
      identity,
    });

    const remaining = record.required - record.redeemed.length;
    await notifier.send(
      satisfied
        ? `✅ cc_admin onayı tamamlandı (${record.redeemed.length}/${record.required})\n${headline(record.command_preview)}`
        : `☑️ cc_admin onayı kaydedildi (${record.redeemed.length}/${record.required}) — ${remaining} onay daha gerekiyor.\n${headline(record.command_preview)}`,
    );

    // Bekleme kipinde (CCA-CONFIRM-WAIT) hook aynı çağrıda bekliyor: onay
    // tamamlanınca iş KENDİLİĞİNDEN sürer, kimsenin "tekrar dene" demesi gerekmez.
    const autoResume = deps.config.confirmWaitSeconds > 0;
    let message;
    if (!satisfied) message = `Onay kaydedildi. ${remaining} onay daha gerekiyor.`;
    else if (autoResume) message = "Onay tamamlandı — bekleyen iş kendiliğinden sürüyor.";
    else message = "Onay tamamlandı. Ajan komutu 5 dakika içinde çalıştırabilir.";

    if (html) {
      return sendHtml(res, 200, resultPage({
        title: "Onaylandı",
        message,
        command: record.command_full || record.command_preview,
      }));
    }
    send(res, 200, {
      ok: true, satisfied, redeemed: record.redeemed.length, required: record.required, auto_resume: autoResume,
    });
  } catch (err) {
    const code = err instanceof ConfirmError ? err.code : "error";
    audit.write(action === "reject" ? "confirm_reject_failed" : "confirm_failed", {
      ip: ctx.ip, code, error: String(err?.message || err),
    });
    if (html) return sendHtml(res, 400, errorPage(err.message));
    send(res, 400, { ok: false, error: code, detail: err.message });
  }
}

/** Job'ı arka planda çalıştırır; hata yakalama burada biter (unhandled rejection yok). */
async function runJob({ deps, job, sessionId, message, body }) {
  if (!deps.jobs.markRunning(job.id, sessionId)) return;   // başlamadan iptal edildi
  try {
    await runJobBody({ deps, job, sessionId, message, body });
  } finally {
    // İş hangi yolla biterse bitsin (zaman aşımı, hata, panik kesmesi) o
    // oturumun açık onay turları kapanır — sahipsiz tur onaylanabilir kalmasın.
    await closeRounds(deps, sessionId, "iş sona erdi");
  }
}

/** Oturumun bekleyen onay turlarını kapatır; kapanan varsa iz + bildirim. */
async function closeRounds(deps, sessionId, why) {
  if (!sessionId) return;
  let closed = 0;
  try { closed = deps.approvals.closeForSession(sessionId); } catch { closed = 0; }
  if (!closed) return;
  deps.audit.write("confirm_round_closed", { session: sessionId, closed, why });
  try { await deps.notifier.send(`⏹ cc_admin onay turu kapandı (${why}) — bağlantı artık geçersiz.`); } catch { /* bildirim best-effort */ }
}

async function runJobBody({ deps, job, sessionId, message, body }) {
  const { jobs, runner, audit, notifier } = deps;
  try {
    const result = await runner.run({
      sessionId,
      message,
      model: typeof body?.model === "string" ? body.model : "",
      effort: typeof body?.effort === "string" ? body.effort : "",
      thinking: Boolean(body?.thinking),
      timeoutMs: Number(body?.timeout_ms ?? 0),
    });
    jobs.finish(job.id, "done", {
      answer: result.answer,
      model_id: result.modelId,
      tool_calls: result.toolCalls,
      usage: result.usage,
    });
    audit.write("job_finished", { job_id: job.id, status: "done", tool_calls: result.toolCalls });
    await notifier.send(`✅ cc_admin görev bitti\nJob: ${job.id}\nAraç çağrısı: ${result.toolCalls}\n\n${preview(result.answer, 500)}`);
  } catch (err) {
    // İptal YALNIZ istenmişse "cancelled"dır; panik kapatması (cancelAll) da
    // süreci keser ama iş yarım kalmıştır → "failed" (runner.cancelAll notu).
    if (jobs.isCancelRequested(job.id)) {
      jobs.finish(job.id, "cancelled", { error: "cancelled" });
      audit.write("job_finished", { job_id: job.id, status: "cancelled" });
      await notifier.send(`⏹ cc_admin görev iptal edildi\nJob: ${job.id}`);
      return;
    }
    const detail = String(err?.message || err);
    jobs.finish(job.id, "failed", { error: detail });
    audit.write("job_finished", { job_id: job.id, status: "failed", error: detail });
    await notifier.send(`❌ cc_admin görev başarısız\nJob: ${job.id}\nHata: ${detail}`);
  }
}

// ══════════════════════════════════════════════════════════════════════
// Yardımcılar
// ══════════════════════════════════════════════════════════════════════

const TERMINAL_VIEW = new Set(["done", "failed", "cancelled"]);

/** Bitmiş işte bekleyen tur yoktur; sürende oturumun ilk turu. */
function pendingView(approvals, job) {
  if (TERMINAL_VIEW.has(job.status)) return null;
  return pendingConfirmFor(approvals, job.run_id);
}

/**
 * Long-poll: iş bitene, süre dolana ya da — istemci `known_confirm`
 * gönderdiyse — bekleyen turun parmak izi istemcinin bildiğinden farklı
 * olana kadar bekler.
 */
async function waitForJobOrConfirm({ jobs, approvals, id, clientId, wait, known }) {
  if (known === null) return jobs.waitForTerminal(id, wait, clientId);
  const deadline = Date.now() + wait * 1000;
  for (;;) {
    const job = jobs.get(id, clientId);
    if (!job || TERMINAL_VIEW.has(job.status)) return job;
    const current = pendingView(approvals, job)?.fingerprint ?? "";
    if (current !== known) return job;
    const remaining = (deadline - Date.now()) / 1000;
    if (remaining <= 0) return job;
    await jobs.waitForTerminal(id, Math.min(CONFIRM_POLL_SLICE_SECONDS, remaining), clientId);
  }
}

/**
 * Kapı uçlarında başarısız Bearer denemesi — eşik aşılınca IP kilidi + bildirim.
 * (`/auth/token`taki desenin aynısı; sayaç ayrı tutulur ki biri diğerini
 * kilitlemesin.)
 */
async function recordGateFailure(deps, ip, path) {
  const failure = deps.gateLockout.recordFailure(ip);
  if (!failure.locked) return;
  deps.audit.write("gate_lockout", { ip, path, count: failure.count });
  await deps.notifier.send(
    `🚨 cc_admin: kapı ucuna ${failure.count} başarısız yetkilendirme denemesi.\n` +
    `IP: ${ip}\nUç: ${path}\nBu IP ${deps.config.authLockoutMinutes} dakika kilitlendi.`,
  );
}

function authenticate(req, jwt) {
  const header = req.headers.authorization || "";
  if (!header.toLowerCase().startsWith("bearer ")) return { ok: false, reason: "no_bearer" };
  try {
    return { ok: true, value: jwt.verify(header.slice(7).trim()) };
  } catch (err) {
    return { ok: false, reason: err instanceof JwtError ? err.code : "invalid" };
  }
}

export function clientIp(req) {
  return req.headers["cf-connecting-ip"] || req.socket?.remoteAddress || "?";
}

function sanitizeConversation(value) {
  return String(value ?? "").replace(/[^a-zA-Z0-9_-]/g, "").slice(0, 32);
}

function preview(text, limit = 120) {
  const t = String(text ?? "").replace(/\s+/g, " ").trim();
  return t.length > limit ? `${t.slice(0, limit)}…` : t;
}

function safeParse(value) {
  try { return JSON.parse(value); } catch { return null; }
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
