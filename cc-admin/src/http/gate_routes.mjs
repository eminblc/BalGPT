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
 */

import { GateError } from "../gate/gate_service.mjs";
import { notifyQueueDepth, readJson, route, send, storageSnapshot } from "./wire.mjs";

/**
 * @param {object} deps `createApp` bağımlılıkları (config, gate, audit, notifier, gateLockout)
 * @returns {Array<object>} route tanımları
 */
export function buildGateRoutes(deps) {
  const { config, gate, audit, notifier, gateLockout, storage } = deps;

  return [
    // ── GET /gate — durum (Bearer ister, scope istemez) ──────────────────
    route("GET", "/gate", { gateExempt: true, bearer: true }, async (req, res) => {
      const state = gate.state();
      send(res, 200, {
        open: state.open,
        hard: state.hard,
        since: state.since,
        reason: state.reason,
        // KARAR 3 — bildirim dürüstlüğü: kuyruk derinliği uzaktan görülebilmeli.
        notify_queue: notifyQueueDepth(notifier),
        // Aynı dürüstlük gerekçesi diske de uygulanır: kapı durumunu soran
        // istemci, diski ayrı bir çağrı yapmadan görsün. `/health` makinenin
        // İÇİNDEN çağrılır (Cloudflare kapısının dışında, loopback) — uzaktaki
        // istemcinin ulaşabildiği tek sağlık sinyali budur.
        storage: storageSnapshot(storage, audit),
      });
    }),

    // ── POST /gate/open — gövde YOK ─────────────────────────────────────
    route("POST", "/gate/open", { gateExempt: true, bearer: true, lockoutKey: "gate" }, async (req, res, ctx) => {
      const actor = req.claims?.sub ?? "?";
      try {
        const state = await gate.open({ via: "api", actor });
        gateLockout.reset(ctx.ip);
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
    route("POST", "/gate/close", { gateExempt: true, bearer: true, lockoutKey: "gate" }, async (req, res, ctx) => {
      const body = await readJson(req);
      const actor = req.claims?.sub ?? "?";
      const state = await gate.close({
        hard: Boolean(body?.hard),
        reason: typeof body?.reason === "string" ? body.reason : "",
        via: "api",
        actor,
      });
      gateLockout.reset(ctx.ip);
      audit.write("gate_close_api", { ip: ctx.ip, actor, hard: state.hard, changed: state.changed });
      // `hard`, İSTENEN değil GEÇERLİ olan değerdir: hard kilitliyken gelen
      // `{"hard":false}` isteği kilidi indirmez, yanıtta `true` görünür.
      send(res, 200, { ok: true, open: false, hard: state.hard });
    }),
  ];
}
