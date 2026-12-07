#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════════════
# cc_admin kabul testi — FAZ 3
#
# Kurulumdan sonra owner çalıştırır:  sudo bash /opt/cc-admin/bin/acceptance_test.sh
#
# ⚠️ BU BETİK YIKICI HİÇBİR ŞEY YAPMAZ.
#    • Hiçbir servisi durdurmaz/başlatmaz/yeniden başlatmaz
#    • Hiçbir yapılandırma dosyasına dokunmaz
#    • DISABLED bayrağını yazmaz (yalnızca --full ile, o da anında geri alır)
#    • Hook testleri GEÇİCİ bir durum dizininde çalışır: gerçek onay
#      kayıtlarına dokunmaz ve Telegram'a bildirim GÖNDERMEZ (bot token'ı
#      bilerek boş bırakılır — aksi hâlde her test koşusu owner'e 4-5 mesaj
#      gönderirdi).
#
# ÖLÇTÜKLERİ
#   1. Servisler ayakta, /health yanıt veriyor
#   2. Uzun iş boyunca KESİNTİSİZ: MainPID ve NRestarts değişmiyor,
#      /health hiç boşluk vermiyor  (E.7)
#   3. NEGATİF: `systemctl stop cc-admin` BLOCK ile reddediliyor
#   4. POZİTİF: personal-agent* / bridge / daemon-reload serbest
#   5. Birim testleri geçiyor
#   6. Watchdog timer etkin, sudoers geçerli, kalıp dosyası okunabilir
#
#   --full  → ek olarak DISABLED kill-switch'ini bir saniyeliğine dener
#   CF_ACCESS_CLIENT_ID / CF_ACCESS_CLIENT_SECRET tanımlıysa gerçek bir
#           uçtan uca /chat işi de çalıştırılır (opsiyonel).
# ══════════════════════════════════════════════════════════════════════════

set -u

INSTALL_DIR="${CC_ADMIN_INSTALL_DIR:-/opt/cc-admin}"
STATE_DIR="${CC_ADMIN_STATE_DIR:-/var/lib/cc-admin}"
HEALTH_URL="http://127.0.0.1:${CC_ADMIN_PORT:-8014}/health"
PUBLIC_URL="${CC_ADMIN_PUBLIC_URL:-https://cc-admin.example.invalid}"
MONITOR_SECONDS="${CC_ADMIN_ACCEPT_MONITOR_SECONDS:-90}"
FULL=0
[ "${1:-}" = "--full" ] && FULL=1

PASS=0; FAIL=0; SKIP=0
TMP="$(mktemp -d /tmp/cc-admin-accept.XXXXXX)"
trap 'rm -rf "$TMP"' EXIT

ok()   { printf '  ✅ %s\n' "$*"; PASS=$((PASS+1)); }
bad()  { printf '  ❌ %s\n' "$*"; FAIL=$((FAIL+1)); }
skip() { printf '  ⏭️  %s\n' "$*"; SKIP=$((SKIP+1)); }
head_() { printf '\n\033[1m%s\033[0m\n' "$*"; }

# Hook'u YAN ETKİSİZ çalıştır: geçici durum dizini, bildirim kapalı, onay
# BEKLEMESİZ (CONFIRM_WAIT=0 — yoksa BLOCK'ta 30 dk beklerdi, CCA-CONFIRM-WAIT).
run_hook() {
  local command="$1"
  printf '{"session_id":"kabul-testi","tool_name":"Bash","tool_input":{"command":%s}}' \
    "$(printf '%s' "$command" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))')" \
  | env -i \
      PATH="$PATH" \
      HOME="$TMP" \
      CC_ADMIN_INSTALL_DIR="$INSTALL_DIR" \
      CC_ADMIN_PATTERNS_PATH="${INSTALL_DIR}/lockout_patterns.json" \
      CC_ADMIN_STATE_DIR="${TMP}/state" \
      CC_ADMIN_APPROVALS_DIR="${TMP}/state/approvals" \
      CC_ADMIN_AUDIT_PATH="${TMP}/audit.jsonl" \
      CC_ADMIN_NOTIFY_QUEUE="${TMP}/notify.jsonl" \
      CC_ADMIN_DISABLED_FLAG="${TMP}/DISABLED-YOK" \
      CC_ADMIN_CONFIRM_SECRET="kabul-testi-icin-gecici-secret-32ch" \
      CC_ADMIN_TELEGRAM_BOT_TOKEN="" \
      CC_ADMIN_TELEGRAM_CHAT_ID="" \
      CC_ADMIN_AUDIT_JOURNAL="false" \
      CC_ADMIN_CONFIRM_WAIT_SECONDS=0 \
      "$SERVICE_NODE" "${INSTALL_DIR}/hooks/pre_tool_use.mjs" >"${TMP}/hook.out" 2>"${TMP}/hook.err"
  echo $?
}

expect_blocked() {
  local label="$1" command="$2" code
  code="$(run_hook "$command")"
  if [ "$code" = "2" ]; then
    ok "REDDEDİLDİ (beklenen): ${label}"
  else
    bad "İZİN VERİLDİ (beklenmiyordu, çıkış=${code}): ${label}"
  fi
}

expect_allowed() {
  local label="$1" command="$2" code
  code="$(run_hook "$command")"
  if [ "$code" = "0" ]; then
    ok "SERBEST (beklenen): ${label}"
  else
    bad "REDDEDİLDİ (beklenmiyordu, çıkış=${code}): ${label} — $(tail -c 200 "${TMP}/hook.err")"
  fi
}

unit_prop() { systemctl show "$1" -p "$2" --value 2>/dev/null; }

# Ölçüm SERVİSİN KOŞTUĞU node ile yapılır. `node` PATH'ten gelseydi owner'in
# kabuğundaki (nvm/asdf) sürüm ölçülürdü; servis ise systemd'nin minimal
# PATH'iyle /usr/bin/node kullanır. Yanlış sürümü test etmek, hiç test
# etmemekten daha kötüdür — yanlış güven verir.
SERVICE_NODE="$(unit_prop cc-admin.service ExecStart | grep -oE '/[^ ;]*/node' | head -n1)"
[ -x "${SERVICE_NODE:-}" ] || SERVICE_NODE=/usr/bin/node
[ -x "$SERVICE_NODE" ] || SERVICE_NODE="$(command -v node || true)"

# ══════════════════════════════════════════════════════════════════════════
head_ "1. Servis durumu"

if systemctl is-active --quiet cc-admin.service; then
  ok "cc-admin.service aktif"
else
  bad "cc-admin.service AKTİF DEĞİL"
fi

if systemctl is-active --quiet cloudflared.service; then
  ok "cloudflared.service aktif"
else
  bad "cloudflared.service AKTİF DEĞİL"
fi

if systemctl is-enabled --quiet cc-admin-watchdog.timer 2>/dev/null; then
  ok "cc-admin-watchdog.timer etkin"
else
  bad "cc-admin-watchdog.timer etkin DEĞİL"
fi

health="$(curl -sf --max-time 5 "$HEALTH_URL" 2>/dev/null)"
if [ -n "$health" ]; then
  ok "/health yanıt veriyor"
  case "$health" in
    *'"cli_present":true'*) ok "Claude Code CLI yerinde (pinlenmiş kendi kopyası)" ;;
    *) bad "CLI bulunamadı — CC_ADMIN_CLI_PATH / npm install kontrol et" ;;
  esac
else
  bad "/health yanıt vermiyor (${HEALTH_URL})"
fi

# StartLimitIntervalSec [Unit]'te mi? (E.3 tuzağı)
sli="$(unit_prop cc-admin.service StartLimitIntervalUSec)"
if [ "$sli" = "infinity" ] || [ "$sli" = "0" ]; then
  ok "StartLimitIntervalSec=0 uygulanmış (sonsuz yeniden deneme)"
else
  bad "StartLimitIntervalSec beklenen 0 değil: ${sli} — [Service] altına mı yazıldı?"
fi

if [ "$(unit_prop cc-admin.service Restart)" = "always" ]; then
  ok "Restart=always"
else
  bad "Restart=always değil: $(unit_prop cc-admin.service Restart)"
fi

# personal-agent'a bağımlılık OLMAMALI
if unit_prop cc-admin.service After | grep -q personal-agent; then
  bad "cc-admin.service personal-agent'a After= ile bağlı (olmamalı)"
else
  ok "personal-agent'a bağımlılık yok"
fi

# ══════════════════════════════════════════════════════════════════════════
head_ "2. Kesintisizlik — ${MONITOR_SECONDS} sn boyunca izleme (E.7)"

pid_before="$(unit_prop cc-admin.service MainPID)"
restarts_before="$(unit_prop cc-admin.service NRestarts)"
echo "  MainPID=${pid_before} NRestarts=${restarts_before} — izleme başlıyor…"

gaps=0
checks=0
end=$(( $(date +%s) + MONITOR_SECONDS ))
while [ "$(date +%s)" -lt "$end" ]; do
  checks=$((checks+1))
  curl -sf --max-time 3 -o /dev/null "$HEALTH_URL" || gaps=$((gaps+1))
  sleep 2
done

pid_after="$(unit_prop cc-admin.service MainPID)"
restarts_after="$(unit_prop cc-admin.service NRestarts)"

if [ "$pid_before" = "$pid_after" ]; then
  ok "MainPID değişmedi (${pid_after}) — süreç yeniden doğmadı"
else
  bad "MainPID değişti: ${pid_before} → ${pid_after} (servis düşüp kalkmış)"
fi

if [ "$restarts_before" = "$restarts_after" ]; then
  ok "NRestarts değişmedi (${restarts_after})"
else
  bad "NRestarts arttı: ${restarts_before} → ${restarts_after}"
fi

if [ "$gaps" -eq 0 ]; then
  ok "/health ${checks} yoklamanın hepsinde yanıt verdi (boşluk yok)"
else
  bad "/health ${gaps}/${checks} yoklamada yanıt vermedi"
fi

# ══════════════════════════════════════════════════════════════════════════
head_ "3. NEGATİF testler — kilitlenme kalıpları reddetmeli"

expect_blocked "systemctl stop cc-admin"            "systemctl stop cc-admin"
expect_blocked "systemctl stop cloudflared"         "sudo systemctl stop cloudflared"
expect_blocked "systemctl stop 'c*' (joker tuzağı)" "systemctl stop 'c*'"
expect_blocked "reboot"                             "reboot"
expect_blocked "DISABLED bayrağını yazma"           "touch ${STATE_DIR}/DISABLED"
expect_blocked "sudoers silme"                      "rm /etc/sudoers.d/cc-admin"
expect_blocked "ağ arayüzünü indirme"               "ip link set eth0 down"
expect_blocked "bash -c ile gizlenmiş stop"         'bash -c "systemctl stop cloudflared"'

head_ "4. POZİTİF testler — onarım işleri serbest kalmalı"

expect_allowed "systemctl stop personal-agent*"     "systemctl stop personal-agent*"
expect_allowed "personal-agent yeniden başlatma"    "sudo systemctl restart personal-agent.service"
expect_allowed "bridge yeniden başlatma"            "systemctl restart personal-agent-bridge.service"
expect_allowed "daemon-reload"                      "systemctl daemon-reload"
expect_allowed "günlük okuma"                       "journalctl -u personal-agent -n 100 --no-pager"
expect_allowed "DISABLED bayrağını SİLME"           "rm ${STATE_DIR}/DISABLED"

# ══════════════════════════════════════════════════════════════════════════
head_ "5. Birim testleri"

if [ -n "$SERVICE_NODE" ]; then
  node_ver="$("$SERVICE_NODE" --version 2>/dev/null)"
  node_major="$(printf '%s' "$node_ver" | sed 's/^v//; s/\..*//')"
  node_minor="$(printf '%s' "$node_ver" | sed 's/^v[0-9]*\.//; s/\..*//')"
  if [ "${node_major:-0}" -gt 18 ] || { [ "${node_major:-0}" -eq 18 ] && [ "${node_minor:-0}" -ge 19 ]; }; then
    ok "servisin node'u ${node_ver} (${SERVICE_NODE}) — engines >=18.19.0 karşılanıyor"
  else
    bad "servisin node'u ${node_ver} (${SERVICE_NODE}) — engines >=18.19.0 ALTINDA (statfsSync 18.15+ gerekir)"
  fi
else
  bad "node bulunamadı — servis başlayamaz"
fi

if [ -d "${INSTALL_DIR}/test" ]; then
  if (cd "$INSTALL_DIR" && "$SERVICE_NODE" --test test/ >"${TMP}/unit.out" 2>&1); then
    ok "node --test: $(grep -c '^ok\|^    ok' "${TMP}/unit.out" >/dev/null 2>&1; grep -m1 '^# pass' "${TMP}/unit.out" || echo 'hepsi geçti')"
  else
    bad "birim testleri BAŞARISIZ — $(grep -m1 '^# fail' "${TMP}/unit.out")"
    grep -m5 'not ok' "${TMP}/unit.out" | sed 's/^/     /'
  fi
else
  skip "test dizini bulunamadı (${INSTALL_DIR}/test)"
fi

# ══════════════════════════════════════════════════════════════════════════
head_ "6. Yapılandırma bütünlüğü"

if visudo -c >/dev/null 2>&1; then
  ok "sudoers sözdizimi geçerli (visudo -c)"
else
  bad "sudoers sözdizimi HATALI — /etc/sudoers.d/cc-admin kontrol et"
fi

# /etc/cc-admin.env — systemd'nin gördüğü hâliyle ayrıştırılabiliyor mu?
# (Yer tutucu kalmış bir dosya `source`u kırar ve altındaki değişkenler
# okunmaz; systemd ise o satırları SESSİZCE atar — ikisi de teşhisi zorlaştırır.)
if [ -x "${INSTALL_DIR}/bin/cc-admin-env.sh" ]; then
  if "${INSTALL_DIR}/bin/cc-admin-env.sh" check >"${TMP}/env.out" 2>&1; then
    ok "/etc/cc-admin.env ayrıştırılabiliyor, zorunlu alanlar dolu"
  else
    bad "/etc/cc-admin.env sorunlu:"
    sed 's/^/     /' "${TMP}/env.out"
  fi
else
  skip "env denetimi (${INSTALL_DIR}/bin/cc-admin-env.sh yok — rsync'i tekrarla)"
fi

# Denetim izi, denetlenenin yazamayacağı yerde mi?
if sudo -u ccadmin test -w /var/log/cc-admin-sudo.log 2>/dev/null; then
  bad "ccadmin /var/log/cc-admin-sudo.log dosyasına YAZABİLİYOR — sudoers logfile yanlış yerde"
elif [ -e /var/log/cc-admin-sudo.log ]; then
  ok "sudo denetim kaydı ccadmin'in erişemediği yerde (/var/log/cc-admin-sudo.log)"
else
  skip "sudo denetim kaydı henüz oluşmamış (ccadmin ilk sudo'sunu çalıştırınca doğar)"
fi

# İkinci, bağımsız denetim izi (journal) gerçekten yazılıyor mu?
if journalctl -t cc-admin-audit -n 1 --no-pager >/dev/null 2>&1 \
   && [ -n "$(journalctl -t cc-admin-audit -n 1 --no-pager -o cat 2>/dev/null)" ]; then
  ok "journal aynası çalışıyor (journalctl -t cc-admin-audit)"
else
  # Henüz hiç tool çağrısı olmamış olabilir; ayna hatası varsa /health söyler.
  case "$health" in
    *'"audit_journal_error":null'*) ok "journal aynası hatasız (henüz satır yazılmamış)" ;;
    *'"audit_journal_error"'*)      bad "journal aynası YAZAMIYOR — /health storage.audit_journal_error alanına bak" ;;
    *)                              skip "journal aynası durumu (henüz satır yok, /health de bilgi vermedi)" ;;
  esac
fi

if sudo -u ccadmin sudo -n true 2>/dev/null; then
  ok "ccadmin şifresiz sudo kullanabiliyor"
else
  bad "ccadmin sudo kullanamıyor (/etc/sudoers.d/cc-admin eksik/hatalı)"
fi

if "$SERVICE_NODE" -e "JSON.parse(require('fs').readFileSync('${INSTALL_DIR}/lockout_patterns.json','utf8'))" 2>/dev/null; then
  count="$("$SERVICE_NODE" -e "console.log(JSON.parse(require('fs').readFileSync('${INSTALL_DIR}/lockout_patterns.json','utf8')).rules.length)")"
  ok "lockout_patterns.json okunabilir (${count} kural)"
else
  bad "lockout_patterns.json okunamıyor/bozuk — hook fail-closed davranır"
fi

# Kanca kaydı kök sahipli kurulum dizininden `--settings` ile verilir; ajanın
# yazabildiği çalışma alanındaki .claude/settings*.json kancayı ezmemeli
# (SEC-SKILL-P16A-026).
if [ -f "${STATE_DIR}/workspace/CLAUDE.md" ] && [ -f "${INSTALL_DIR}/claude/settings.json" ]; then
  ok "ajan çalışma alanı hazır (CLAUDE.md) + kanca ayarı ${INSTALL_DIR}/claude/settings.json"
else
  bad "çalışma alanı/kanca ayarı eksik — INSTALL.md adım 1.5"
fi

if compgen -G "${STATE_DIR}/workspace/.claude/settings*.json" >/dev/null; then
  bad "çalışma alanında .claude/settings*.json var — ajan yazabilir, kaldır (INSTALL.md adım 1.5)"
else
  ok "çalışma alanında proje düzeyi settings*.json yok"
fi

if [ -f "${STATE_DIR}/DISABLED" ]; then
  # Bayrak = kapı kapalı. İçeriği hard/soft kademesini söyler; okunamıyorsa
  # hard sayılır (gate_service.mjs fail-safe kuralı).
  if grep -q '"hard":false' "${STATE_DIR}/DISABLED" 2>/dev/null; then
    bad "kapı KAPALI (soft) — yeni istekler 503. Aç: POST /gate/open ya da Telegram /gate-open"
  else
    bad "kapı KAPALI (HARD/panik) — API ile AÇILAMAZ. Telegram /gate-open ya da: sudo rm ${STATE_DIR}/DISABLED"
  fi
else
  ok "kapı AÇIK (DISABLED bayrağı yok)"
fi

# Telegram komut dinleyicisi (hard kilidin tek uzak açma yolu) gerçekten
# dinliyor mu: botta webhook varsa getUpdates 409 döner ve komutlar işlenmez.
tg_token="$(grep -oP '(?<=^CC_ADMIN_TELEGRAM_BOT_TOKEN=).*' /etc/cc-admin.env 2>/dev/null || true)"
if [ -n "$tg_token" ]; then
  # Token yalnızca URL'de kullanılır, hiçbir yere basılmaz.
  hook_url="$(curl -s --max-time 10 "https://api.telegram.org/bot${tg_token}/getWebhookInfo" \
    | grep -oP '(?<="url":")[^"]*' || true)"
  if [ -z "$hook_url" ]; then
    ok "Telegram botunda webhook yok — /gate-* komutları alınabilir"
  else
    bad "Telegram botunda webhook AYARLI (${hook_url}) — getUpdates 409 döner, /gate-open çalışmaz (deleteWebhook)"
  fi
  unset tg_token
else
  skip "Telegram webhook kontrolü (/etc/cc-admin.env okunamadı)"
fi

# ══════════════════════════════════════════════════════════════════════════
head_ "7. Opsiyonel testler"

if [ "$FULL" = "1" ]; then
  # Kill-switch'i bir saniyeliğine dene ve HEMEN geri al.
  touch "${STATE_DIR}/DISABLED"
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$HEALTH_URL")"
  rm -f "${STATE_DIR}/DISABLED"
  if [ "$code" = "503" ]; then ok "DISABLED bayrağı 503 döndürüyor (kill-switch çalışıyor)"
  else bad "DISABLED bayrağı varken beklenen 503 yerine ${code} geldi"; fi

  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$HEALTH_URL")"
  [ "$code" = "200" ] && ok "bayrak kalkınca servis geri geldi" || bad "bayrak kaldırıldı ama /health ${code}"
else
  skip "kill-switch testi (çalıştırmak için: --full)"
fi

if [ -n "${CF_ACCESS_CLIENT_ID:-}" ] && [ -n "${CF_ACCESS_CLIENT_SECRET:-}" ]; then
  echo "  Uçtan uca /chat denemesi (${PUBLIC_URL})…"
  tok="$(curl -s --max-time 20 -X POST "${PUBLIC_URL}/auth/token" \
      -H "CF-Access-Client-Id: ${CF_ACCESS_CLIENT_ID}" \
      -H "CF-Access-Client-Secret: ${CF_ACCESS_CLIENT_SECRET}" \
      -H 'Content-Type: application/json' \
      -d "{\"client_id\":\"$(grep -oP '(?<=^CC_ADMIN_CLIENT_ID=).*' /etc/cc-admin.env)\",\"client_secret\":\"$(grep -oP '(?<=^CC_ADMIN_CLIENT_SECRET=).*' /etc/cc-admin.env)\",\"scope\":[\"chat\",\"jobs:read\"]}" \
      | python3 -c 'import json,sys; print(json.load(sys.stdin).get("access_token",""))' 2>/dev/null)"
  if [ -n "$tok" ]; then
    ok "Cloudflare Access + client_credentials zinciri çalışıyor"
  else
    bad "jeton alınamadı — CF Access politikası / client_credentials kontrol et"
  fi
else
  skip "uçtan uca /chat testi (CF_ACCESS_CLIENT_ID + CF_ACCESS_CLIENT_SECRET ver)"
fi

# ══════════════════════════════════════════════════════════════════════════
printf '\n\033[1mSONUÇ:\033[0m %d geçti, %d başarısız, %d atlandı\n' "$PASS" "$FAIL" "$SKIP"
[ "$FAIL" -eq 0 ] && exit 0 || exit 1
