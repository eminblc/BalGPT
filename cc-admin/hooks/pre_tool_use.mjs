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
 */

import { assertGuardConfig, loadConfig } from "../src/config.mjs";
import { buildAudit, buildGate, buildGuard } from "../src/container.mjs";
import { applyConnectStrategy, STRATEGY_HAPPY_EYEBALLS } from "../src/net/happy_eyeballs.mjs";

const DENY_EXIT = 2;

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
  // Soft kapatma "yeni istek alma" demektir, "uçuştaki işi yarıda kes"
  // demek değildir (bkz. gate/gate_service.mjs). Elle konmuş boş bayrak
  // dosyası hard sayılır, dolayısıyla `touch DISABLED` eski davranışı korur.
  //
  // Bayrağı SİLMEK serbesttir (bkz. LOCK-DISABLED-FLAG) — ama silme işi de
  // bir tool çağrısıdır ve bayrak varken engellenirdi; bu yüzden `rm` muaf.
  const gate = buildGate(config).state();
  if (!gate.open && gate.hard && !isDisableFlagRemoval(payload, config.disabledFlag)) {
    deny(
      `cc_admin DEVRE DIŞI: ${config.disabledFlag} bayrağı hard (panik) kilidinde. ` +
      "Tüm araç çağrıları reddediliyor. Kilidi yalnızca owner kaldırabilir " +
      "(Telegram'dan /gate-open ya da bayrağı silerek).",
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
    guard = buildGuard(config, { audit });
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

/** `rm /var/lib/cc-admin/DISABLED` — kurtarma komutu, bayrak varken de geçer. */
function isDisableFlagRemoval(payload, flagPath) {
  const command = payload?.tool_input?.command;
  if (payload?.tool_name !== "Bash" || typeof command !== "string") return false;
  return /^\s*(sudo\s+)?(rm|unlink)\s/.test(command) && command.includes(flagPath);
}

main().catch((err) => {
  deny(`cc_admin hook beklenmedik hata (fail-closed): ${err?.message || err}`);
});
