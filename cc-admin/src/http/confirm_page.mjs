/**
 * Onay sayfası çizimi — `/confirm/{token}` yüzeyinin TEK HTML kaynağı (SRP).
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN AYRI DOSYA
 * ══════════════════════════════════════════════════════════════════════
 * `app.mjs` route tablosudur; içine üç ayrı sayfa şablonu gömmek onu iki işli
 * yapardı. Ayrıca sayfanın kendisi test edilebilir olmalı: "tam komut kırpılmadan
 * görünüyor mu", "ret düğmesi var mı", "jeton HTML'e sızmıyor mu" soruları
 * HTTP sunucusu ayağa kaldırmadan yanıtlanabilsin diye burası saf fonksiyondur.
 *
 * ══════════════════════════════════════════════════════════════════════
 * TASARIM KARARI — GET ARTIK ONAYLAMAZ
 * ══════════════════════════════════════════════════════════════════════
 * Eskiden bağlantıya tıklamak = onaylamaktı. İki sorunu vardı:
 *   1. **owner ne onayladığını görmüyordu.** Karar için gereken bilgi (tam
 *      komut, tetikleyen kural, gerekçe) Telegram mesajına sığmıyordu; mesaj
 *      uzadıkça okunmaz hâle geldi.
 *   2. **GET yan etkiliydi.** Bağlantı önizlemesi, tarayıcı ön-getirmesi ya da
 *      bir güvenlik tarayıcısı jetonu tüketebilirdi.
 * Artık GET yalnızca GÖSTERİR; onay/ret POST ister ve owner'in tıkladığı düğmeden
 * gelir. Düğmeler düz HTML `<form>` — JavaScript yok, telefonun tarayıcısı ne
 * olursa olsun çalışır.
 *
 * **Jeton sayfada görünür** (form action'ında): sayfayı görebilen taraf zaten
 * Cloudflare Access'i geçmiş olan taraftır ve jeton ona zaten verilmiştir.
 */

import { escapeHtml } from "./wire.mjs";

const STYLE = `body{font-family:system-ui,-apple-system,sans-serif;margin:0;padding:1.5rem;background:#111;color:#eee;line-height:1.5}
main{max-width:44rem;margin:0 auto}
h1{font-size:1.25rem;margin:0 0 .25rem}
.tier{display:inline-block;padding:.15rem .5rem;border-radius:.35rem;font-size:.8rem;font-weight:600}
.tier-BLOCK{background:#7f1d1d;color:#fecaca}
.tier-CONFIRM{background:#78350f;color:#fde68a}
pre{background:#000;padding:1rem;border-radius:.5rem;white-space:pre-wrap;word-break:break-all;color:#9ae6b4;font-size:.9rem}
dl{display:grid;grid-template-columns:auto 1fr;gap:.35rem 1rem;font-size:.9rem;margin:1rem 0}
dt{color:#9ca3af}
dd{margin:0;word-break:break-all}
.rule{background:#1f2937;border-left:3px solid #f59e0b;padding:.75rem 1rem;border-radius:0 .35rem .35rem 0;margin:.75rem 0}
.rule h3{font-size:.95rem;margin:0 0 .35rem}
.rule code{color:#fbbf24;font-size:.8rem}
.actions{display:flex;gap:.75rem;margin-top:1.5rem}
button{flex:1;padding:.9rem;border:0;border-radius:.5rem;font-size:1rem;font-weight:600;cursor:pointer}
.approve{background:#15803d;color:#fff}
.reject{background:#b91c1c;color:#fff}
.muted{color:#9ca3af;font-size:.85rem}`;

function page(title, body) {
  return `<!doctype html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>cc-admin — ${escapeHtml(title)}</title>
<style>${STYLE}</style></head>
<body><main>${body}</main></body></html>`;
}

/**
 * Karar sayfası — owner'in "onaylayayım mı?" sorusunu cevaplamak için ihtiyaç
 * duyduğu HER ŞEY burada; Telegram mesajında yalnızca özet + bağlantı kalır.
 *
 * @param {object} opts
 * @param {string} opts.token
 * @param {object} opts.record `ApprovalStore` kaydı
 * @param {number} opts.now
 */
export function decisionPage({ token, record, now = Date.now() }) {
  const tier = String(record.tier || "CONFIRM");
  const remaining = Math.max(0, Math.round((record.expires_at - now) / 1000));
  const step = `${record.redeemed.length + 1}/${record.required}`;
  const requester = record.requester || {};

  const rules = (record.rules || []).map((r) => `
    <div class="rule">
      <h3>${escapeHtml(r.title || "(başlıksız kural)")} <code>${escapeHtml(r.id || "-")}</code></h3>
      <div>${escapeHtml(r.why_lockout || "(gerekçe kayıtlı değil)")}</div>
    </div>`).join("");

  return page("Onay isteniyor", `
    <h1>cc_admin onay istiyor</h1>
    <span class="tier tier-${escapeHtml(tier)}">${escapeHtml(tier)}</span>
    <span class="muted">· ${escapeHtml(step)}. onay · ${remaining} sn kaldı</span>

    <h2 style="font-size:1rem;margin:1.25rem 0 .35rem">Çalıştırılmak istenen komut</h2>
    ${record.command_truncated ? '<p class="rule"><strong>⚠️ İçerik çok uzun, sayfada KESİLDİ.</strong> Onay, gösterilmeyen kısmı da kapsar; tamamını göremiyorsan REDDET.</p>' : ""}
    <pre>${escapeHtml(record.command_full || record.command_preview || "")}</pre>

    <h2 style="font-size:1rem;margin:1.25rem 0 .35rem">Neden kilitlenme riski</h2>
    ${rules || '<p class="muted">Kural ayrıntısı kayıtlı değil (eski biçim kayıt).</p>'}

    <h2 style="font-size:1rem;margin:1.25rem 0 .35rem">İstek</h2>
    <dl>
      <dt>Araç</dt><dd>${escapeHtml(record.tool_name || "-")}</dd>
      <dt>İstemci</dt><dd>${escapeHtml(requester.client_id || "-")}</dd>
      <dt>IP / CF-Ray</dt><dd>${escapeHtml(requester.ip || "-")} / ${escapeHtml(requester.ray || "-")}</dd>
      <dt>Oturum</dt><dd>${escapeHtml(record.origin_session || "-")}</dd>
      <dt>İstek zamanı</dt><dd>${escapeHtml(new Date(record.created_at).toISOString())}</dd>
      <dt>Kalan süre</dt><dd>${remaining} sn</dd>
      <dt>Onay durumu</dt><dd>${record.redeemed.length}/${record.required} verildi</dd>
    </dl>

    <div class="actions">
      <form method="post" action="/confirm/${encodeURIComponent(token)}/approve" style="flex:1">
        <button class="approve" type="submit">✅ ONAYLA</button>
      </form>
      <form method="post" action="/confirm/${encodeURIComponent(token)}/reject" style="flex:1">
        <button class="reject" type="submit">⛔️ REDDET</button>
      </form>
    </div>
    <p class="muted">Hiçbir şey yapmazsan istek ${remaining} sn sonra kendiliğinden düşer.
    REDDET, ajana zaman aşımından FARKLI bir sinyal verir: beklemeyi bırakır.</p>
  `);
}

/** Onay/ret sonrası sade sonuç sayfası. */
export function resultPage({ title, message, command = "" }) {
  return page(title, `
    <h1>${escapeHtml(title)}</h1>
    <p>${escapeHtml(message)}</p>
    ${command ? `<pre>${escapeHtml(command)}</pre>` : ""}
  `);
}

/** Hata sayfası (geçersiz/süresi dolmuş jeton). */
export function errorPage(message) {
  return page("Onaylanamadı", `<h1>Onaylanamadı</h1><p>${escapeHtml(message)}</p>`);
}
