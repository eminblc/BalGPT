#!/usr/bin/env node
/**
 * cc_admin PreToolUse hook — kilitlenme kalıplarının UYGULANDIĞI nokta.
 *
 * ══════════════════════════════════════════════════════════════════════
 * 99-ROOT BRIDGE HOOK'UNDAN FARKI
 * ══════════════════════════════════════════════════════════════════════
 * `scripts/claude-code-bridge/hooks/pre_tool_use.sh` şu üç satırla başlar:
 *
 *     if [ "$PERM_MODE" = "bypassPermissions" ]; then
 *       echo '{"decision":"approve"}'; exit 0
 *     fi
 *
 * cc_admin'de bu kısa devre YOKTUR. Bridge `bypassPermissions` ile çalışır ve
 * o kısa devre "izin sorma" anlamına gelir; cc_admin de bypassPermissions ile
 * çalışır (ajan serbest olmalı) ama kilitlenme kalıpları izin modundan
 * BAĞIMSIZ olarak her zaman değerlendirilir. Kısa devre bırakılsaydı tüm
 * lockout koruması ölü kod olurdu.
 *
 * İkinci fark: Bridge hook'u servise ulaşamazsa ONAYLAR ("Bridge yoksa
 * engelleme"). cc_admin hook'u aksini yapar — değerlendirme yapılamıyorsa
 * REDDEDER. Bridge'de yanlış tarafa düşmenin bedeli bir bekleyen onaydır;
 * burada bedeli, uzaktan erişimi olmayan bir makinedir.
 *
 * ══════════════════════════════════════════════════════════════════════
 * SÖZLEŞME
 * ══════════════════════════════════════════════════════════════════════
 * stdin  : {"session_id","cwd","tool_name","tool_input", …}
 * stdout : izin verilirse karar JSON'u (hem yeni `hookSpecificOutput` hem de
 *          eski `decision` alanı — CLI sürümleri arasında uyumluluk için)
 * çıkış  : 0 = izin, 2 = engelle (stderr'deki gerekçe modele iletilir)
 *
 * Bu dosya BİLEREK ince: karar mantığının tamamı `src/guard/decision.mjs`
 * içindedir ve orada testlenir.
 *
 * ══════════════════════════════════════════════════════════════════════
 * BEKLEYEN HOOK (CCA-CONFIRM-WAIT, 2026-12-07)
 * ══════════════════════════════════════════════════════════════════════
 * CONFIRM/BLOCK kalıbına takılan çağrı artık REDDEDİLMEZ: hook onay turunu
 * açar ve AYNI çağrıda bekler (vars. 30 dk, CC_ADMIN_CONFIRM_WAIT_SECONDS).
 * Onay tamamlanınca izin verir — komut yeniden üretilmediği için parmak izi
 * kayamaz. Çağıran onay bağlantısını iş durumundan alır (`pending_confirm`).
 *
 * ÜÇ KATMANLI FAIL-CLOSED:
 *   1. Bekleme, hook bütçesinin sonundan önce biter (`waitDeadlineAt`) → RED.
 *   2. BEKÇİ zamanlayıcı: bütçe dolarsa ne olursa olsun RED ile çıkılır.
 *      Gerekçe ölçülmüş bir davranıştır (Claude Code 2.1.282, 2026-12-07):
 *      CLI zaman aşımına düşen PreToolUse hook'unu SIGTERM ile öldürür ve
 *      araç ÇALIŞIR. Kararı CLI'nin zaman aşımından (settings.json, 2100 sn)
 *      önce hook'un KENDİSİ vermesi bu yüzden şarttır. (CCA-HOOK-ONFAILURE-1:
 *      settings.json'daki `onFailure: "block"` + CLI >= 2.1.295 pini CLI
 *      tarafını da kapatır; bu üç katman onun ÜSTÜNE ikinci savunmadır.)
 *   3. SIGTERM/SIGINT/SIGHUP (iş iptali süreç grubunu öldürür) → RED.
 * Üst süreç (CLI) ölürse bekleme kesilir; panik kilidi kurulursa da.
 */

import { assertGuardConfig, loadConfig } from "../src/config.mjs";
import { buildAudit, buildGate, buildGuard } from "../src/container.mjs";
import { applyConnectStrategy, STRATEGY_HAPPY_EYEBALLS } from "../src/net/happy_eyeballs.mjs";

const DENY_EXIT = 2;
const HOOK_STARTED_AT = Date.now();
/** Bekleme yolu, bekçiden bu kadar önce kendi kararını verir. */
const GRACEFUL_LEAD_MS = 5000;

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  return Buffer.concat(chunks).toString("utf-8");
}

function allow(reason = "") {
  process.stdout.write(JSON.stringify({
    decision: "approve",
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "allow",
      permissionDecisionReason: reason || "cc_admin: kilitlenme kalıbı yok",
    },
  }));
  process.exit(0);
}

function deny(reason) {
  // İki kanal birden: JSON kararı (yeni CLI) + exit 2 & stderr (her sürüm).
  process.stdout.write(JSON.stringify({
    decision: "block",
    reason,
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "deny",
      permissionDecisionReason: reason,
    },
  }));
  process.stderr.write(reason);
  process.exit(DENY_EXIT);
}

async function main() {
  const raw = await readStdin();

  let payload;
  try {
    payload = JSON.parse(raw || "{}");
  } catch (err) {
    deny(`cc_admin hook: tool çağrısı çözümlenemedi (fail-closed): ${err.message}`);
    return;
  }

  const config = loadConfig();

  // BEKÇİ — her şeyden önce kurulur (bkz. modül docstring'i, katman 2). Hızlı
  // yolda (FREE/WARN, milisaniyeler) hiç tetiklenmez: allow()/deny()
  // process.exit ile süreci bitirir.
  const watchdogMs = config.hookWatchdogSeconds * 1000;
  setTimeout(() => {
    deny(
      `cc_admin hook bekçisi: ${config.hookWatchdogSeconds} sn içinde karar verilemedi — ` +
      "komut ÇALIŞTIRILMADI (fail-closed). Onay geldiyse bile bu çağrı reddedildi; " +
      "gerekirse aynı komutu yeniden iste.",
    );
  }, watchdogMs);
  // Katman 3 — iptal/kapatma sinyali: varsayılan davranış (sessiz ölüm) CLI'ye
  // "hook başarısız" der ve bu sürümde araç ÇALIŞIR. Açıkça RED ver.
  for (const signal of ["SIGTERM", "SIGINT", "SIGHUP"]) {
    process.on(signal, () => deny(`cc_admin hook ${signal} aldı (iş iptali/kapatma) — komut ÇALIŞTIRILMADI.`));
  }

  // ── EN BAŞTA: giden bağlantı stratejisi ──────────────────────────────
  //
  // ÖLÇÜLEN ARIZA (2026-08-19): bu satır YALNIZCA `src/server.mjs`te vardı.
  // Ama BLOCK/CONFIRM bildirimini gönderen süreç servis DEĞİL, HER ARAÇ
  // ÇAĞRISINDA DOĞAN BU HOOK'tur — kendi `TelegramNotifier`ını kurar ve kendi
  // `fetch`ini açar. Ayar burada uygulanmadığı için hook, makinenin ölü IPv6
  // yolunda 10 sn'de zaman aşımına düşüyor, mesaj `notify_queue.jsonl`e
  // yazılıyordu. Kuyruğa yazılan kopyada onay bağlantısı MASKELENİR
  // (`queue_mask.mjs`) — yani servis kuyruğu sonradan boşaltsa bile owner'e
  // ulaşan mesajda JETON YOKTU. Sonuç: BLOCK'un ikinci jetonu hiçbir zaman
  // kullanılabilir hâlde gitmiyordu, guard fiilen onaylanamaz durumdaydı.
  //
  // Süreçte HİÇBİR fetch açılmadan önce uygulanmalıdır; bu yüzden yapılandırma
  // okunur okunmaz, kapı kontrolünden de önce. Ayrıntı: net/happy_eyeballs.mjs.
  const netStrategy = applyConnectStrategy({ attemptTimeoutMs: config.connectAttemptTimeoutMs });

  // Kill-switch — YALNIZCA hard (panik) kapatmada çalışan job durdurulur.
  // Soft kapatma "yeni istek alma" demektir, "uçuştaki işi yarıda kesmek"
  // demek değildir (bkz. gate/gate_service.mjs). Elle konmuş boş bayrak
  // dosyası hard sayılır, dolayısıyla `touch DISABLED` eski davranışı korur.
  //
  // MUAFİYET YOKTUR (SEC-SKILL-P16A-027). Eskiden `rm …/DISABLED` komutu hard
  // kilitte de geçerdi; ama muafiyet komut metnine bakıyordu (`rm` ile başlıyor
  // + yol alt dizgesi içeriyor), tek segment tam bayrak silme komutu istemiyordu:
  // `rm x; <herhangi komut> #…/DISABLED` ya da `rm -rf /opt/cc-admin
  // /var/lib/cc-admin/DISABLED` tüm kilidi atlatıyordu. Panik kilidi "ajan
  // yakalandı/credential sızdı" senaryosudur; kilidi kaldırma yetkisi o ajanda
  // OLAMAZ. Kilit yalnızca owner'in kanallarından açılır: Telegram /gate-open
  // ya da sunucuda bayrağı silmek (ikisi de bu hook'tan geçmez).
  const gate = buildGate(config).state();
  if (!gate.open && gate.hard) {
    deny(
      `cc_admin DEVRE DIŞI: ${config.disabledFlag} bayrağı hard (panik) kilidinde. ` +
      "Tüm araç çağrıları reddediliyor — kilidi kaldıracak komut da dahil. " +
      "Kilidi yalnızca owner kaldırabilir (Telegram'dan /gate-open ya da sunucuda " +
      "bayrak dosyasını silerek).",
    );
    return;
  }

  try {
    assertGuardConfig(config);
  } catch (err) {
    deny(`cc_admin hook yapılandırması eksik (fail-closed): ${err.message}`);
    return;
  }

  let guard;
  try {
    const audit = buildAudit(config);
    // Sessiz davranış farkı bu kanalda kabul edilemez: strateji uygulanamadıysa
    // bildirim yolu yine ölü demektir ve bunun İZİ olmalı. Yalnızca bozulmuş
    // durumda yazılır — her araç çağrısında bir satır, denetim kaydını boğardı.
    if (netStrategy.strategy !== STRATEGY_HAPPY_EYEBALLS) {
      audit.write("hook_net_strategy_degraded", {
        strategy: netStrategy.strategy,
        node: netStrategy.nodeVersion,
        detail: netStrategy.detail,
      });
    }
    const parentPid = process.ppid;
    guard = buildGuard(config, {
      audit,
      // Üst süreç (CLI) öldüyse kararı okuyacak kimse yok — beklemeyi kes.
      isAbandoned: () => {
        try { process.kill(parentPid, 0); return false; } catch (err) { return err?.code === "ESRCH"; }
      },
      waitDeadlineAt: HOOK_STARTED_AT + Math.max(0, watchdogMs - Math.min(GRACEFUL_LEAD_MS, watchdogMs / 2)),
    });
  } catch (err) {
    deny(`cc_admin hook başlatılamadı (fail-closed): ${err.message}`);
    return;
  }

  const verdict = await guard.decide({
    sessionId: payload.session_id || process.env.CC_ADMIN_SESSION_ID || "",
    toolName: payload.tool_name || "",
    toolInput: payload.tool_input || {},
    cwd: payload.cwd || "",
  });

  if (verdict.allow) allow(`cc_admin kademe: ${verdict.tier}`);
  else deny(verdict.reason);
}

main().catch((err) => {
  deny(`cc_admin hook beklenmedik hata (fail-closed): ${err?.message || err}`);
});
