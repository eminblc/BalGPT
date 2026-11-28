#!/usr/bin/env node
// EXEC-ENV-GUARD-1 / SEC-SKILL-P16A-010 — Bridge'in başlattığı her oturumun
// PreToolUse kancası (bkz. ../_env_guard.js, argv ../_cli_args.js).
// Korunan env dosyasına ya da süreç ortamına dokunan araç çağrısını reddeder; aksi halde hiçbir
// şey yazmadan çıkar (karar diğer kancalara / izin kipine kalır).
// Girdi okunamazsa REDDETMEZ: kanca bozulduğunda executor'ı kilitlemek yerine
// yasağı yalnız bu kanca uygular — bozuk girdi CLI'nin kendi hatasıdır.

import { decideEnvAccess } from "../_env_guard.js";

let raw = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => { raw += chunk; });
process.stdin.on("end", () => {
  let payload;
  try { payload = JSON.parse(raw); } catch { process.exit(0); }
  const reason = decideEnvAccess(payload?.tool_name, payload?.tool_input);
  if (reason) {
    process.stdout.write(JSON.stringify({
      hookSpecificOutput: {
        hookEventName: "PreToolUse",
        permissionDecision: "deny",
        permissionDecisionReason: reason,
      },
    }));
  }
  process.exit(0);
});
