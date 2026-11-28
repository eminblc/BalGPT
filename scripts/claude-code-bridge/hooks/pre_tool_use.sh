#!/bin/bash
# PreToolUse hook — Bridge'e araç onayı sorar, defer veya allow döner.
# FEAT-4: Kullanıcı bireysel araç çağrılarını WhatsApp/Telegram butonlarıyla onaylar.
#
# bypassPermissions modunda: doğrudan allow döner (mevcut davranış korunur).
# default modunda: Bridge /perm_check endpoint'ine sorar;
#   - approved → allow
#   - pending  → defer (CLI pause eder, Bridge kullanıcıya buton gönderir)
#   - Bridge yok / 401 / boş-bozuk yanıt → block (SEC-SKILL-P16A-028, açık başarısız değil)

PERM_MODE="${CLAUDE_CODE_PERMISSIONS:-bypassPermissions}"
BRIDGE_URL="${CLAUDE_BRIDGE_URL:-http://localhost:8013}"

# bypassPermissions modunda doğrudan onayla
if [ "$PERM_MODE" = "bypassPermissions" ]; then
  echo '{"decision":"approve"}'
  exit 0
fi

# Tool bilgisini stdin'den oku ve Bridge'e gönder
TOOL_INFO=$(cat)

# SEC-SKILL-P16A-030: `plan` kipi güvenilmeyen metin işleyen dahili çağrılar içindir
# (PDF içe aktarma, tarama/inceleme LLM sağlayıcısı). /perm_check Bridge'in GLOBAL
# kipine bakar (bypassPermissions) ve her şeyi onaylardı — bu yüzden kip burada,
# kancada zorlanır: yalnız salt-okunur araçlar geçer, gerisi (Bash/Write/Edit/Web…) engellenir.
if [ "$PERM_MODE" = "plan" ]; then
  TOOL_NAME=$(printf '%s' "$TOOL_INFO" | sed -n 's/.*"tool_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)
  case "$TOOL_NAME" in
    Read|Grep|Glob|LS|NotebookRead)
      echo '{"decision":"approve"}' ;;
    *)
      echo '{"decision":"block","reason":"plan modunda yalnız salt-okunur araçlar kullanılabilir"}' ;;
  esac
  exit 0
fi
# SEC-SKILL-P16A-028: kanca KAPALI başarısız olur. Bridge'e ulaşılamaz, 401 döner ya da
# yanıt kararsız/boş ise araç onaylanmaz. Kanca token'ı Bridge'in spawn ortamından gelir
# (API_KEY değil — yalnız /perm_check'i açar); oturum kipi başlıkla bildirilir.
fail_closed() {
  echo '{"decision":"block","reason":"Bridge onay servisi yanıt vermedi (güvenli taraf: engellendi)"}'
  exit 0
}

[ -n "${CLAUDE_BRIDGE_HOOK_TOKEN:-}" ] || fail_closed

RESPONSE=$(printf '%s' "$TOOL_INFO" | \
  curl -sf -X POST "${BRIDGE_URL}/perm_check" \
    -H "Content-Type: application/json" \
    -H "X-Bridge-Hook-Token: ${CLAUDE_BRIDGE_HOOK_TOKEN}" \
    -H "X-Bridge-Perm-Mode: ${PERM_MODE}" \
    -d @- \
    --max-time 5 \
    --no-progress-meter \
    2>/dev/null | head -1)

case "$RESPONSE" in
  *'"decision"'*|*'"permissionDecision"'*) echo "$RESPONSE" ;;
  *) fail_closed ;;
esac
