/**
 * Kapı uçları — `/gate`, `/gate/open`, `/gate/close`.
 *
 * ══════════════════════════════════════════════════════════════════════
 * KRİTİK: BU UÇLAR KAPI KONTROLÜNÜN DIŞINDADIR (`gateExempt`)
 * ══════════════════════════════════════════════════════════════════════
 * Kapı kapalıyken her istek 503 döner. Kapı uçları da bu kontrole tabi olsaydı
 * kapattığın kapıyı açacak yol da kapanırdı — kendi kendini kilitleme. Bu
 * yüzden `gateExempt: true`.
 *
 * **`/auth/token` de muaftır** (bkz. `app.mjs`): Bearer olmadan kapı uçlarına
 * erişilemez, jeton da yalnızca `/auth/token`dan alınır. O uç muaf olmasaydı
 * `gateExempt` işlevsiz kalırdı ("kapıyı açabilirsin ama önce jeton alman
 * lazım, jeton alamıyorsun"). Muafiyet yalnızca **kapı** kontrolünü atlar:
 * hız sınırı, Cloudflare Access, credential doğrulaması ve IP kilidi aynen
 * işler; kapalıyken alınan jetonun kullanabileceği tek yer kapı uçlarıdır
 * (chat/jobs kapalı → 503).
 *
 * ══════════════════════════════════════════════════════════════════════
 * SCOPE YOK, BEARER VAR
 * ══════════════════════════════════════════════════════════════════════
 * Üç uç da scope istemez (`bearer: true`). Gerekçe: yeni bir scope (`gate`)
 * eklemek, `CC_ADMIN_ALLOWED_SCOPES` güncellenene kadar owner'i kendi kapısının
 * dışında bırakırdı — tam da bu mekanizmanın önlemesi gereken durum.
 *
 * Brute-force: `/gate/open` ve `/gate/close` `lockoutKey: "gate"` taşır.
 * Başarısız Bearer denemeleri VE `hard_locked` retleri sayılır; eşik aşılınca
 * IP kilitlenir ve Telegram'a bildirim gider. `hard_locked`in sayılması
 * bilinçli: panik kilidini zorlayan biri, tanımı gereği credential'ı elinde
 * tutan taraftır — asıl haber verilmesi gereken olay odur.
 *
 * ══════════════════════════════════════════════════════════════════════
 * ONAY AKIŞI — `/gate/open` KARAR SIRASI (sıra güvenliğin kendisidir)
 * ══════════════════════════════════════════════════════════════════════
 *   1. hard kilit  → 409 `hard_locked`  ← HER ŞEYDEN ÖNCE
 *   2. zaten açık  → 200
 *   3. break-glass verildiyse → doğrula (ayrı, çok dar hız sınırı)
 *   4. onay var mı → tüket; yoksa 403 `approval_required`
 *   5. aç
 *
 * 1. adımın başta olması KRİTİK: break-glass kodu da bir credential'dır ve
 * panik kilidinin tanımı "credential sızdı"dır. Break-glass'ın hard kilidi
 * açabilmesi, panik kilidini anlamsız kılardı. Hard kilit yalnızca
 * Telegram'dan ya da sunucudaki bayrak dosyası silinerek açılır — bu sürümde
 * de değişmedi.
 */

import { GateError } from "../gate/gate_service.mjs";
import { notifyHealth, notifyQueueDepth, readJson, route, send, storageSnapshot } from "./wire.mjs";

/**
 * @param {object} deps `createApp` bağımlılıkları (config, gate, audit, notifier, gateLockout)
 * @returns {Array<object>} route tanımları
 */
export function buildGateRoutes(deps) {
  // `gateApproval` — KAPININ AÇILMASININ onayı. `deps.approvals` ise ajanın
  // tehlikeli KOMUTLARININ onay deposudur (`/chat`, `/confirm` onu kullanır).
  // İkisi ayrı kavramdır; burada yalnızca birincisi kullanılır.
  const { config, gate, audit, notifier, gateLockout, storage, gateApproval, idleCloser, gateRequestLimiter } = deps;

  return [
    // ── GET /gate — durum (Bearer ister, scope istemez) ──────────────────
    route("GET", "/gate", { gateExempt: true, bearer: true, activity: false }, async (req, res) => {
      const state = gate.state();
      const notify = notifyHealth(notifier);
      send(res, 200, {
        open: state.open,
        hard: state.hard,
        since: state.since,
        reason: state.reason,
        // KARAR 3 — bildirim dürüstlüğü: kuyruk derinliği uzaktan görülebilmeli.
        notify_queue: notifyQueueDepth(notifier),
        // Derinlik SESSİZ BOZULMAYI göstermez: kanal ölmüşken de kuyruk boş
        // görünebilir (hiç mesaj denenmediyse). Son başarılı gönderim zamanı
        // bu ikisini ayırır — 2026-08-16'daki IPv6 arızasında eksik olan tam
        // olarak buydu (bkz. notify/telegram.mjs::health).
        notify_last_success_at: notify.last_success_at,
        notify_last_error: notify.last_error,
        notify_last_error_at: notify.last_error_at,
        // Aynı dürüstlük gerekçesi diske de uygulanır: kapı durumunu soran
        // istemci, diski ayrı bir çağrı yapmadan görsün. `/health` makinenin
        // İÇİNDEN çağrılır (Cloudflare kapısının dışında, loopback) — uzaktaki
        // istemcinin ulaşabildiği tek sağlık sinyali budur.
        storage: storageSnapshot(storage, audit),
        // Onay akışı alanları. İstemci "neden açılmadı?" sorusunu tek çağrıyla
        // cevaplayabilsin diye burada: `approval_pending` true ise owner'in
        // telefonunda cevaplanmayı bekleyen bir soru vardır.
        approval_pending: Boolean(gateApproval?.isPending?.()),
        // Kapanışa kalan saniye; kurulu değilse null (akış kapalı ya da kapı
        // zaten kapalı).
        idle_close_seconds: idleCloser?.secondsRemaining?.() ?? null,
      });
    }),

    // ── POST /gate/request — owner'e "açılsın mı?" diye sor ───────────────
    // Kimlik ZORUNLU (`bearer: true`, jeton yalnızca client_credentials ile
    // alınır) ve kendi dar hız sınırı var: bu uç owner'in telefonunu çaldırır,
    // kimliksiz olsaydı adresi bilen herkes onu refleks onaya alıştırabilirdi.
    route("POST", "/gate/request", { gateExempt: true, bearer: true, activity: false }, async (req, res, ctx) => {
      const limit = gateRequestLimiter.check(ctx.ip);
      if (!limit.allowed) {
        audit.write("gate_request_rate_limited", { ip: ctx.ip, actor: req.claims?.sub ?? "?" });
        return send(res, 429, { ok: false, error: "rate_limited" }, { "Retry-After": String(limit.retryAfterSeconds) });
      }

      const state = gate.state();
      if (state.open) return send(res, 200, { ok: true, already_open: true });

      // Hard kilitliyken soru sormanın anlamı yok: onay verilse bile
      // `/gate/open` 409 dönerdi. owner'i cevabı işe yaramayacak bir soruyla
      // uyandırmak yerine durumu olduğu gibi bildir.
      if (state.hard) {
        return send(res, 409, {
          ok: false,
          error: "hard_locked",
          detail: `Panik kilidi açıkken onay istenemez — Telegram'dan /gate-open ya da sunucuda ${config.disabledFlag} silinmeli.`,
        });
      }

      const body = await readJson(req);
      const requested = await gateApproval.request({
        clientId: req.claims?.sub ?? "?",
        ip: ctx.ip,
        ray: String(req.headers["cf-ray"] ?? ""),
        reason: typeof body?.reason === "string" ? body.reason : "",
      });

      send(res, 200, { ok: true, requested: true, expires_in: requested.expiresIn });
    }),

    // ── POST /gate/open — gövde {} ya da {"break_glass":"…"} ─────────────
    route("POST", "/gate/open", { gateExempt: true, bearer: true, lockoutKey: "gate", activity: false }, async (req, res, ctx) => {
      const actor = req.claims?.sub ?? "?";
      const body = await readJson(req);
      try {
        // 1 — hard kilit her şeyden önce (modül docstring'i, karar sırası).
        const current = gate.state();
        if (!current.open && current.hard) throw new GateError("hard_locked", "panik kilidi");

        // 2/3/4 — onay politikası. Kapı zaten açıksa politika ARANMAZ:
        // açık kapıyı tekrar açmak bir değişiklik değildir.
        if (!current.open) {
          const verdict = await authorizeOpen({ deps, req, ctx, actor, body });
          if (!verdict.ok) return send(res, verdict.status, verdict.body);
        }

        const state = await gate.open({ via: "api", actor });
        gateLockout.reset(ctx.ip);
        // Açılış anı etkinliktir: boştalık sayacı tam pencereyle başlasın,
        // yoksa saatler önceki son etkinlik kapıyı ilk turda kapatırdı.
        deps.activity?.touch?.();
        audit.write("gate_open_api", { ip: ctx.ip, actor, changed: state.changed });
        send(res, 200, { ok: true, open: true, hard: false });
      } catch (err) {
        if (err instanceof GateError && err.code === "hard_locked") {
          const failure = gateLockout.recordFailure(ctx.ip);
          audit.write("gate_open_hard_locked", { ip: ctx.ip, actor, count: failure.count });
          if (failure.locked) {
            await notifier.send(
              `🚨 cc_admin: panik kilidini API ile açma denemesi ${failure.count} kez tekrarlandı.\n` +
              `IP: ${ctx.ip}\nİstemci: ${actor}\nBu IP ${config.authLockoutMinutes} dakika kilitlendi.`,
            );
          }
          return send(res, 409, {
            ok: false,
            error: "hard_locked",
            detail: `Panik kilidi API ile açılamaz — Telegram'dan /gate-open ya da sunucuda ${config.disabledFlag} silinmeli.`,
          });
        }
        throw err;
      }
    }),

    // ── POST /gate/close — {"hard":false,"reason":"…"} ──────────────────
    route("POST", "/gate/close", { gateExempt: true, bearer: true, lockoutKey: "gate", activity: false }, async (req, res, ctx) => {
      const body = await readJson(req);
      const actor = req.claims?.sub ?? "?";
      const state = await gate.close({
        hard: Boolean(body?.hard),
        reason: typeof body?.reason === "string" ? body.reason : "",
        via: "api",
        actor,
      });
      gateLockout.reset(ctx.ip);
      // Kapanan kapının bekleyen/kullanılmamış onayı taşınmaz — yeniden açmak
      // yeniden sormayı gerektirir.
      gateApproval?.clear?.();
      audit.write("gate_close_api", { ip: ctx.ip, actor, hard: state.hard, changed: state.changed });
      // `hard`, İSTENEN değil GEÇERLİ olan değerdir: hard kilitliyken gelen
      // `{"hard":false}` isteği kilidi indirmez, yanıtta `true` görünür.
      send(res, 200, { ok: true, open: false, hard: state.hard });
    }),
  ];
}

/**
 * `/gate/open` yetkilendirmesi — onay VEYA break-glass.
 *
 * Onay akışı kapalıyken (varsayılan) `gateApproval.consume()` daima başarılıdır,
 * yani kapı bugünkü gibi doğrudan açılır. Bu fonksiyonun tek karar verdiği
 * durum, akış AÇIKKEN ortaya çıkar.
 *
 * @returns {Promise<{ok: true} | {ok: false, status: number, body: object}>}
 */
async function authorizeOpen({ deps, req, ctx, actor, body }) {
  const { config, audit, notifier, gateApproval, breakGlass, breakGlassLimiter, gateLockout } = deps;

  if (!gateApproval?.required) return { ok: true };

  // ── Break-glass — Telegram çöktüğünde son çare ───────────────────────
  const code = typeof body?.break_glass === "string" ? body.break_glass : "";
  if (code) {
    const limit = breakGlassLimiter.check(ctx.ip);
    if (!limit.allowed) {
      audit.write("break_glass_rate_limited", { ip: ctx.ip, actor });
      return { ok: false, status: 429, body: { ok: false, error: "rate_limited" } };
    }

    if (!breakGlass?.enabled) {
      audit.write("break_glass_not_configured", { ip: ctx.ip, actor });
      return { ok: false, status: 403, body: { ok: false, error: "approval_required", detail: "Break-glass yapılandırılmamış." } };
    }

    if (!breakGlass.verify(code)) {
      // Yanlış kod, kapı ucundaki IP kilidini besler: doğru kodu arayan biri
      // sınırsız deneme yapamamalı.
      const failure = gateLockout.recordFailure(ctx.ip);
      audit.write("break_glass_failed", { ip: ctx.ip, actor, count: failure.count });
      await notifier.send(
        `🚨 cc_admin: GEÇERSİZ break-glass kodu denendi.\n` +
        `IP: ${ctx.ip}\nİstemci: ${actor}\nDeneme: ${failure.count}` +
        (failure.locked ? `\nBu IP ${config.authLockoutMinutes} dakika kilitlendi.` : ""),
      );
      return { ok: false, status: 403, body: { ok: false, error: "approval_required" } };
    }

    // Başarılı kullanım SESSİZ KALMAZ (bkz. gate/break_glass.mjs): denetim
    // izine, Telegram'a ve — ağ yoksa — bildirim kuyruğuna düşer.
    audit.write("break_glass_used", { ip: ctx.ip, actor, ray: String(req.headers["cf-ray"] ?? "") });
    await notifier.send(
      `🔴 cc_admin kapısı BREAK-GLASS koduyla açıldı.\n` +
      `İstemci: ${actor}\nIP: ${ctx.ip}\nZaman: ${new Date().toISOString()}\n\n` +
      `Bunu sen yapmadıysan kodu HEMEN değiştir ve /gate-close hard yaz.`,
    );
    return { ok: true };
  }

  // ── Normal yol: owner'in onayı ────────────────────────────────────────
  const consumed = gateApproval.consume();
  if (consumed.ok) return { ok: true };

  audit.write("gate_open_approval_required", { ip: ctx.ip, actor, pending: gateApproval.isPending() });
  return {
    ok: false,
    status: 403,
    body: {
      ok: false,
      error: "approval_required",
      detail: gateApproval.isPending()
        ? "Onay isteği Telegram'a gönderildi, henüz cevaplanmadı."
        : "Önce POST /gate/request ile onay istenmeli.",
    },
  };
}
