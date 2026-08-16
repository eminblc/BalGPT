/**
 * ToolCallGuard — bir tool çağrısı için "çalışsın mı?" kararının verildiği yer.
 *
 * PreToolUse hook'u (`hooks/pre_tool_use.mjs`) bu sınıfın ince bir kabuğudur;
 * karar mantığı burada olduğu için testlerde HTTP/stdio olmadan doğrulanabilir.
 *
 * ══════════════════════════════════════════════════════════════════════
 * AKIŞ
 * ══════════════════════════════════════════════════════════════════════
 *   FREE     → izin ver, audit'e yaz
 *   WARN     → izin ver, audit + Telegram bilgi bildirimi
 *   CONFIRM  → onay kaydı tamamlanmışsa TÜKET ve izin ver; değilse 1 jeton
 *              üret, HEM Telegram'a HEM çağırana gönder, reddet
 *   BLOCK    → aynısı, 2 bağımsız jetonla: birincisi API yanıtında çağırana
 *              döner, ikincisi YALNIZ Telegram'a gider ve komutun tam metnini
 *              taşır
 *
 * ══════════════════════════════════════════════════════════════════════
 * FAIL-CLOSED
 * ══════════════════════════════════════════════════════════════════════
 * Değerlendirme sırasında beklenmedik bir hata olursa (kalıp dosyası
 * okunamıyor, onay deposu yazılamıyor, systemctl genişletmesi çalışmıyor)
 * karar REDDETMEK'tir. "Bilmiyorum" ile "zararsız" aynı şey değildir; bu
 * kanalın yanlış tarafa düşme maliyeti, kilitlenmiş bir makinedir.
 *
 * Bunun tek istisnası bildirim gönderimidir: Telegram'a ulaşılamaması kararı
 * DEĞİŞTİRMEZ (mesaj diske kuyruklanır) — aksi hâlde ağ kesintisi, ajanın
 * ağı onarmasını da imkânsız kılardı.
 *
 * ══════════════════════════════════════════════════════════════════════
 * BİLDİRİM DÜRÜSTLÜĞÜ (KARAR 3)
 * ══════════════════════════════════════════════════════════════════════
 * "Bildirim kararı değiştirmez" kuralı, "bildirim gitmemiş gibi davranılır"
 * anlamına GELMEZ. `TelegramNotifier.send()` kendi hatasını yutup `false`
 * döndüğü için, dönüş değeri kontrol edilmezse ret mesajı "Telegram'a
 * gönderildi" der ve owner hiçbir yerde uyarı görmez — acil durumda sessiz
 * kilitlenme. Bu yüzden `#notify()` dönüş değerine bakar, `notify_failed`
 * denetim olayını ateşler ve ret gerekçesine "ULAŞILAMADI + kuyruk yolu"
 * notunu ekler.
 */

import { ApprovalStore, ConfirmTicketService, RequestFingerprint, requiredTokens } from "./confirm.mjs";

const PREVIEW_CHARS = 500;

export class ToolCallGuard {
  /**
   * @param {object} deps
   * @param {import("./patterns.mjs").LockoutMatcher} deps.matcher
   * @param {ConfirmTicketService} deps.tickets
   * @param {ApprovalStore} deps.approvals
   * @param {import("../audit/audit_log.mjs").AuditLog} deps.audit
   * @param {{send(text: string): Promise<boolean>}} deps.notifier
   */
  constructor({ matcher, tickets, approvals, audit, notifier }) {
    this._matcher = matcher;
    this._tickets = tickets;
    this._approvals = approvals;
    this._audit = audit;
    this._notifier = notifier;
  }

  /**
   * @param {{sessionId: string, toolName: string, toolInput: object, cwd?: string}} call
   * @returns {Promise<{allow: boolean, tier: string, reason: string, fingerprint: string, matches: object[], callerToken?: string}>}
   */
  async decide({ sessionId, toolName, toolInput, cwd = "" }) {
    const session = sessionId || "bilinmeyen-oturum";
    let verdict;
    let fingerprint;

    try {
      verdict = this._matcher.evaluate({ tool_name: toolName, tool_input: toolInput, cwd });
      fingerprint = RequestFingerprint.of(toolName, toolInput);
    } catch (err) {
      // Kalıp değerlendirmesi çöktü → kapsamı bilmiyoruz → reddet.
      this._audit.write("hook_error", { session, tool: toolName, error: String(err?.message || err) });
      await this.#notify(`🚨 cc_admin: kalıp değerlendirmesi başarısız, komut REDDEDİLDİ.\nOturum: ${session}\nAraç: ${toolName}\nHata: ${err?.message || err}`);
      return { allow: false, tier: "BLOCK", reason: `Kalıp değerlendirmesi başarısız (fail-closed): ${err?.message || err}`, fingerprint: "", matches: [] };
    }

    const preview = describeCall(toolName, toolInput);
    const base = { session, tool: toolName, tier: verdict.tier, fingerprint, preview, cwd, rules: verdict.matches.map((m) => m.id) };

    if (verdict.tier === "FREE") {
      this._audit.write("tool_allowed", base);
      return { allow: true, tier: "FREE", reason: "", fingerprint, matches: [] };
    }

    if (verdict.tier === "WARN") {
      this._audit.write("tool_allowed_warn", base);
      await this.#notify(
        `⚠️ cc_admin — dikkat çeken komut ÇALIŞTIRILDI\n\n${preview}\n\n` +
        `Kural: ${verdict.matches.map((m) => m.title).join(" · ")}\nOturum: ${session}`,
      );
      return { allow: true, tier: "WARN", reason: "", fingerprint, matches: verdict.matches };
    }

    // ── CONFIRM / BLOCK ──────────────────────────────────────────────────
    const required = requiredTokens(verdict.tier);

    try {
      const approved = this._approvals.consume(fingerprint, session);
      if (approved) {
        this._audit.write("tool_allowed_after_confirm", { ...base, redeemed: approved.redeemed.length });
        await this.#notify(`✅ cc_admin — onaylanan komut çalıştırılıyor\n\n${preview}\n\nOturum: ${session}`);
        return { allow: true, tier: verdict.tier, reason: "", fingerprint, matches: verdict.matches };
      }

      const pending = this._approvals.peek(fingerprint);
      if (pending && pending.session_id === session) {
        // Aynı komut yeniden denendi ama onay tamamlanmadı — YENİ jeton
        // üretilmez (aksi hâlde ajan tekrar tekrar deneyerek Telegram'ı
        // boğar ve her denemede yeni jeton üretilirdi).
        this._audit.write("tool_denied_pending", { ...base, redeemed: pending.redeemed.length, required: pending.required });
        return {
          allow: false, tier: verdict.tier, fingerprint, matches: verdict.matches,
          reason: this.#pendingReason(verdict, pending),
        };
      }

      const tickets = [];
      for (let i = 0; i < required; i++) {
        tickets.push(this._tickets.mint({ fingerprint, sessionId: session, tier: verdict.tier, index: i }));
      }
      this._approvals.createPending({
        fingerprint, sessionId: session, tier: verdict.tier, required,
        nonces: tickets.map((t) => t.nonce), toolName, commandPreview: preview,
        // CONFIRM'de jeton `confirm_pending[].token` olarak istemciye de
        // görünür; BLOCK'ta kayda YAZILMAZ (ikinci jeton yalnız Telegram'da).
        callerToken: verdict.tier === "CONFIRM" ? tickets[0].token : "",
      });

      this._audit.write("tool_denied_confirm_required", { ...base, required });
      const notified = await this.#notify(this.#ownerMessage(verdict, preview, session, tickets));

      return {
        allow: false, tier: verdict.tier, fingerprint, matches: verdict.matches,
        // Her iki kademede de BİRİNCİ jeton çağırana döner. BLOCK'ta bu tek
        // başına yetmez (ikincisi yalnız Telegram'da); CONFIRM'de yeter —
        // ama yalnızca Cloudflare Access'in arkasından kullanılabilir.
        callerToken: tickets[0].token,
        callerUrl: tickets[0].url,
        reason: this.#denyReason(verdict, tickets, notified),
      };
    } catch (err) {
      this._audit.write("hook_error", { ...base, error: String(err?.message || err) });
      await this.#notify(`🚨 cc_admin: onay akışı başarısız, komut REDDEDİLDİ.\n\n${preview}\n\nHata: ${err?.message || err}`);
      return { allow: false, tier: verdict.tier, reason: `Onay akışı başarısız (fail-closed): ${err?.message || err}`, fingerprint, matches: verdict.matches };
    }
  }

  #denyReason(verdict, tickets, notified = true) {
    const rules = verdict.matches.map((m) => `• ${m.title} [${m.id}]\n  ${m.why_lockout}`).join("\n");
    if (verdict.tier === "BLOCK") {
      return (
        "REDDEDİLDİ — kendini kilitleme (self-lockout) riski, kademe BLOCK.\n" +
        `${rules}\n\n` +
        "Bu komut İKİ bağımsız onay jetonu gerektirir. Birincisi bu yanıtta " +
        `sana verildi:\n${tickets[0].url || tickets[0].token}\n` +
        "İkincisi YALNIZCA owner'in Telegram'ına gönderildi ve senin göremeyeceğin " +
        "bir jetondur. Her ikisi de onaylandıktan sonra AYNI komutu 5 dakika " +
        "içinde tekrar dene. Onay bekleyemiyorsan bu adımı atla ve yanıtında " +
        "neyi neden yapamadığını yaz." +
        this.#notifyNote(notified, 2)
      );
    }
    return (
      "REDDEDİLDİ — kendini kilitleme riski, kademe CONFIRM.\n" +
      `${rules}\n\n` +
      "Onay bağlantısı hem owner'in Telegram'ına gönderildi hem de sana " +
      `verildi:\n${tickets[0].url || tickets[0].token}\n` +
      "Tek onay yeterlidir; onaylandıktan sonra AYNI komutu 5 dakika içinde " +
      "tekrar dene." +
      this.#notifyNote(notified, 1)
    );
  }

  /**
   * Bildirim gerçekten gitti mi — ret mesajı bunu DÜRÜSTÇE söylemeli (KARAR 3).
   * BLOCK'ta ayrıca kritik bir bilgi taşır: ikinci jeton yalnız Telegram'da
   * olduğundan, bildirim gitmediyse o komut bu tur ONAYLANAMAZ.
   */
  #notifyNote(notified, tokenCount) {
    if (notified) return "";
    const queue = this._notifier?.queuePath || "/var/lib/cc-admin/notify_queue.jsonl";
    return (
      "\n\n⚠️ TELEGRAM'A ULAŞILAMADI — bildirim gönderilemedi, " +
      `${queue} kuyruğuna yazıldı. owner bu isteği telefonunda GÖRMEMİŞ olabilir.` +
      (tokenCount > 1
        ? " İkinci jeton yalnızca Telegram'da olduğu için Telegram düzelmeden bu komut onaylanamaz; " +
          "önce ağ/bildirim sorununu teşhis et ya da bu adımı atlayıp devam et."
        : " Elindeki bağlantıyla onay yine de alınabilir.")
    );
  }

  #pendingReason(verdict, pending) {
    return (
      `HÂLÂ ONAY BEKLİYOR (${pending.redeemed.length}/${pending.required}). ` +
      "Yeni jeton üretilmedi — owner'in Telegram'daki bağlantıyı açması bekleniyor. " +
      "Aynı komutu birkaç dakika sonra tekrar dene ya da bu adımı atlayıp devam et."
    );
  }

  #ownerMessage(verdict, preview, session, tickets) {
    const rules = verdict.matches.map((m) => `• ${m.title}\n  ${m.why_lockout}`).join("\n");
    if (verdict.tier === "BLOCK") {
      const second = tickets[1];
      return (
        "🛑 cc_admin — BLOCK kademesinde komut onayı isteniyor\n\n" +
        `KOMUTUN TAM METNİ:\n${preview}\n\n` +
        `NEDEN KİLİTLENME RİSKİ:\n${rules}\n\n` +
        `Oturum: ${session}\n\n` +
        "Bu komut iki bağımsız onay gerektirir. Aşağıdaki bağlantı SANA özeldir " +
        "(ajan onu göremez); diğerini ajanın kendisi kullanacak:\n" +
        `${second.url || second.token}\n\n` +
        "Onaylamak istemiyorsan hiçbir şey yapma — 5 dakika sonra kendiliğinden düşer."
      );
    }
    return (
      "⚠️ cc_admin — komut onayı isteniyor (CONFIRM)\n\n" +
      `KOMUT:\n${preview}\n\n` +
      `NEDEN:\n${rules}\n\n` +
      `Oturum: ${session}\n\n` +
      `Onayla: ${tickets[0].url || tickets[0].token}\n\n` +
      "Onaylamazsan 5 dakika sonra kendiliğinden düşer."
    );
  }

  /**
   * @returns {Promise<boolean>} bildirim GERÇEKTEN gitti mi (KARAR 3).
   * Hata kararı DEĞİŞTİRMEZ (modül docstring'i) — yalnızca görünür olur.
   */
  async #notify(text) {
    try {
      const sent = await this._notifier.send(text);
      if (!sent) {
        this._audit.write("notify_failed", {
          reason: "gonderilemedi",
          queue: this._notifier?.queuePath || "",
        });
      }
      return Boolean(sent);
    } catch (err) {
      this._audit.write("notify_failed", { error: String(err?.message || err) });
      return false;
    }
  }
}

/** Tool çağrısını tek satırlık okunur bir özete indirger. */
export function describeCall(toolName, toolInput) {
  if (toolName === "Bash" && typeof toolInput?.command === "string") {
    return truncate(toolInput.command);
  }
  const path = toolInput?.file_path || toolInput?.path || toolInput?.notebook_path;
  if (path) return `${toolName}: ${truncate(String(path))}`;
  try {
    return `${toolName}: ${truncate(JSON.stringify(toolInput ?? {}))}`;
  } catch {
    return toolName;
  }
}

function truncate(text) {
  const t = String(text);
  return t.length > PREVIEW_CHARS ? `${t.slice(0, PREVIEW_CHARS)}…` : t;
}
