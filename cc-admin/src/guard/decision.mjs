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
 *   BEKLEME KİPİ (CCA-CONFIRM-WAIT, 2026-12-07; `waiter` verilince — hook'ta
 *   CC_ADMIN_CONFIRM_WAIT_SECONDS > 0, varsayılan 1800): CONFIRM/BLOCK çağrısı
 *   REDDEDİLMEZ. Tur açılır (aynı jetonlar, aynı bildirimler), sonra AYNI çağrıda
 *   beklenir: onay tamamlanınca izin, ret/süre dolumu/iş iptali/panik kilidi/
 *   sahipsiz kalma → RED. Birinci jetonun bağlantısını çağıran iş durumundan
 *   (`pending_confirm`) alır; ajan jetonu görmez, komutu yeniden üretmez.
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
 *
 * ══════════════════════════════════════════════════════════════════════
 * BİLDİRİM TEK NOKTA DEĞİL — VE HİÇBİR ZAMAN KADEME DÜŞÜRMEZ
 * ══════════════════════════════════════════════════════════════════════
 * Her CONFIRM/BLOCK isteği İKİ yola birden bırakılır: cc_admin'in kendi
 * Telegram botu (birincil) ve `ApprovalSpool` üzerinden emergency-logs'un
 * AYRI botu (ikincil, farklı yığın — bkz. notify/approval_spool.mjs).
 *
 * Her ikisi de başarısız olursa BLOCK **CONFIRM'e düşürülmez.** Bu bilinçli:
 * kademe, komutun ne kadar tehlikeli olduğunu anlatır; bildirim kanalının
 * sağlığıyla ilgisi yoktur. "Haber veremiyorum, o hâlde daha az koruyayım"
 * kuralı, güvenliği tam da kontrolün en zayıf olduğu anda gevşetirdi — ve bir
 * saldırgan için bildirim kanalını bozmak, korumayı düşürmenin reçetesi
 * olurdu. Bunun yerine ajanın yanıtı durumu AÇIKÇA söyler ve belgelenmiş
 * kaçış yolunu (break-glass + ikinci erişim yolu) gösterir.
 *
 * ══════════════════════════════════════════════════════════════════════
 * MESAJ KISA, SAYFA UZUN
 * ══════════════════════════════════════════════════════════════════════
 * Telegram mesajı en fazla dört satırdır: kademe, tek satır komut özeti,
 * kim/nereden/kalan süre, bağlantı. Kural gerekçesi, tam komut metni ve
 * parmak izi gibi her şey `/confirm/{token}` SAYFASINDA durur. Sebep ölçülmüş
 * bir arızadır: uzun onay mesajı telefonda katlanıp okunmuyordu ve okunmayan
 * onay, refleks onaydır.
 */

import { ApprovalStore, ConfirmTicketService, RequestFingerprint, requiredTokens } from "./confirm.mjs";

const PREVIEW_CHARS = 500;

/**
 * ══════════════════════════════════════════════════════════════════════
 * ARAÇ ALLOWLIST'İ — bilinmeyen araç FREE geçmez
 * ══════════════════════════════════════════════════════════════════════
 * `LockoutMatcher` kuralları araç adına göre seçer (`BaseRule.appliesTo`) ve
 * `lockout_patterns.json` içindeki HER kural yalnızca aşağıdaki ilk gruptaki
 * adları listeler. Sonuç ölçüldü: hook `matcher: ".*"` ile TÜM araç
 * çağrılarını görüyor olsa da, tanımadığı bir ada sahip bir araç hiçbir
 * kurala uğramadan FREE dönüyordu —
 *
 *   tool_name = "mcp__fs__write_file", {path: "/etc/sudoers.d/cc-admin"} → FREE
 *
 * Bu, dosyanın en başındaki fail-closed ilkesinin tersidir: "bilmiyorum",
 * "zararsız" demek değildir. Bir MCP sunucusu eklendiğinde ya da CLI yeni bir
 * dosya/komut aracıyla geldiğinde, guard'ın kapsamı kod değişmeden sessizce
 * daralamaz — kapsam dışına düşen araç ÇALIŞMAZ.
 *
 * İki ayrı gruba bölünmesi bilinçli:
 *
 *   EVALUATED_TOOLS — kalıp kuralları bu adlara BAKAR (Bash komut metni,
 *     Write/Edit `file_path`…). Yeni bir kural tipi eklenirse ölçüm burada
 *     yapılır.
 *   INERT_TOOLS — kilitlenme yüzeyi OLMAYAN yerleşik araçlar: dosya yazmaz,
 *     komut çalıştırmaz. Listelenmeleri gerekiyor çünkü ajan bunları sürekli
 *     kullanır (özellikle `TodoWrite`); allowlist'ten dışlanmaları onarım
 *     kanalını her turda reddedilen çağrılarla doldururdu — "kullanılamayan
 *     bir onarım kanalı, korumadığı şeyden pahalıdır" (bkz. patterns.mjs
 *     `DataDeleteRule`). `Task` buradadır çünkü alt ajanın KENDİ araç
 *     çağrıları da ayrı ayrı bu hook'tan geçer.
 *
 * Yeni bir aracı buraya eklemek, onu kapsam DIŞINA çıkarmakla aynı şey
 * değildir: EVALUATED'a eklemek "kurallar bu adı da görsün" demektir ve
 * `lockout_patterns.json`daki ilgili kuralların `tools` listeleri de
 * güncellenmelidir.
 */
export const EVALUATED_TOOLS = Object.freeze([
  "Bash", "Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob", "Grep",
]);

/** Kilitlenme yüzeyi olmayan yerleşikler — bkz. yukarıdaki gerekçe. */
export const INERT_TOOLS = Object.freeze([
  "Task", "TodoWrite", "NotebookRead", "WebFetch", "WebSearch",
  "BashOutput", "KillShell", "KillBash", "ExitPlanMode", "SlashCommand",
  "AskUserQuestion", "ListMcpResources", "ReadMcpResource",
  // Claude Code 2.1.25x+ adları (2026-09-26): alt ajan aracı `Task` → `Agent`
  // oldu; WebFetch/WebSearch ertelenmiş araç — şeması `ToolSearch` ile yüklenir,
  // o reddedilince web araçları hiç kullanılamıyordu. `TaskOutput`/`TaskStop`
  // arka plan alt ajanının sonucunu okur/durdurur. Hiçbirinin dosya/servis
  // yüzeyi yok; alt ajanın KENDİ araç çağrıları yine bu hook'tan geçer.
  "Agent", "ToolSearch", "TaskOutput", "TaskStop",
]);

export const DEFAULT_ALLOWED_TOOLS = Object.freeze(
  new Set([...EVALUATED_TOOLS, ...INERT_TOOLS]),
);
/**
 * Onay sayfasında gösterilen tam metin için üst sınır. Parmak izi girdinin
 * TAMAMINI bağladığından sınır yalnızca kayıt şişmesini engelleyen bir emniyet
 * payıdır; aşılırsa kırpma sessiz kalmaz (`describeCallFull().truncated` →
 * sayfada uyarı).
 */
const FULL_COMMAND_CHARS = 200_000;
/** Telegram mesajındaki tek satırlık özet. */
const HEADLINE_CHARS = 160;

export class ToolCallGuard {
  /**
   * @param {object} deps
   * @param {import("./patterns.mjs").LockoutMatcher} deps.matcher
   * @param {ConfirmTicketService} deps.tickets
   * @param {ApprovalStore} deps.approvals
   * @param {import("../audit/audit_log.mjs").AuditLog} deps.audit
   * @param {{send(text: string): Promise<boolean>}} deps.notifier
   * @param {import("../notify/approval_spool.mjs").ApprovalSpool} [deps.spool] İkinci bildirim yolu
   * @param {import("./session_context.mjs").SessionContextStore} [deps.sessionContext] "isteyen kim"
   * @param {Iterable<string>} [deps.allowedTools] Kapsam dışı araç adları reddedilir (fail-closed)
   * @param {import("./approval_wait.mjs").ApprovalWaiter} [deps.waiter] Verilirse CONFIRM/BLOCK
   *   çağrısı REDDEDİLMEZ, aynı çağrıda onay BEKLENİR (CCA-CONFIRM-WAIT). Verilmezse
   *   eski kip: hemen reddedilir, ajan sonra aynı komutu tekrar dener.
   * @param {number} [deps.roundTtlSeconds] Bekleme kipinde onay turunun penceresi (vars. 1800)
   * @param {number|null} [deps.waitDeadlineAt] Bekleme için MUTLAK üst sınır (ms) — hook'un
   *   kendi bütçesi; CLI zaman aşımından ÖNCE karar verilsin diye (bkz. hooks/pre_tool_use.mjs)
   */
  constructor({
    matcher, tickets, approvals, audit, notifier, spool = null, sessionContext = null, ownerOnly = false, allowedTools = DEFAULT_ALLOWED_TOOLS,
    waiter = null, roundTtlSeconds = null, waitDeadlineAt = null, now = () => Date.now(),
  }) {
    this._matcher = matcher;
    this._ownerOnly = ownerOnly;
    this._allowedTools = allowedTools instanceof Set ? allowedTools : new Set(allowedTools);
    this._tickets = tickets;
    this._approvals = approvals;
    this._audit = audit;
    this._notifier = notifier;
    this._spool = spool;
    this._sessionContext = sessionContext;
    this._waiter = waiter;
    this._roundTtlSeconds = waiter ? (roundTtlSeconds ?? tickets?.ttlSeconds ?? 1800) : null;
    this._waitDeadlineAt = waitDeadlineAt;
    this._now = now;
  }

  /**
   * @param {{sessionId: string, toolName: string, toolInput: object, cwd?: string}} call
   * @returns {Promise<{allow: boolean, tier: string, reason: string, fingerprint: string, matches: object[], callerToken?: string}>}
   */
  async decide({ sessionId, toolName, toolInput, cwd = "" }) {
    const session = sessionId || "bilinmeyen-oturum";
    let verdict;
    let fingerprint;

    // 0 — KAPSAM. Kalıp kuralları araç ADINA göre seçilir; tanımadığımız bir ad
    // hiçbir kurala uğramaz ve "eşleşme yok" ile "zararsız" karışırdı. Onay
    // akışı AÇILMAZ: hangi yolun hangi alandan yazıldığını bilmediğimiz bir
    // araç için owner'e gösterilecek dürüst bir özet üretemeyiz — onaylanacak
    // bir şey yok, kapsam genişletilmeli (bkz. DEFAULT_ALLOWED_TOOLS).
    if (!this._allowedTools.has(toolName)) {
      // Bildirim GÖNDERİLMEZ: model reddi görüp aynı aracı denemeye devam
      // edebilir ve her denemede Telegram'a mesaj gitmesi, gerçek BLOCK/CONFIRM
      // isteklerini gürültüye gömerdi. İz denetim kaydındadır.
      this._audit.write("tool_denied_unknown_tool", {
        session, tool: toolName, tier: "BLOCK", cwd,
        preview: describeCall(toolName, toolInput),
      });
      return {
        allow: false, tier: "BLOCK", fingerprint: "", matches: [],
        reason:
          `REDDEDİLDİ — "${toolName}" cc_admin guard'ının kapsamı DIŞINDA (fail-closed).\n` +
          "Kilitlenme kalıpları yalnızca tanınan araçlar için değerlendirilebilir; " +
          "tanınmayan bir araç, korunan bir yola yazıp yazmadığı bilinmeden " +
          "çalıştırılamaz. Bu bir onay meselesi değildir — jeton üretilmedi, " +
          "beklemenin anlamı yok.\n" +
          `Kapsamdaki araçlar: ${[...this._allowedTools].join(", ")}.\n` +
          "Aynı işi bu araçlarla (ör. Bash / Read / Write) yap; gerçekten " +
          "gerekliyse owner'in aracı kapsama alması gerekir " +
          "(src/guard/decision.mjs → DEFAULT_ALLOWED_TOOLS).",
      };
    }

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
      // 1 — AÇIK RET, her şeyden önce. owner "hayır" dediyse ajan bunu zaman
      // aşımından ayırt edebilmeli: beklemeye devam etmek yerine yoluna
      // gitmeli. Mezar taşı tek kullanımlıktır; okunup silinir, böylece aynı
      // komut sonra tekrar denenirse SIFIRDAN yeni bir tur başlar.
      const rejected = this._approvals.takeRejection(fingerprint);
      if (rejected) {
        this._audit.write("tool_denied_rejected", {
          ...base,
          rejected_at: rejected.rejected?.at ?? 0,
          rejected_by: rejected.rejected?.identity ?? "",
          origin_session: rejected.origin_session ?? "",
        });
        return {
          allow: false, tier: verdict.tier, fingerprint, matches: verdict.matches,
          rejected: true,
          reason: this.#rejectedReason(preview),
        };
      }

      // 2 — Onay tamamlanmış mı? Oturum eşleşmesi ARANMAZ (bkz. confirm.mjs
      // "oturum bağı neden kaldırıldı"); tüketen oturum denetime yazılır.
      const approved = this._approvals.consume(fingerprint, session);
      if (approved) {
        this._audit.write("tool_allowed_after_confirm", {
          ...base,
          redeemed: approved.redeemed.length,
          origin_session: approved.origin_session ?? "",
          consumed_by_session: session,
          session_reused: Boolean(approved.origin_session && approved.origin_session !== session),
        });
        await this.#notify(this._ownerOnly ? `✅ cc_admin — onay alındı, son durum denetleniyor\n${headline(preview)}` : `✅ cc_admin — onaylanan komut çalıştırılıyor\n${headline(preview)}`);
        return { allow: true, tier: verdict.tier, reason: "", fingerprint, matches: verdict.matches };
      }

      // 3 — Aynı komut için zaten bekleyen bir tur var mı? Oturum farkı
      // ARTIK yeni tur başlatmaz: bugüne kadar farklı bir `-c` ile tekrarlanan
      // komut, verilmiş onayları çöpe atıp sayacı sıfırlıyordu.
      const pending = this._approvals.peek(fingerprint);
      if (pending && this._waiter) {
        // Bekleme kipi: aynı parmak izli ikinci istek AYNI turu bekler — yeni
        // jeton, yeni bildirim yok. Onayı hangisi önce tüketirse o çalışır.
        this._approvals.attachSession(fingerprint, session);
        this._audit.write("tool_confirm_wait_joined", {
          ...base,
          redeemed: pending.redeemed.length,
          required: pending.required,
          origin_session: pending.origin_session ?? "",
        });
        return await this.#awaitApproval({ verdict, fingerprint, session, base, preview, record: pending });
      }
      if (pending) {
        this._approvals.attachSession(fingerprint, session);
        // YENİ jeton üretilmez (aksi hâlde ajan tekrar tekrar deneyerek
        // Telegram'ı boğar ve her denemede yeni jeton üretilirdi).
        this._audit.write("tool_denied_pending", {
          ...base,
          redeemed: pending.redeemed.length,
          required: pending.required,
          origin_session: pending.origin_session ?? "",
          same_session: (pending.origin_session ?? "") === session,
        });
        return {
          allow: false, tier: verdict.tier, fingerprint, matches: verdict.matches,
          reason: this.#pendingReason(verdict, pending),
        };
      }

      const tickets = [];
      const ttl = this._roundTtlSeconds ?? undefined;
      for (let i = 0; i < required; i++) {
        tickets.push(this._tickets.mint({ fingerprint, sessionId: session, tier: verdict.tier, index: i, ttlSeconds: ttl }));
      }
      const requester = this.#requesterOf(session);
      const full = describeCallFull(toolName, toolInput, FULL_COMMAND_CHARS);
      const record = this._approvals.createPending({
        fingerprint, sessionId: session, tier: verdict.tier, required,
        nonces: tickets.map((t) => t.nonce), toolName,
        commandPreview: preview,
        // Sayfa TAM içeriği gösterir (Write/Edit için içerik/fark dahil);
        // Telegram yalnızca tek satırlık özeti.
        commandFull: full.text,
        commandTruncated: full.truncated,
        rules: verdict.matches.map((m) => ({ id: m.id, title: m.title, why_lockout: m.why_lockout })),
        requester,
        // Yönetim kipinde CONFIRM bağlantısı yalnız sahip kanalına gider.
        // Eski kipte CONFIRM jetonu `confirm_pending[].token` olarak istemciye de
        // görünür (eski /chat sözleşmesi, BLOCK'ta alan yok).
        callerToken: !this._ownerOnly && verdict.tier === "CONFIRM" ? tickets[0].token : "",
        // BLOCK için birinci jetonun bağlantısı — çağıran iş durumundan
        // okur (`pending_confirm.url`, yalnız job sahibi). İKİNCİ jeton (owner'in)
        // kayda HİÇ yazılmaz; yalnız Telegram'a ve ikinci bildirim yoluna gider.
        callerUrl: this._ownerOnly && verdict.tier === "CONFIRM" ? "" : tickets[0].url || tickets[0].token,
        ttlSeconds: ttl,
      });

      // Alarm sayacı (emergency-logs CCA-TOOLDENY) yalnız GERÇEK reddi saymalı:
      // bekleme kipinde tur açmak red değildir, ayrı olayla yazılır.
      this._audit.write(this._waiter ? "tool_confirm_wait_started" : "tool_denied_confirm_required", { ...base, required, requester });
      // owner'in tıklayacağı bağlantı: BLOCK'ta İKİNCİ jeton (ajanın görmediği),
      // CONFIRM'de tek jeton.
      const ownerTicket = verdict.tier === "BLOCK" ? tickets[1] : tickets[0];
      const notified = await this.#notify(this.#ownerMessage(verdict, preview, requester, ownerTicket, record));
      // İKİNCİ yol — birincil yolun sonucu ne olursa olsun bırakılır; ne
      // gönderileceğine emergency-logs karar verir (bkz. approval_spool.mjs).
      this.#spoolPending({ record, ticket: ownerTicket, requester, session, notified });

      if (this._waiter) {
        return await this.#awaitApproval({ verdict, fingerprint, session, base, preview, record, notified });
      }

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

  /**
   * Bekleme kipi — turun sonucunu karara çevirir. Yalnız `approved` izindir;
   * diğer her çıkış RED (bkz. approval_wait.mjs "fail-closed çıkışlar").
   */
  async #awaitApproval({ verdict, fingerprint, session, base, preview, record, notified = true }) {
    const deadlineMs = Math.min(
      record.expires_at,
      this._waitDeadlineAt ?? Number.POSITIVE_INFINITY,
    );
    const outcome = await this._waiter.wait({ fingerprint, session, deadlineMs });
    const waited = { waited_ms: outcome.waitedMs };
    const deny = (reason, extra = {}) => ({
      allow: false, tier: verdict.tier, fingerprint, matches: verdict.matches, reason, ...extra,
    });

    switch (outcome.kind) {
      case "approved": {
        const approved = outcome.record;
        this._audit.write("tool_allowed_after_confirm", {
          ...base, ...waited,
          redeemed: approved.redeemed.length,
          origin_session: approved.origin_session ?? "",
          consumed_by_session: session,
          session_reused: Boolean(approved.origin_session && approved.origin_session !== session),
        });
        await this.#notify(this._ownerOnly ? `✅ cc_admin — onay alındı, son durum denetleniyor\n${headline(preview)}` : `✅ cc_admin — onaylanan komut çalıştırılıyor\n${headline(preview)}`);
        return { allow: true, tier: verdict.tier, reason: "", fingerprint, matches: verdict.matches };
      }
      case "rejected": {
        const rejected = outcome.record;
        this._audit.write("tool_denied_rejected", {
          ...base, ...waited,
          rejected_at: rejected.rejected?.at ?? 0,
          rejected_by: rejected.rejected?.identity ?? "",
          origin_session: rejected.origin_session ?? "",
        });
        return deny(this.#rejectedReason(preview), { rejected: true });
      }
      case "expired":
      case "deadline": {
        this._approvals.releaseSession(fingerprint, session);
        this._audit.write("tool_denied_confirm_expired", { ...base, ...waited, kind: outcome.kind });
        await this.#notify(`⌛ cc_admin onay süresi doldu — komut ÇALIŞTIRILMADI\n${headline(preview)}`);
        return deny(this.#expiredReason(preview, outcome.waitedMs, notified));
      }
      case "consumed_elsewhere":
        this._audit.write("tool_denied_confirm_consumed_elsewhere", { ...base, ...waited });
        return deny(
          "REDDEDİLDİ — aynı komutun onayı başka bir oturumda kullanıldı (onay tek kullanımlıktır).\n" +
          `${headline(preview)}\n\n` +
          "Komut o oturumda çalıştı; burada tekrar çalıştırma. Gerçekten bir kez daha " +
          "gerekiyorsa yeniden çağır — yeni bir onay turu açılır.",
        );
      case "gate_hard":
        this._approvals.releaseSession(fingerprint, session);
        this._audit.write("tool_denied_confirm_gate_hard", { ...base, ...waited });
        return deny("REDDEDİLDİ — onay beklenirken cc_admin panik (hard) kilidine alındı. Komut çalıştırılmadı.");
      case "abandoned":
        this._approvals.releaseSession(fingerprint, session);
        this._audit.write("tool_confirm_wait_abandoned", { ...base, ...waited });
        return deny("REDDEDİLDİ — onay beklenirken CLI süreci sonlandı; komut çalıştırılmadı.");
      default:
        this._audit.write("tool_denied_confirm_closed", { ...base, ...waited });
        return deny(
          "REDDEDİLDİ — onay turu kapatıldı (iş iptal edildi ya da sona erdi); komut çalıştırılmadı.\n" +
          `${headline(preview)}`,
        );
    }
  }

  #expiredReason(preview, waitedMs, notified) {
    const minutes = Math.max(1, Math.round(waitedMs / 60_000));
    return (
      `REDDEDİLDİ — ONAY SÜRESİ DOLDU (${minutes} dk beklendi), komut çalıştırılmadı.\n` +
      `${headline(preview)}\n\n` +
      "Aynı komutu hemen tekrar deneme: yeni bir onay turu açar ve yine bekler. " +
      "Bu adımı atla, yapabildiğin her şeyi tamamla ve yanıtında hangi adımı neden " +
      "yapamadığını yaz; gerekirse çağıran işi yeniden başlatır." +
      (notified ? "" : "\n⚠️ Onay bildirimi Telegram'a ULAŞTIRILAMAMIŞTI — owner isteği görmemiş olabilir.")
    );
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
      `${queue} kuyruğuna yazıldı (bağlantıdaki jeton diske yazılırken maskelendi). ` +
      "owner bu isteği telefonunda GÖRMEMİŞ olabilir. İkinci bildirim yolu " +
      "(emergency-logs, ayrı bot) devreye girmiş olabilir — o da sessizse " +
      "kanal tamamen kopmuş demektir.\n" +
      (tokenCount > 1
        ? "BLOCK kademesi bu yüzden CONFIRM'e DÜŞÜRÜLMEZ: bildirim arızası, komutun " +
          "tehlikesini azaltmaz. İkinci jeton yalnızca owner'in kanallarında olduğu " +
          "için bu komut, kanal onarılmadan bu turda onaylanamaz.\n"
        : "Elindeki bağlantıyla onay yine de alınabilir (Cloudflare Access arkasından).\n") +
      "Belgelenmiş kaçış yolu owner'e aittir ve sende ÇALIŞTIRILMAZ: kapı için " +
      "break-glass kodu (`POST /gate/open {\"break_glass\":\"…\"}`), makineye " +
      "erişim için `deploy/second-access-path.md` (Tailscale + SSH). " +
      "Sen yapman gereken: bu adımı atla, yanıtında neyi neden yapamadığını ve " +
      "bildirim kanalının durumunu açıkça yaz."
    );
  }

  #pendingReason(verdict, pending) {
    return (
      `HÂLÂ ONAY BEKLİYOR (${pending.redeemed.length}/${pending.required}). ` +
      "Yeni jeton üretilmedi — owner'in bağlantıyı açıp ONAYLA'ya basması bekleniyor. " +
      "Sayaç komuta (parmak izine) bağlıdır: farklı bir oturumdan tekrar denemek " +
      "onayları sıfırlamaz, aynı kaydı bulur. " +
      "Aynı komutu birkaç dakika sonra tekrar dene ya da bu adımı atlayıp devam et."
    );
  }

  #rejectedReason(preview) {
    return (
      "REDDEDİLDİ — owner bu isteği onay sayfasından açıkça REDDETTİ " +
      "(zaman aşımı değil).\n" +
      `${headline(preview)}\n\n` +
      "Bu komutu tekrar deneme: onay beklemenin anlamı yok, ret bu turun " +
      "kararıdır. Bu adımı atla ve yanıtında neyi neden yapamadığını yaz. " +
      "Gerçekten gerekliyse owner'e NEDEN gerektiğini anlat ve onun tekrar " +
      "istemesini bekle — yeniden denenirse sıfırdan yeni bir onay turu başlar."
    );
  }

  /**
   * Telegram mesajı — EN FAZLA dört satır (modül docstring'i "mesaj kısa,
   * sayfa uzun"). Kural gerekçesi, tam komut ve parmak izi sayfadadır.
   */
  #ownerMessage(verdict, preview, requester, ticket, record) {
    const icon = verdict.tier === "BLOCK" ? "🛑" : "⚠️";
    const remaining = Math.max(0, Math.round((record.expires_at - this._now()) / 1000));
    const rule = verdict.matches[0]?.title ? ` · ${verdict.matches[0].title}` : "";
    const waiting = this._waiter ? " · ajan bekliyor" : "";
    const who = [
      requester.client_id || record.origin_session || "?",
      requester.job_id ? `iş ${String(requester.job_id).slice(0, 8)}` : "",
      requester.ray || requester.ip || "kaynak bilinmiyor",
      formatRemaining(remaining),
    ].filter(Boolean).join(" · ");
    return (
      `${icon} cc_admin onay istiyor (${verdict.tier}${verdict.tier === "BLOCK" ? ", 2 onay" : ""})${rule}${waiting}\n` +
      `${headline(preview)}\n` +
      `${who}\n` +
      `${ticket.url || ticket.token}`
    );
  }

  /** İsteği ikinci (bağımsız) bildirim yoluna bırakır — hata akışı bozmaz. */
  #spoolPending({ record, ticket, requester, session, notified }) {
    if (!this._spool) return;
    try {
      const path = this._spool.write({
        fingerprint: record.fingerprint,
        tier: record.tier,
        commandPreview: headline(record.command_preview),
        url: ticket.url || ticket.token,
        expiresAt: record.expires_at,
        telegramSent: notified,
        requester,
        session,
      });
      if (!path) this._audit.write("approval_spool_failed", { fingerprint: record.fingerprint });
    } catch (err) {
      this._audit.write("approval_spool_failed", { fingerprint: record.fingerprint, error: String(err?.message || err) });
    }
  }

  /** "İsteyen kim?" — servis tarafından bırakılmış oturum bağlamı (varsa). */
  #requesterOf(session) {
    const ctx = this._sessionContext?.read?.(session) ?? null;
    return {
      client_id: ctx?.client_id ?? clientIdFromSession(session),
      ip: ctx?.ip ?? "",
      ray: ctx?.ray ?? "",
      job_id: ctx?.job_id ?? "",
    };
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

/**
 * Tool çağrısını okunur bir özete indirger.
 * `limit` çağırana bırakılır: Telegram tek satır ister, onay sayfası tam metni.
 */
export function describeCall(toolName, toolInput, limit = PREVIEW_CHARS) {
  if (toolName === "Bash" && typeof toolInput?.command === "string") {
    return truncate(toolInput.command, limit);
  }
  const path = toolInput?.file_path || toolInput?.path || toolInput?.notebook_path;
  if (path) return `${toolName}: ${truncate(String(path), limit)}`;
  try {
    return `${toolName}: ${truncate(JSON.stringify(toolInput ?? {}), limit)}`;
  } catch {
    return toolName;
  }
}

/**
 * Onay SAYFASI için tam metin: parmak izi `tool_input`un tamamını bağladığı için
 * sahibin onayladığı şeyi eksiksiz görmesi gerekir. `describeCall` yalnızca yolu
 * gösterir (Telegram özeti); Write/Edit'te asıl risk içeriktedir (sudoers,
 * sshd_config…), bu yüzden burada içerik/fark da yer alır.
 *
 * @returns {{text: string, truncated: boolean}} `truncated` yalnızca `limit`
 *   aşıldığında doğrudur; sayfa bunu açıkça uyarır (kör onay olmasın).
 */
export function describeCallFull(toolName, toolInput, limit = FULL_COMMAND_CHARS) {
  const text = fullText(toolName, toolInput);
  if (text.length <= limit) return { text, truncated: false };
  return { text: `${text.slice(0, limit)}\n…[KESİLDİ: ${text.length - limit} karakter daha]`, truncated: true };
}

function fullText(toolName, toolInput) {
  const input = toolInput ?? {};
  if (toolName === "Bash" && typeof input.command === "string") return input.command;
  const path = input.file_path || input.path || input.notebook_path;
  const head = path ? `${toolName}: ${String(path)}` : String(toolName);
  const section = (label, body) => `\n── ${label} ──\n${String(body ?? "")}`;
  if (toolName === "Write") {
    return head + section(`yazılacak içerik (${String(input.content ?? "").length} karakter)`, input.content);
  }
  if (toolName === "Edit") {
    return head +
      (input.replace_all ? "\n(replace_all: tüm eşleşmeler değişir)" : "") +
      section("SİLİNECEK (old_string)", input.old_string) +
      section("YERİNE GELECEK (new_string)", input.new_string);
  }
  if (toolName === "MultiEdit" && Array.isArray(input.edits)) {
    return head + input.edits.map((e, i) =>
      `\n══ düzenleme ${i + 1}/${input.edits.length}${e?.replace_all ? " (replace_all)" : ""} ══` +
      section("SİLİNECEK (old_string)", e?.old_string) +
      section("YERİNE GELECEK (new_string)", e?.new_string)).join("");
  }
  if (toolName === "NotebookEdit") {
    const meta = ["cell_id", "cell_type", "edit_mode"].filter((k) => input[k] !== undefined).map((k) => `${k}=${input[k]}`).join(" ");
    return head + (meta ? `\n${meta}` : "") + section("yeni hücre kaynağı (new_source)", input.new_source);
  }
  // Bilinmeyen/diğer araçlar: girdinin TAMAMI (yol tek başına yetmez).
  try {
    return `${toolName}: ${JSON.stringify(input, null, 2)}`;
  } catch {
    return String(toolName);
  }
}

/**
 * Telegram mesajının TEK satırlık komut özeti. Satır sonları boşluğa çevrilir:
 * çok satırlı bir betik, dört satırlık mesaj sözleşmesini tek başına bozardı.
 */
export function headline(text, limit = HEADLINE_CHARS) {
  return truncate(String(text ?? "").replace(/\s+/g, " ").trim(), limit);
}

/** Kalan süre: iki dakikanın altında saniye, üstünde dakika ("30 dk"). */
export function formatRemaining(seconds) {
  return seconds >= 120 ? `${Math.round(seconds / 60)} dk` : `${seconds} sn`;
}

/** `admin_<client>_<conversation>` → `<client>`; bağlam dosyası yoksa yedek. */
export function clientIdFromSession(session) {
  const m = /^admin_([^_]+)_/.exec(String(session ?? ""));
  return m ? m[1] : "";
}

function truncate(text, limit = PREVIEW_CHARS) {
  const t = String(text);
  return t.length > limit ? `${t.slice(0, limit)}…` : t;
}
