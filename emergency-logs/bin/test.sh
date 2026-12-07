#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════════════
# test.sh — emergency-logs kural/eşik/maskeleme doğrulaması
#
# Bağımlılık yok, ağ yok: EL_DRY_RUN=1 ile Telegram'a gitmez, mesajları
# bir dosyaya yazar. Kaynak toplama EL_FAKE_BATCH ile atlanır; kurallar bu
# makineden ALINMIŞ GERÇEK log satırlarına uygulanır (uydurma değil —
# security.log / remote_audit.log / docker logs çıktılarından kopyalandı).
#
#   ./bin/test.sh            → tüm testler
#   ./bin/test.sh -v         → başarılı testlerin ayrıntısı da yazılır
#
# Çıkış kodu 0 = hepsi geçti.
# ══════════════════════════════════════════════════════════════════════════

set -u
VERBOSE=0
[ "${1:-}" = "-v" ] && VERBOSE=1

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(dirname "$HERE")"
SCRIPT="$HERE/emergency-logs.sh"

PASS=0; FAIL=0
ok()   { PASS=$((PASS+1)); [ "$VERBOSE" = 1 ] && printf '  \033[32mGECTI\033[0m  %s\n' "$1"; return 0; }
bad()  { FAIL=$((FAIL+1)); printf '  \033[31mKALDI\033[0m  %s\n' "$1"; [ -n "${2:-}" ] && printf '         → %s\n' "$2"; }
head_() { printf '\n\033[1m%s\033[0m\n' "$1"; }

TMP="$(mktemp -d /tmp/el-test.XXXXXX)"
trap 'rm -rf "$TMP"' EXIT

# Kural dosyaları gerçek olanlar; yalnız watch_files.list testte değiştirilir.
RULES_SRC="$REPO/rules"
RULES="$TMP/rules"; mkdir -p "$RULES"
cp "$RULES_SRC"/instant.rules "$RULES_SRC"/threshold.rules "$RULES_SRC"/redact.sed "$RULES/"
: > "$RULES/watch_files.list"

STATE="$TMP/state"; mkdir -p "$STATE"
OUT="$TMP/messages.txt"

# ── Gerçek örnek satırlar (bu makineden alındı) ──────────────────────────
mk_batch() {                       # mk_batch <dizin>
  local d="$1"; mkdir -p "$d"; local s
  for s in sec rcc raudit ractions ccaudit ccsvc sampleapp gitea; do : > "$d/$s"; done
}

SPOOL="$TMP/approval_spool"; mkdir -p "$SPOOL"

run_tick() {                       # run_tick <batch_dizini>
  EL_DRY_RUN=1 EL_DRY_RUN_OUT="$OUT" \
  EL_FAKE_BATCH="$1" EL_STATE_DIR="$STATE" EL_RULES_DIR="$RULES" \
  EL_APPROVAL_SPOOL="$SPOOL" \
  EL_NO_LOCK=1 EL_HEARTBEAT_HOUR=99 \
  EMERGENCY_BOT_TOKEN="8123456789:AAH_test_token_value_1234567890abcdef" \
  EMERGENCY_CHAT_ID="123456789" \
  bash "$SCRIPT" >>"$TMP/run.log" 2>&1
}

# NOT: `grep -c` eşleşme yoksa 0 YAZAR ve 1 DÖNER; `|| echo 0` eklenirse
# çıktı "0\n0" olur ve `[ -eq ]` patlar. Bu yüzden çıkış kodu yutuluyor.
msgs_containing() { local n; n="$(grep -c -- "$1" "$OUT" 2>/dev/null)"; printf '%s' "${n:-0}"; }

# ══════════════════════════════════════════════════════════════════════════
head_ "1) MASKELEME — sır mesaja düşmemeli"
# ══════════════════════════════════════════════════════════════════════════
redact_of() { printf '%s\n' "$1" | sed -E -f "$RULES/redact.sed"; }

check_redacted() {                 # check_redacted <ad> <girdi> <sizmamali>
  local out; out="$(redact_of "$2")"
  if printf '%s' "$out" | grep -qF "$3"; then
    bad "$1" "SIZDI: $out"
  else
    ok "$1"
  fi
}
check_kept() {                     # check_kept <ad> <girdi> <korunmali>
  local out; out="$(redact_of "$2")"
  if printf '%s' "$out" | grep -qF "$3"; then ok "$1"; else bad "$1" "kayboldu: $out"; fi
}

# sampleapp konteynerinde (bkz. EMERGENCY_DOCKER_CONTAINERS) GERÇEKTEN açık metin
# duran JWT (x-refresh-token) — en kritik vaka.
check_redacted "JWT (sampleapp x-refresh-token)" \
  '"x-refresh-token":"eyJAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA.BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB.CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC"' \
  'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9'

check_redacted "Telegram bot token" \
  'url=https://api.telegram.org/bot8123456789:AAHrandomsecretvalue0123456789abcdefghi/sendMessage' \
  'AAHrandomsecretvalue0123456789abcdefghi'

check_redacted "GitHub PAT (root_actions.log git remote -v)" \
  'origin https://owner:github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz@github.com/x.git' \
  'github_pat_11ABCDEFG0123456789'

check_redacted "Anthropic anahtari" \
  'ANTHROPIC_API_KEY=sk-ant-api03-AbCdEfGh12345678901234567890' 'sk-ant-api03-AbCdEfGh'

check_redacted "anahtar=deger (CC_ADMIN_CLIENT_SECRET)" \
  'CC_ADMIN_CLIENT_SECRET=1a2b3c4d5e6f7a8b9c0d' '1a2b3c4d5e6f7a8b9c0d'

for _n in SYSTEM_PSSWRD BACKUP_ENCRYPTION_KEY REMOTE_PASSWORD_HASH ADMIN_HASH; do
  check_redacted "anahtar adi $_n (SEC-SKILL-P16A-022)" "$_n=Zq7fakeValue12345" 'Zq7fakeValue12345'
done

check_redacted "MINIO parolasi (remote_audit pty_stdin)" \
  "pty_stdin: line='export MINIO_ROOT_PASSWORD=Zx9QwErTy1234567890AbCdEf'" 'Zx9QwErTy1234567890AbCdEf'

# Parola değişkenden gelir: kaynakta URI'ye gömülü düz parola kalıbı olmasın (Sonar S6698).
url_pw='SuperGizli123'
check_redacted "URL'ye gomulu parola" \
  "postgresql://admin:${url_pw}@localhost:5432/db" "$url_pw"

check_redacted "Bearer token" \
  'authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789' 'abcdefghijklmnopqrstuvwxyz0123456789'

# Aşırı maskelemenin teşhisi öldürmediği yer — bunlar KORUNMALI.
check_kept "guvenli deger korunur (hard=false)" '{"event":"gate_close_api","hard":false}' 'false'
check_kept 'env referansi korunur ($VAR)'       'CC_ADMIN_JWT_SECRET=$JWT_FROM_ENV'      '$JWT_FROM_ENV'
check_kept "sayac alani korunur (input_tokens)" '{"input_tokens":33,"output_tokens":1200}' '1200'
check_kept "olay tipi okunur kalir"             '{"event":"auth_token_issued","ip":"1.2.3.4"}' 'auth_token_issued'

# Telefon/chat_id → son 4 hane kalır (PII, sır değil).
out="$(redact_of 'security: Yetkisiz sender: 905321234567')"
if printf '%s' "$out" | grep -q '\*\*\*\*4567' && ! printf '%s' "$out" | grep -q '905321234'; then
  ok "telefon kismi maskesi (son 4 hane kalir)"
else bad "telefon kismi maskesi" "$out"; fi

# ══════════════════════════════════════════════════════════════════════════
head_ "2) ANINDA KURALLAR — nadir + başarılı erişim"
# ══════════════════════════════════════════════════════════════════════════
B="$TMP/b1"; mk_batch "$B"; : > "$OUT"
cat > "$B/ccaudit" <<'EOF'
{"ts":"2026-08-16T16:04:23.333Z","event":"auth_token_issued","ip":"203.0.113.9","client_id":"macbook_pro","scope":"chat","redacted":0}
{"ts":"2026-08-16T16:04:24.100Z","event":"job_started","job_id":"90bc8632-cb38-4e4b","session":"fecadfbf","client_id":"macbook_pro","redacted":0}
{"ts":"2026-08-16T16:05:00.000Z","event":"confirm_redeemed","ip":"203.0.113.9","fingerprint":"70444ddd","tier":"BLOCK","redeemed":2,"required":2,"satisfied":true,"identity":"owner@example.com"}
{"ts":"2026-08-16T16:06:00.000Z","event":"gate_open_api","ip":"203.0.113.9","actor":"telegram","changed":true,"redacted":0}
{"ts":"2026-08-16T16:07:00.000Z","event":"gate_close_api","ip":"203.0.113.9","actor":"api","hard":false,"changed":true}
EOF
cat > "$B/raudit" <<'EOF'
{"asctime": "2026-08-16 18:10:00,000", "name": "backend.features.pty_sessions_audit", "levelname": "INFO", "message": "pty_open: term_id='eed434bbb5d5' rows=40 cols=120", "funcName": "open", "lineno": 200}
{"asctime": "2026-08-16 18:11:00,000", "name": "backend.features.pty_sessions_audit", "levelname": "INFO", "message": "pty_totp_verified: term_id='eed434bbb5d5'", "funcName": "verify", "lineno": 300}
EOF
run_tick "$B"

for pair in "CCA-TOKEN:token uretildi" "CCA-JOB:job basladi" "CCA-BLOCK-OK:BLOCK komut onayi" \
            "CCA-GATE-OPEN:kapisi ACILDI" "CCA-GATE-CLOSE:kapisi KAPATILDI" \
            "N99-PTY-OPEN:web terminali ACILDI" "N99-PTY-TOTP:TOTP ile onaylandi"; do
  id="${pair%%:*}"
  if [ "$(msgs_containing "$id")" -ge 1 ]; then ok "aninda bildirim: $id"
  else bad "aninda bildirim: $id" "mesaj uretilmedi"; fi
done

# Anında kurallar EŞİĞE TABİ OLMAMALI: tek olay = tek mesaj, beklemeden.
if grep -q '🚨' "$OUT"; then ok "aninda mesajlar 🚨 ile isaretli"; else bad "aninda mesaj isareti"; fi

# pty_attach BİLEREK anında değil (oturum başına ~6 kez tetikleniyor).
B2="$TMP/b1b"; mk_batch "$B2"; : > "$OUT"
printf '%s\n' '{"asctime": "2026-08-16 18:12:00,000", "message": "pty_attach: term_id='"'"'eed434bbb5d5'"'"'"}' > "$B2/raudit"
run_tick "$B2"
if [ "$(msgs_containing 'N99-PTY')" -eq 0 ]; then ok "pty_attach aninda bildirilmiyor (gurultu kontrolu)"
else bad "pty_attach aninda bildirilmemeli" "$(cat "$OUT")"; fi

# SEC-SKILL-P16A-040: dış girdi (honeypot User-Agent, iç içe client_id) kural
# anahtar sözcüğünü taşısa bile yüksek değerli uyarıyı TAKLİT edememeli.
B3="$TMP/b1c"; mk_batch "$B3"; : > "$OUT"
cat > "$B3/raudit" <<'EOF'
{"asctime": "2026-11-28 02:20:13,240", "name": "backend.routers.honeypot_router", "levelname": "WARNING", "message": "honeypot_router: tetiklendi — path=/wp-login.php host=example.invalid ip=127.0.0.1 cf_ip=1.2.3.4 ua='pty_open: pty_totp_verified' banned=True already_banned=False", "funcName": "x", "lineno": 1}
{"asctime": "2026-11-28 02:21:00,000", "name": "backend.features.pty_sessions_audit", "levelname": "INFO", "message": "pty_stdin: term_id='a' line='echo pty_open: pty_totp_verified'", "funcName": "x", "lineno": 1}
EOF
cat > "$B3/ccaudit" <<'EOF'
{"ts":"2026-11-28T02:22:00.000Z","event":"auth_invalid_client","ip":"203.0.113.9","client_id":{"event":"confirm_redeemed","tier":"BLOCK"},"count":1,"redacted":0}
{"ts":"2026-11-28T02:23:00.000Z","event":"auth_invalid_client","ip":"203.0.113.9","client_id":"x\",\"event\":\"job_started\"","count":1,"redacted":0}
EOF
run_tick "$B3"
if [ "$(msgs_containing 'N99-PTY')" -eq 0 ] && [ "$(msgs_containing 'CCA-')" -eq 0 ]; then
  ok "dis girdi (UA / client_id) aninda uyariyi taklit edemiyor"
else bad "anahtar sozcuk iceren dis girdi uyari uretti" "$(cat "$OUT")"; fi

# ══════════════════════════════════════════════════════════════════════════
head_ "2b) ANINDA TEKRAR BASTIRMA — ilk olay anında, tekrarlar susar"
# ══════════════════════════════════════════════════════════════════════════
# Ölçüm gerekçesi: auth_token_issued kurulum saatinde 38 kez tetiklendi.
# Bastırma olmasaydı tek saatte 38 mesaj → bot susturulur → sistem ölür.
rm -rf "$STATE"; mkdir -p "$STATE"
TOK='{"ts":"2026-08-16T16:04:23.333Z","event":"auth_token_issued","ip":"203.0.113.9","client_id":"rcc-macbook"}'

B="$TMP/b2c"; mk_batch "$B"; : > "$OUT"
printf '%s\n' "$TOK" > "$B/ccaudit"
run_tick "$B"
if [ "$(msgs_containing 'CCA-TOKEN')" -eq 1 ]; then ok "ilk token olayi ANINDA bildirildi (gecikme yok)"
else bad "ilk token olayi" "$(cat "$OUT")"; fi

: > "$OUT"                       # aynı imzadan 10 tekrar daha
B="$TMP/b2d"; mk_batch "$B"
for i in 1 2 3 4 5 6 7 8 9 10; do printf '%s\n' "$TOK"; done > "$B/ccaudit"
run_tick "$B"
if [ "$(msgs_containing 'CCA-TOKEN')" -eq 0 ]; then ok "10 tekrar → 0 mesaj (30 dk pencere)"
else bad "tekrar bastirma calismadi" "$(msgs_containing 'CCA-TOKEN') mesaj"; fi

# Bilgi kaybolmamalı: bastırılan tekrarlar events.log'a yazılır.
if [ "$(grep -c 'instant-repeat' "$STATE/events.log" 2>/dev/null)" -eq 10 ]; then
  ok "bastirilan 10 tekrar events.log'a yazildi (heartbeat'te gorunur)"
else bad "bastirilan tekrarlar kaydedilmedi" "$(grep -c 'instant-repeat' "$STATE/events.log" 2>/dev/null)"; fi

# FARKLI bir IP = farklı imza = bastırma UYGULANMAZ (asıl sinyal korunur).
: > "$OUT"; B="$TMP/b2e"; mk_batch "$B"
printf '%s\n' "${TOK/203.0.113.9/198.51.100.200}" > "$B/ccaudit"
run_tick "$B"
if [ "$(msgs_containing 'CCA-TOKEN')" -eq 1 ]; then ok "FARKLI IP bastirilmaz → 'yapmadigim erisim' sinyali korunur"
else bad "farkli IP bastirilmamaliydi" "$(cat "$OUT")"; fi

# Bastırma penceresi dolunca tekrar bildirilir.
: > "$OUT"
for f in "$STATE"/cooldown/i-*; do [ -e "$f" ] && printf '%s\n' "$(( $(date +%s) - 7200 ))" > "$f"; done
B="$TMP/b2f"; mk_batch "$B"; printf '%s\n' "$TOK" > "$B/ccaudit"
run_tick "$B"
if [ "$(msgs_containing 'CCA-TOKEN')" -eq 1 ]; then ok "bastirma penceresi dolunca tekrar bildiriliyor"
else bad "pencere sonrasi bildirim" "$(cat "$OUT")"; fi

# Gerçekten nadir olaylarda bastırma YOK: BLOCK onayı her seferinde gider.
rm -rf "$STATE"; mkdir -p "$STATE"
: > "$OUT"; B="$TMP/b2g"; mk_batch "$B"
BLK='{"ts":"2026-08-16T16:05:00.000Z","event":"confirm_redeemed","ip":"203.0.113.9","tier":"BLOCK","satisfied":true}'
printf '%s\n%s\n' "$BLK" "$BLK" > "$B/ccaudit"
run_tick "$B"
if [ "$(msgs_containing 'CCA-BLOCK-OK')" -eq 2 ]; then ok "BLOCK onayi HIC bastirilmaz (2 olay = 2 mesaj)"
else bad "BLOCK onayi bastirilmamali" "$(msgs_containing 'CCA-BLOCK-OK') mesaj"; fi

# ══════════════════════════════════════════════════════════════════════════
head_ "3) EŞİK — 15 dk içinde >3 olay → TEK mesaj"
# ══════════════════════════════════════════════════════════════════════════
rm -rf "$STATE"; mkdir -p "$STATE"
HONEY='{"asctime": "2026-08-16 18:21:09,970", "name": "backend.routers.honeypot_router", "levelname": "WARNING", "message": "honeypot_router: tetiklendi — path=/wp-login.php host=example.invalid ip=127.0.0.1 cf_ip(doğrulanmamış)=31.143.59.28 ua='"'"'curl/8.0'"'"' banned=False already_banned=False", "funcName": "_handle_honeypot_hit", "lineno": 163}'

B="$TMP/b3"; mk_batch "$B"; : > "$OUT"
for i in 1 2 3; do printf '%s\n' "$HONEY"; done > "$B/sec"
run_tick "$B"
if [ "$(msgs_containing 'N99-HONEY')" -eq 0 ]; then ok "3 olay → mesaj YOK (esik >3, esit degil)"
else bad "3 olayda mesaj gitmemeliydi" "$(cat "$OUT")"; fi

# 4. olay eşiği aşırır.
B="$TMP/b3b"; mk_batch "$B"; : > "$OUT"
printf '%s\n' "$HONEY" > "$B/sec"
run_tick "$B"
if [ "$(msgs_containing 'N99-HONEY')" -eq 1 ]; then ok "4. olay → TEK esik mesaji"
else bad "4. olayda tek mesaj beklenirdi" "$(cat "$OUT")"; fi

if grep -q '4 olay / son 15 dk' "$OUT"; then ok "mesajda sayac ve pencere var"
else bad "sayac/pencere satiri" "$(grep '⚠️' -A2 "$OUT" | head -5)"; fi


# ══════════════════════════════════════════════════════════════════════════
head_ "4) COOLDOWN — uyarı sonrası aynı imza 30 dk susar"
# ══════════════════════════════════════════════════════════════════════════
B="$TMP/b4"; mk_batch "$B"; : > "$OUT"
for i in 1 2 3 4 5 6; do printf '%s\n' "$HONEY"; done > "$B/sec"
run_tick "$B"
if [ "$(msgs_containing 'N99-HONEY')" -eq 0 ]; then ok "cooldown acikken 6 olay daha → mesaj YOK"
else bad "cooldown calismadi" "$(cat "$OUT")"; fi

# Cooldown'ı geçmişe alıp süresinin dolmasını taklit et.
sh_file="$(ls "$STATE"/cooldown/ 2>/dev/null | head -1)"
if [ -n "$sh_file" ]; then
  printf '%s\n' "$(( $(date +%s) - 3600 ))" > "$STATE/cooldown/$sh_file"
  B="$TMP/b4b"; mk_batch "$B"; : > "$OUT"
  for i in 1 2 3 4; do printf '%s\n' "$HONEY"; done > "$B/sec"
  run_tick "$B"
  if [ "$(msgs_containing 'N99-HONEY')" -eq 1 ]; then ok "cooldown dolunca tekrar bildiriliyor"
  else bad "cooldown sonrasi bildirim" "$(cat "$OUT")"; fi
else
  bad "cooldown dosyasi olusmadi"
fi

# İmza ayrımı: farklı IP = farklı imza = ayrı sayaç.
rm -rf "$STATE"; mkdir -p "$STATE"
B="$TMP/b4c"; mk_batch "$B"; : > "$OUT"
{ for i in 1 2 3 4; do printf '%s\n' "$HONEY"; done
  for i in 1 2 3 4; do printf '%s\n' "${HONEY/31.143.59.28/198.51.100.7}"; done; } > "$B/sec"
run_tick "$B"
if [ "$(msgs_containing 'N99-HONEY')" -eq 2 ]; then ok "farkli IP → ayri imza → ayri mesaj"
else bad "imza ayrimi (IP)" "beklenen 2, bulunan $(msgs_containing 'N99-HONEY')"; fi

# CCA-CONFIRM-WAIT: bekleyen onay turu RED sayılmaz (2026-12-07: paralel işler
# 15 dk'da 7 tur açtı, alarm boşuna düştü); yalnız ret / süre dolumu sayılır.
rm -rf "$STATE"; mkdir -p "$STATE"
WAIT='{"ts":"2026-12-07T10:00:00.000Z","event":"tool_confirm_wait_started","session":"admin_m_c1","tier":"BLOCK"}'
B="$TMP/b3c"; mk_batch "$B"; : > "$OUT"
for i in 1 2 3 4 5 6 7; do printf '%s\n' "$WAIT"; done > "$B/ccaudit"
run_tick "$B"
if [ "$(msgs_containing 'CCA-TOOLDENY')" -eq 0 ]; then ok "7 bekleyen onay turu → CCA-TOOLDENY YOK"
else bad "bekleyen tur red sayilmamaliydi" "$(cat "$OUT")"; fi

EXP='{"ts":"2026-12-07T10:30:00.000Z","event":"tool_denied_confirm_expired","session":"admin_m_c1","tier":"BLOCK"}'
REJ='{"ts":"2026-12-07T10:30:00.000Z","event":"tool_denied_rejected","session":"admin_m_c1","tier":"BLOCK"}'
B="$TMP/b3d"; mk_batch "$B"; : > "$OUT"
{ for i in 1 2 3; do printf '%s\n' "$EXP"; done; for i in 1 2 3; do printf '%s\n' "$REJ"; done; } > "$B/ccaudit"
run_tick "$B"
if [ "$(msgs_containing 'CCA-TOOLDENY')" -eq 1 ]; then ok "6 gercek red (sure dolumu + ret) → TEK CCA-TOOLDENY"
else bad "gercek redler sayilmali" "$(msgs_containing 'CCA-TOOLDENY') mesaj"; fi

# ══════════════════════════════════════════════════════════════════════════
head_ "5) GÜRÜLTÜ KESİCİ — gitea info/refs 401'i ALARM DEĞİLDİR"
# ══════════════════════════════════════════════════════════════════════════
# Ölçüm: bu makinede ~3 dakikada bir, günde ~480 satır. git HTTP kimlik
# doğrulama el sıkışmasının normal ilk adımı. Hariç tutulmazsa bu tek imza
# eşik sistemini doldurur ve gerçek sinyali gömer.
rm -rf "$STATE"; mkdir -p "$STATE"
B="$TMP/b5"; mk_batch "$B"; : > "$OUT"
for i in 1 2 3 4 5 6 7 8; do
  printf '%s\n' '2026/08/16 15:35:31 HTTPRequest [I] router: completed GET /owner/repo.git/info/refs?service=git-upload-pack for 172.17.0.1:40588, 401 Unauthorized in 1.9ms @ repo/githttp.go:455(repo.GetInfoRefs)'
done > "$B/gitea"
run_tick "$B"
if [ "$(msgs_containing 'GIT-HTTP')" -eq 0 ]; then ok "info/refs 401 → alarm YOK (gunde ~480 satir susturuldu)"
else bad "info/refs haric tutulmadi" "$(cat "$OUT")"; fi

# Gerçek bir başarısız giriş ise alarm ÜRETMELİ.
B="$TMP/b5b"; mk_batch "$B"; : > "$OUT"
for i in 1 2 3 4; do
  printf '%s\n' '2026/08/16 15:40:00 HTTPRequest [I] router: completed POST /user/login for 203.0.113.44:5000, 401 Unauthorized in 3ms @ auth/login.go:1(auth.Post)'
done > "$B/gitea"
run_tick "$B"
if [ "$(msgs_containing 'GIT-HTTP')" -eq 1 ]; then ok "gercek 401 (login) → alarm VAR"
else bad "gercek basarisiz giris alarmi" "$(cat "$OUT")"; fi

# ══════════════════════════════════════════════════════════════════════════
head_ "6) KAPSAM — sampleapp yalnız /admin/* + auth, yalnız 401/403"
# ══════════════════════════════════════════════════════════════════════════
rm -rf "$STATE"; mkdir -p "$STATE"
B="$TMP/b6"; mk_batch "$B"; : > "$OUT"
# Normal mobil trafik (200) — kapsam dışı, sessiz kalmalı.
for i in 1 2 3 4 5 6; do
  printf '%s\n' '{"level":"info","service":"internal-api","req":{"method":"GET","url":"/api/v1/pets?page=1","headers":{"cf-connecting-ip":"161.9.11.95"}},"res":{"statusCode":200},"msg":"GET /api/v1/pets completed 200"}'
done > "$B/sampleapp"
run_tick "$B"
if [ "$(msgs_containing 'APP-')" -eq 0 ]; then ok "sampleapp normal 200 trafigi → sessiz (kapsam disi)"
else bad "sampleapp kapsam sinirlamasi" "$(cat "$OUT")"; fi

B="$TMP/b6b"; mk_batch "$B"; : > "$OUT"
for i in 1 2 3 4; do
  printf '%s\n' '{"level":"info","service":"internal-api","req":{"method":"GET","url":"/api/v1/admin/users","headers":{"cf-connecting-ip":"198.51.100.77"}},"res":{"statusCode":403},"msg":"GET /api/v1/admin/users completed 403"}'
done > "$B/sampleapp"
run_tick "$B"
if [ "$(msgs_containing 'APP-ADMIN')" -eq 1 ]; then ok "sampleapp /admin 403 → alarm VAR"
else bad "sampleapp /admin alarmi" "$(cat "$OUT")"; fi

# ══════════════════════════════════════════════════════════════════════════
head_ "7) DOSYA BÜTÜNLÜĞÜ — sudoers/authorized_keys/gate"
# ══════════════════════════════════════════════════════════════════════════
rm -rf "$STATE"; mkdir -p "$STATE"
WF="$TMP/watched"; mkdir -p "$WF"
printf 'ilk icerik\n' > "$WF/sudoers-ornek"
printf '%s\n' "$WF/sudoers-ornek" "$WF/sonradan-olusan" > "$RULES/watch_files.list"

B="$TMP/b7"; mk_batch "$B"; : > "$OUT"
run_tick "$B"                                  # 1. tik: temel alınır, mesaj yok
if [ "$(msgs_containing 'Izlenen dosya')" -eq 0 ]; then ok "ilk tik temel alir, alarm uretmez"
else bad "ilk tik sessiz olmaliydi" "$(cat "$OUT")"; fi

: > "$OUT"; printf 'degistirilmis\n' > "$WF/sudoers-ornek"
run_tick "$B"
if [ "$(msgs_containing 'DEGISTI')" -eq 1 ]; then ok "dosya degisikligi → aninda alarm"
else bad "dosya degisikligi alarmi" "$(cat "$OUT")"; fi
if grep -q 'degistirilmis' "$OUT"; then bad "dosya ICERIGI mesaja dustu (olmamali)"
else ok "dosya icerigi mesaja DUSMUYOR (yalniz sha)"; fi

: > "$OUT"; printf 'arka kapi\n' > "$WF/sonradan-olusan"
run_tick "$B"
if [ "$(msgs_containing 'OLUSTU')" -eq 1 ]; then ok "yeni dosya olusmasi → aninda alarm"
else bad "yeni dosya alarmi" "$(cat "$OUT")"; fi

: > "$OUT"; rm -f "$WF/sonradan-olusan"
run_tick "$B"
if [ "$(msgs_containing 'SILINDI')" -eq 1 ]; then ok "dosya silinmesi → aninda alarm"
else bad "dosya silinme alarmi" "$(cat "$OUT")"; fi

# ══════════════════════════════════════════════════════════════════════════
head_ "8) DAYANIKLILIK — yeniden başlatmada tekrar bildirim olmamalı"
# ══════════════════════════════════════════════════════════════════════════
: > "$RULES/watch_files.list"
rm -rf "$STATE"; mkdir -p "$STATE"
B="$TMP/b8"; mk_batch "$B"; : > "$OUT"
printf '%s\n' '{"ts":"2026-08-16T16:04:23.333Z","event":"auth_token_issued","ip":"203.0.113.9","client_id":"macbook_pro"}' > "$B/ccaudit"
run_tick "$B"; first="$(msgs_containing 'CCA-TOKEN')"
# Gerçek imleç davranışı: aynı satır ikinci kez OKUNMAZ. Burada sahte küme
# kullanıldığı için imleç devrede değil; imleç mantığı ayrıca sınanır.
if [ "$first" -eq 1 ]; then ok "tek olay → tek mesaj"; else bad "tek olay tek mesaj" "$first"; fi

# İMLEÇ MANTIĞI — gerçek dosya kaynağıyla, uçtan uca.
# 99-root log dizinini sahte bir dizine yönlendirip `security.log` üretiyoruz.
rm -rf "$STATE"; mkdir -p "$STATE"
FAKE99="$TMP/fake99"; mkdir -p "$FAKE99"
TOKENLINE='{"asctime": "2026-08-16 18:00:00,000", "message": "honeypot_router: tetiklendi — path=/.env ip=127.0.0.1 cf_ip(dogrulanmamis)=203.0.113.5"}'
printf '%s\n' "$TOKENLINE" "$TOKENLINE" "$TOKENLINE" "$TOKENLINE" "$TOKENLINE" > "$FAKE99/security.log"

run_real() {
  EL_DRY_RUN=1 EL_DRY_RUN_OUT="$OUT" EL_STATE_DIR="$STATE" EL_RULES_DIR="$RULES" \
  EL_NO_LOCK=1 EL_HEARTBEAT_HOUR=99 EL_99ROOT_LOGS="$FAKE99" \
  EMERGENCY_BOT_TOKEN="8123456789:AAH_test_token_value_1234567890abcdef" EMERGENCY_CHAT_ID="123456789" \
  bash "$SCRIPT" >>"$TMP/run.log" 2>&1
}

: > "$OUT"; run_real                  # 1. çalıştırma: geçmişi OKUMAMALI
if [ "$(msgs_containing 'N99-HONEY')" -eq 0 ]; then
  ok "ilk calistirma gecmisi OKUMAZ (4 aylik arsivi bildirmez)"
else bad "ilk calistirma gecmisi okudu" "$(cat "$OUT")"; fi

cur="$(cat "$STATE/cursors/sec" 2>/dev/null)"
if printf '%s' "$cur" | grep -qE '^[0-9]+\|[0-9]+$'; then
  ok "imlec bicimi inode|offset (rotasyona dayanikli): $cur"
else bad "imlec bicimi" "bulunan: $cur"; fi

: > "$OUT"; run_real                  # 2. çalıştırma: YENİ satır yok
if [ "$(msgs_containing 'N99-HONEY')" -eq 0 ]; then
  ok "yeni satir yokken tekrar bildirim YOK (yeniden baslatma guvenli)"
else bad "ayni satirlar tekrar bildirildi" "$(cat "$OUT")"; fi

: > "$OUT"                            # 4 YENİ satır eklendi → eşik aşılmalı
for i in 1 2 3 4; do printf '%s\n' "$TOKENLINE"; done >> "$FAKE99/security.log"
run_real
if [ "$(msgs_containing 'N99-HONEY')" -eq 1 ]; then
  ok "yalnizca YENI satirlar islendi → esik uyarisi"
else bad "yeni satir isleme" "$(cat "$OUT")"; fi

# Rotasyon: dosya yeniden yaratılınca imleç sıfırlanmalı, satırlar kaçmamalı.
: > "$OUT"; rm -f "$STATE"/cooldown/* 2>/dev/null
rm -f "$FAKE99/security.log"
for i in 1 2 3 4; do printf '%s\n' "$TOKENLINE"; done > "$FAKE99/security.log"
run_real
if [ "$(msgs_containing 'N99-HONEY')" -eq 1 ]; then
  ok "log rotasyonu sonrasi satirlar KACMIYOR"
else bad "rotasyon sonrasi isleme" "$(cat "$OUT")"; fi

# ══════════════════════════════════════════════════════════════════════════
head_ "9) KURAL DOSYASI SAĞLIĞI"
# ══════════════════════════════════════════════════════════════════════════
for rf in instant.rules threshold.rules; do
  badline=0
  while IFS= read -r line; do
    case "${line:-}" in ''|\#*) continue ;; esac
    n="$(printf '%s' "$line" | awk -F'|' '{print NF}')"
    [ "$n" -ne 8 ] && { bad "$rf: 8 sutun degil ($n): $line"; badline=1; }
    m="$(printf '%s' "$line" | cut -d'|' -f3)"
    printf '' | grep -E "$m" >/dev/null 2>&1
    [ $? -gt 1 ] && { bad "$rf: gecersiz ERE: $m"; badline=1; }
  done < "$RULES_SRC/$rf"
  [ "$badline" = 0 ] && ok "$rf: tum satirlar gecerli (8 sutun + derlenen ERE)"
done

# Anında kuralların hiçbiri "başarısızlık" desenine bağlanmamalı (çerçeve kontrolü).
if grep -vE '^\s*#|^\s*$' "$RULES_SRC/instant.rules" | grep -qiE 'fail|denied|invalid|rejected|locked_attempt|rate_limit'; then
  bad "CERCEVE IHLALI: instant.rules icinde basarisizlik deseni var"
else
  ok "cerceve korunuyor: instant.rules'da basarisizlik deseni YOK"
fi

# ══════════════════════════════════════════════════════════════════════════
head_ "10) ONAY İLETİMİ — cc_admin'in ikinci bildirim yolu"
# ══════════════════════════════════════════════════════════════════════════
# 2026-08-16 arızası: cc_admin'in Telegram kolu ölünce BLOCK onayı fiilen
# imkânsızlaştı. Bu bölüm, ikinci kanalın o kilidi açtığını doğrular.

drop_approval() {                  # drop_approval <ad> <telegram_sent> <expires_at_ms>
  printf '{"kind":"approval_request","fingerprint":"%s","tier":"BLOCK",' "$(printf 'a%.0s' $(seq 64))" > "$SPOOL/$1.json"
  printf '"command_preview":"systemctl stop cloudflared","url":"https://cc-admin.example.com/confirm/JETON.IMZA",' >> "$SPOOL/$1.json"
  printf '"session":"admin_macbook_c1","requester":{"client_id":"macbook","ip":"9.9.9.9","ray":"ray-42"},' >> "$SPOOL/$1.json"
  printf '"created_at":1,"expires_at":%s,"telegram_sent":%s}' "$3" "$2" >> "$SPOOL/$1.json"
}

B="$TMP/b10"; mk_batch "$B"
: > "$OUT"
drop_approval "gonderilmemis" false "$((($(date +%s) + 300) * 1000))"
run_tick "$B"

[ "$(msgs_containing 'ikincil kanal')" -ge 1 ] \
  && ok "birincil yol sessizken onay ikinci bottan iletilir" \
  || bad "birincil yol sessizken onay ikinci bottan iletilir" "mesaj yok"

[ "$(msgs_containing 'confirm/JETON.IMZA')" -ge 1 ] \
  && ok "onay bagsantisi (jeton) mesajda tam hâliyle iletilir" \
  || bad "onay baglantisi (jeton) mesajda tam hâliyle iletilir" "baglanti yok"

[ "$(msgs_containing 'macbook')" -ge 1 ] \
  && ok "isteyen bilgisi mesaja katilir" \
  || bad "isteyen bilgisi mesaja katilir" "client_id yok"

[ ! -e "$SPOOL/gonderilmemis.json" ] \
  && ok "iletilen kayit SILINIR (temizlik root'a ait)" \
  || bad "iletilen kayit SILINIR" "dosya duruyor"

# Gürültü kuralı: birincil yol çalıştıysa ikinci bot SUSAR.
: > "$OUT"
drop_approval "gonderilmis" true "$((($(date +%s) + 300) * 1000))"
run_tick "$B"

[ "$(msgs_containing 'ikincil kanal')" -eq 0 ] \
  && ok "birincil yol calistiysa ayni onay TEKRAR gonderilmez" \
  || bad "birincil yol calistiysa ayni onay TEKRAR gonderilmez" "mukerrer mesaj"

[ ! -e "$SPOOL/gonderilmis.json" ] \
  && ok "gonderilmis kayit sessizce temizlenir" \
  || bad "gonderilmis kayit sessizce temizlenir" "dosya duruyor"

# Süresi dolmuş istek: bağlantı çalışmaz, ama kaçırıldığı SÖYLENİR.
: > "$OUT"
drop_approval "suresi_dolmus" false "1000"
run_tick "$B"

[ "$(msgs_containing 'KACIRILDI')" -ge 1 ] \
  && ok "suresi dolmus istek 'kacirildi' olarak bildirilir" \
  || bad "suresi dolmus istek 'kacirildi' olarak bildirilir" "mesaj yok"

[ "$(msgs_containing 'confirm/JETON.IMZA')" -eq 0 ] \
  && ok "suresi dolmus istekte tiklanamaz baglanti GONDERILMEZ" \
  || bad "suresi dolmus istekte tiklanamaz baglanti GONDERILMEZ" "olu baglanti gonderildi"

# Bozuk/yabancı kayıt akışı durdurmamalı (fail-open değil, sadece dayanıklılık).
: > "$OUT"
printf '{"kind":"baska_bir_sey"}' > "$SPOOL/yabanci.json"
drop_approval "gecerli" false "$((($(date +%s) + 300) * 1000))"
run_tick "$B"

[ "$(msgs_containing 'ikincil kanal')" -ge 1 ] \
  && ok "bozuk kayit gecerli olani engellemez" \
  || bad "bozuk kayit gecerli olani engellemez" "gecerli kayit islenmedi"

[ ! -e "$SPOOL/yabanci.json" ] \
  && ok "taninmayan kayit temizlenir" \
  || bad "taninmayan kayit temizlenir" "dosya duruyor"

# Spool dizini yoksa hiçbir şey patlamamalı (cc_admin kurulu değilse).
: > "$OUT"
rm -rf "$SPOOL"
run_tick "$B" \
  && ok "spool dizini yoksa tik sorunsuz tamamlanir" \
  || bad "spool dizini yoksa tik sorunsuz tamamlanir" "betik hata verdi"
mkdir -p "$SPOOL"

# ══════════════════════════════════════════════════════════════════════════
head_ "11) IMLEC / KIRPMA / ROTASYON / JOURNAL SECIMI (SEC-SKILL-P16A-041)"
# ══════════════════════════════════════════════════════════════════════════
rm -rf "$STATE"; mkdir -p "$STATE"
FAKE99="$TMP/fake99b"; rm -rf "$FAKE99"; mkdir -p "$FAKE99"
EVLINE='{"asctime": "2026-08-16 18:10:00,000", "name": "backend.features.pty_sessions_audit", "levelname": "INFO", "message": "pty_open: term_id='"'"'eed434bbb5d5'"'"' rows=40 cols=120"}'
PADLINE="$(printf 'x%.0s' $(seq 1 99))"

# Izlenen olay (instant kural) + her tikte 2 MB'tan fazla dolgu.
run_cap() {   # kucuk okuma siniri: testte 2 MB yerine 100 KB
  EL_DRY_RUN=1 EL_DRY_RUN_OUT="$OUT" EL_STATE_DIR="$STATE" EL_RULES_DIR="$RULES" \
  EL_NO_LOCK=1 EL_HEARTBEAT_HOUR=99 EL_99ROOT_LOGS="$FAKE99" EL_MAX_READ_BYTES=100000 \
  EMERGENCY_BOT_TOKEN="8123456789:AAH_test_token_value_1234567890abcdef" EMERGENCY_CHAT_ID="123456789" \
  PATH="${STUBBIN:+$STUBBIN:}$PATH" bash "$SCRIPT" >>"$TMP/run.log" 2>&1
}
: > "$FAKE99/remote_audit.log"
: > "$OUT"; run_cap                                  # imleci kur
{
  printf '%s\n' "$EVLINE"                            # gercek olay EN ESKI satir
  for i in $(seq 1 3000); do printf '%s\n' "$PADLINE"; done   # ~300 KB dolgu > 100 KB sinir
} >> "$FAKE99/remote_audit.log"
: > "$OUT"; run_cap
if [ "$(msgs_containing 'N99-PTY-OPEN')" -ge 1 ]; then
  ok "dolgu + olay: sinir asilsa da ESKI olay uyarisi kaybolmuyor"
else bad "dolgu sonrasi olay kayboldu" "$(head -c 600 "$OUT")"; fi
if [ "$(msgs_containing 'KOR NOKTA')" -ge 1 ]; then
  ok "kirpma/birikme icin KOR NOKTA uyarisi gonderildi"
else bad "kirpma uyarisi yok" "$(head -c 600 "$OUT")"; fi

# Kalan sonraki tiklarda tahliye edilir; imlec dosya sonuna ulasir.
for i in 1 2 3 4; do run_cap; done
cur="$(cat "$STATE/cursors/raudit" 2>/dev/null)"
if [ "${cur#*|}" = "$(stat -c %s "$FAKE99/remote_audit.log")" ]; then
  ok "birikmis kalan tiklarda tahliye edilir (imlec dosya sonunda)"
else bad "kalan tahliye edilmedi" "imlec=$cur boyut=$(stat -c %s "$FAKE99/remote_audit.log")"; fi
[ -z "$(ls "$STATE"/cursors/*.next 2>/dev/null)" ] \
  && ok "tik sonunda hazirlik (.next) imlecleri kalmaz" \
  || bad ".next imleci kaldi" "$(ls "$STATE"/cursors)"

# Imlec degerlendirmeden ONCE ilerlemez: tik, kurallardan once olurse asil
# imlec eski degerinde kalmali ve yarim kalan .next sonraki tikta atilmali.
before="$(cat "$STATE/cursors/raudit")"
printf '%s\n' "$EVLINE" >> "$FAKE99/remote_audit.log"
rm -f "$STATE"/cooldown/i-*
echo "999|123456" > "$STATE/cursors/raudit.next"      # yarida kesilen tikin artigi
: > "$OUT"; run_cap
if [ "$(msgs_containing 'N99-PTY-OPEN')" -ge 1 ] && [ "$(cat "$STATE/cursors/raudit")" != "999|123456" ]; then
  ok "yarim kalan tikin imleci kalicilasmaz; olay yeniden okunup bildirilir"
else bad "yarim kalan imlec" "$(cat "$STATE/cursors/raudit")"; fi

# Rotasyon: eski dosyanin okunmamis kalani (rotasyon aninda yazilmis) kaybolmaz.
: > "$OUT"
printf '%s\n' "$EVLINE" >> "$FAKE99/remote_audit.log"      # okunmamis, sonra dondurulacak
mv "$FAKE99/remote_audit.log" "$FAKE99/remote_audit.log.1"
: > "$FAKE99/remote_audit.log"
rm -f "$STATE"/cooldown/*
run_cap
if [ "$(msgs_containing 'N99-PTY-OPEN')" -ge 1 ]; then
  ok "rotasyonda eski dosyanin okunmamis kalani (log.1) okunur"
else bad "rotasyon kalani kayboldu" "$(head -c 600 "$OUT")"; fi

# Eski dosya bulunamazsa sessiz kalmaz.
: > "$OUT"
rm -f "$FAKE99"/remote_audit.log.1
printf 'a\n' >> "$FAKE99/remote_audit.log"
mv "$FAKE99/remote_audit.log" "$FAKE99/gone"; : > "$FAKE99/remote_audit.log"; rm -f "$FAKE99/gone"
rm -f "$STATE"/cooldown/gap-*
run_cap
if [ "$(msgs_containing 'eski dosya bulunamadi')" -ge 1 ]; then
  ok "rotasyonda eski dosya yoksa kor nokta bildirilir"
else bad "bulunamayan eski dosya sessiz" "$(head -c 600 "$OUT")"; fi

# Journal secimi: sahtelenebilir -t etiketi degil, guvenilir alanlar.
STUBBIN="$TMP/stubbin"; mkdir -p "$STUBBIN"
cat > "$STUBBIN/journalctl" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${STUB_LOG:?}"
exit 0
STUB
chmod +x "$STUBBIN/journalctl"
export STUB_LOG="$TMP/journalctl.args"; : > "$STUB_LOG"
rm -rf "$STATE"; mkdir -p "$STATE"
EL_CCADMIN_USER=root run_cap
if grep -q 'SYSLOG_IDENTIFIER=cc-admin-audit _SYSTEMD_UNIT=cc-admin.service _UID=0' "$STUB_LOG" \
   && ! grep -qE '(^| )-t cc-admin-audit' "$STUB_LOG"; then
  ok "ccaudit journal'i _SYSTEMD_UNIT/_UID ile secilir, sahte -t etiketine dayanmaz"
else bad "journal secimi" "$(cat "$STUB_LOG")"; fi
unset STUBBIN STUB_LOG

# ══════════════════════════════════════════════════════════════════════════
head_ "12) TELEGRAM HTTP HATASI TESLIM SAYILMAZ (SEC-SKILL-P16A-042)"
# ══════════════════════════════════════════════════════════════════════════
# curl HTTP 429/400/5xx'te de 0 doner; eskiden spool/onay kaydi yanlis
# basaride siliniyordu. Stub curl govde + durum kodu yazar.
STUBBIN="$TMP/stubbin"; mkdir -p "$STUBBIN"
cat > "$STUBBIN/curl" <<'STUB'
#!/usr/bin/env bash
printf '%s\n%s' "${STUB_BODY:-}" "${STUB_CODE:-200}"
STUB
chmod +x "$STUBBIN/curl"

run_live() {   # run_live <batch> : DRY_RUN KAPALI, curl stub'li gercek gonderim yolu
  EL_FAKE_BATCH="$1" EL_STATE_DIR="$STATE" EL_RULES_DIR="$RULES" EL_APPROVAL_SPOOL="$SPOOL" \
  EL_NO_LOCK=1 EL_HEARTBEAT_HOUR=99 \
  EMERGENCY_BOT_TOKEN="8123456789:AAH_test_token_value_1234567890abcdef" EMERGENCY_CHAT_ID="123456789" \
  PATH="$STUBBIN:$PATH" bash "$SCRIPT" >>"$TMP/run.log" 2>&1
}
live_spool_count() { find "$STATE/spool" -name '*.txt' 2>/dev/null | wc -l | tr -d ' '; }

# EL_FAKE_BATCH tik basinda flush_spool'u atlar; onay yolu send_raw'i dogrudan
# kullanir, bu yuzden onay kaydiyla sinanir.
B="$TMP/b12"; mk_batch "$B"
rm -rf "$STATE"; mkdir -p "$STATE"
rm -f "$SPOOL"/*.json
drop_approval "http429" false "$((($(date +%s) + 300) * 1000))"
STUB_CODE=429 STUB_BODY='{"ok":false,"error_code":429,"description":"Too Many Requests"}' run_live "$B"
[ -e "$SPOOL/http429.json" ] \
  && ok "429 donen Telegram'da onay kaydi silinmez" \
  || bad "429'da onay kaydi silindi" "kayit yok"
[ "$(live_spool_count)" = "0" ] \
  && ok "onay yolunda basarisiz gonderim tik spool'unda kopya birakmaz" \
  || bad "onay yolunda spool kopyasi" "$(live_spool_count) dosya"

STUB_CODE=200 STUB_BODY='{"ok":false}' run_live "$B"
[ -e "$SPOOL/http429.json" ] \
  && ok "HTTP 200 ama ok:true olmayan yanit teslim sayilmaz" \
  || bad "ok:false yaniti teslim sayildi" "kayit silindi"

STUB_CODE=200 STUB_BODY='{"ok":true,"result":{}}' run_live "$B"
[ ! -e "$SPOOL/http429.json" ] \
  && ok "HTTP 200 + ok:true teslimde onay kaydi silinir" \
  || bad "basarili gonderimde kayit duruyor" "dosya var"

# send() yolu: basarisiz gonderim tik spool'una yazilir (429 -> dosya kalir).
rm -rf "$STATE"; mkdir -p "$STATE/spool"
EL_STUB_SRC="$TMP/send_probe.sh"
sed -n '/^send_raw() {/,/^flush_spool() {/p' "$SCRIPT" | sed '$d' > "$EL_STUB_SRC"
probe() {
  ( DRY_RUN=0 BOT_TOKEN=tok CHAT_ID=1 STATE="$STATE" SPOOL_MAX=50 PATH="$STUBBIN:$PATH"
    warn() { :; }
    . "$EL_STUB_SRC"
    send "probe-mesaji" ) >/dev/null 2>&1
}
STUB_CODE=429 STUB_BODY='{"ok":false}' probe
[ "$(live_spool_count)" = "1" ] \
  && ok "429 donen Telegram'da mesaj spool'a yazilir (kaybolmaz)" \
  || bad "429'da mesaj spool'a yazilmadi" "$(live_spool_count) dosya"
unset STUBBIN EL_STUB_SRC

# ══════════════════════════════════════════════════════════════════════════
printf '\n══════════════════════════════════════════\n'
printf '  GECTI: %s    KALDI: %s\n' "$PASS" "$FAIL"
printf '══════════════════════════════════════════\n'
[ "$FAIL" -eq 0 ] || exit 1
