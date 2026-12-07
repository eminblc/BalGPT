/**
 * `pending_confirm` — bekleyen onay turunun ÇAĞIRANA görünümü (CCA-CONFIRM-WAIT).
 *
 * Hook onay beklerken iş `running` kalır; çağıran (`rcc --admin`) onay
 * bağlantısını iş durumundan (`GET /jobs/{id}`) öğrenir — ajanın yanıt
 * metninden değil (iş bitmediği için yanıt yok).
 *
 * GÜVENLİK SÖZLEŞMESİ:
 *   • Yalnız İŞ SAHİBİ görür: çağıran rota job'ı `sub` ile süzer ve oturum adı
 *     (`admin_<sub>_<conv>`) istemciye bağlıdır.
 *   • Yalnız BİRİNCİ jetonun bağlantısı (`caller_url`) döner. İKİNCİ jeton
 *     (owner'in) kayıtta hiç yoktur — yalnız Telegram'a gider.
 *   • Komut önizlemesi sır maskeleyiciden geçer (audit/redact.mjs).
 */

import { DEFAULT_REDACTOR } from "../audit/redact.mjs";
import { headline } from "../guard/decision.mjs";

/**
 * @param {import("../guard/confirm.mjs").ApprovalStore} approvals
 * @param {string|null} sessionId
 * @returns {null|{fingerprint, tier, url, pattern, preview, expires_at, approvals, redeemed, required}}
 */
export function pendingConfirmFor(approvals, sessionId, { redactor = DEFAULT_REDACTOR } = {}) {
  if (!sessionId) return null;
  const record = approvals.pendingRecordsForSession(sessionId)[0];
  if (!record) return null;
  const [preview] = redactor.redact(headline(record.command_preview ?? "", 300));
  const pattern = (record.rules ?? []).map((r) => (r.title ? `${r.title} [${r.id}]` : r.id)).join(" · ");
  return {
    fingerprint: record.fingerprint,
    tier: record.tier,
    url: record.caller_url || record.caller_token || "",
    pattern,
    preview,
    expires_at: record.expires_at,
    approvals: `${record.redeemed.length}/${record.required}`,
    redeemed: record.redeemed.length,
    required: record.required,
  };
}
