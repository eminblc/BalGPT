#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════════════
# cc-admin watchdog — FAZ 0
#
# LLM YOK. cc_admin servisine BAĞIMLI DEĞİL. Tek başına değerlidir: cc_admin
# hiç kurulmasa bile cloudflared'i ayakta tutar ve disk dolmasını haber verir.
#
# root olarak, systemd timer ile dakikada bir çalışır. Yaptığı her şey
# /var/log/cc-admin/watchdog.log dosyasına yazılır ve doğrudan
# api.telegram.org'a bildirilir (99-root'un :8010'u ASLA kullanılmaz — bu
# betiğin çalıştığı senaryoda 99-root çökmüş olabilir).
#
# KONTROLLER
#   1. cloudflared active değil            → başlat
#   2. cc-admin  active değil              → başlat
#   3. cloudflared çalışıyor ama config
#      doğrulaması başarısız               → en son .bak'ı geri koy + restart
#   4. / üzerindeki boş alan < 2 GB        → Telegram uyarısı
#
# TASARIM NOTLARI
#   • `set -e` KULLANILMAZ: bir kontrolün başarısızlığı diğerlerini
#     atlatmamalı. Watchdog'un yarısı çalışmaktansa tamamı çalışsın.
#   • Bildirim yinelemesi: timer dakikada bir çalışır; aynı uyarıyı her
#     dakika göndermek Telegram'ı boğar ve gerçek sinyali gizler. Her uyarı
#     anahtarı için NOTIFY_COOLDOWN saniyelik sessizlik penceresi var.
#   • Elle devre dışı bırakma: /var/lib/cc-admin/WATCHDOG_OFF dosyası varsa
#     betik hiçbir şey yapmadan çıkar (owner bilerek servis durdurduğunda
#     watchdog'un onunla güreşmemesi için).
# ══════════════════════════════════════════════════════════════════════════

set -u
set -o pipefail

STATE_DIR="${CC_ADMIN_STATE_DIR:-/var/lib/cc-admin}"
LOG_DIR="${CC_ADMIN_LOG_DIR:-/var/log/cc-admin}"
LOG_FILE="${LOG_DIR}/watchdog.log"
NOTIFY_STATE_DIR="${STATE_DIR}/watchdog-notify"
OFF_FLAG="${STATE_DIR}/WATCHDOG_OFF"

CLOUDFLARED_UNIT="${CC_ADMIN_WATCHDOG_CF_UNIT:-cloudflared.service}"
CCADMIN_UNIT="${CC_ADMIN_WATCHDOG_UNIT:-cc-admin.service}"
CF_CONFIG="${CC_ADMIN_WATCHDOG_CF_CONFIG:-/etc/cloudflared/config.yml}"

DISK_MIN_GB="${CC_ADMIN_WATCHDOG_DISK_MIN_GB:-2}"
NOTIFY_COOLDOWN="${CC_ADMIN_WATCHDOG_NOTIFY_COOLDOWN:-1800}"   # 30 dk

BOT_TOKEN="${CC_ADMIN_TELEGRAM_BOT_TOKEN:-}"
CHAT_ID="${CC_ADMIN_TELEGRAM_CHAT_ID:-}"

mkdir -p "$LOG_DIR" "$NOTIFY_STATE_DIR" 2>/dev/null

log() {
  printf '%s %s\n' "$(date -Is)" "$*" >> "$LOG_FILE" 2>/dev/null
}

# notify <anahtar> <mesaj> — aynı anahtar için cooldown süresince tekrar göndermez.
notify() {
  local key="$1" message="$2"
  local marker="${NOTIFY_STATE_DIR}/${key}"
  local now last

  now="$(date +%s)"
  if [ -f "$marker" ]; then
    last="$(cat "$marker" 2>/dev/null || echo 0)"
    if [ $((now - last)) -lt "$NOTIFY_COOLDOWN" ]; then
      log "BILDIRIM ATLANDI (cooldown) key=${key}"
      return 0
    fi
  fi
  printf '%s' "$now" > "$marker" 2>/dev/null

  if [ -z "$BOT_TOKEN" ] || [ -z "$CHAT_ID" ]; then
    log "BILDIRIM GONDERILEMEDI (token/chat_id yok): ${message}"
    return 1
  fi

  if curl -sS --max-time 15 -o /dev/null \
      -X POST "https://api.telegram.org/bot${BOT_TOKEN}/sendMessage" \
      --data-urlencode "chat_id=${CHAT_ID}" \
      --data-urlencode "text=${message}" \
      --data-urlencode "disable_web_page_preview=true"; then
    log "BILDIRIM GONDERILDI key=${key}"
  else
    log "BILDIRIM BASARISIZ key=${key} (ağ?)"
  fi
}

# notify_clear <anahtar> — sorun düzeldiğinde cooldown'ı sıfırla ki bir
# sonraki gerçek olay anında bildirilsin.
notify_clear() {
  rm -f "${NOTIFY_STATE_DIR}/$1" 2>/dev/null
}

unit_exists() {
  systemctl list-unit-files "$1" --no-legend --no-pager 2>/dev/null | grep -q .
}

ensure_running() {
  local unit="$1" label="$2"

  if ! unit_exists "$unit"; then
    log "UYARI: ${unit} sistemde tanımlı değil — atlanıyor"
    return 0
  fi

  if systemctl is-active --quiet "$unit"; then
    notify_clear "down_${label}"
    return 0
  fi

  log "TESPIT: ${unit} çalışmıyor — başlatılıyor"
  if systemctl start "$unit" 2>>"$LOG_FILE"; then
    sleep 3
    if systemctl is-active --quiet "$unit"; then
      log "SONUC: ${unit} başlatıldı"
      notify "down_${label}" "🔁 cc_admin watchdog: ${unit} çalışmıyordu, yeniden başlatıldı ve şu an ayakta."
    else
      log "SONUC: ${unit} başlatıldı ama ayakta değil"
      notify "down_${label}" "🚨 cc_admin watchdog: ${unit} başlatılamadı (start döndü ama servis ayakta değil).
Son günlük:
$(journalctl -u "$unit" -n 15 --no-pager 2>/dev/null | tail -c 1200)"
    fi
  else
    log "HATA: ${unit} start başarısız"
    notify "down_${label}" "🚨 cc_admin watchdog: ${unit} başlatılamadı.
Son günlük:
$(journalctl -u "$unit" -n 15 --no-pager 2>/dev/null | tail -c 1200)"
  fi
}

# ── 3 — cloudflared config doğrulaması + .bak geri yükleme ────────────────
check_cloudflared_config() {
  if ! systemctl is-active --quiet "$CLOUDFLARED_UNIT"; then
    return 0                                   # zaten çalışmıyorsa 1. kontrolün işi
  fi
  if ! command -v cloudflared >/dev/null 2>&1; then
    log "cloudflared komutu yok — config doğrulaması atlandı"
    return 0
  fi
  if [ ! -f "$CF_CONFIG" ]; then
    log "UYARI: ${CF_CONFIG} yok — config doğrulaması atlandı"
    return 0
  fi

  if cloudflared --config "$CF_CONFIG" tunnel ingress validate >/dev/null 2>&1; then
    notify_clear "cf_config"
    return 0
  fi

  log "TESPIT: cloudflared config doğrulaması BAŞARISIZ (${CF_CONFIG})"

  local backup
  backup="$(ls -1t "${CF_CONFIG}".bak-* 2>/dev/null | head -n1)"
  if [ -z "$backup" ]; then
    notify "cf_config" "🚨 cc_admin watchdog: ${CF_CONFIG} doğrulaması başarısız ve geri yüklenecek .bak dosyası YOK. Elle müdahale gerekiyor.
$(cloudflared --config "$CF_CONFIG" tunnel ingress validate 2>&1 | tail -c 800)"
    return 1
  fi

  cp -a "$CF_CONFIG" "${CF_CONFIG}.bozuk-$(date +%Y%m%d-%H%M%S)" 2>>"$LOG_FILE"
  if cp -a "$backup" "$CF_CONFIG" 2>>"$LOG_FILE"; then
    log "AKSIYON: ${backup} → ${CF_CONFIG} geri yüklendi"
    systemctl restart "$CLOUDFLARED_UNIT" 2>>"$LOG_FILE"
    sleep 3
    if systemctl is-active --quiet "$CLOUDFLARED_UNIT"; then
      notify "cf_config" "🔁 cc_admin watchdog: ${CF_CONFIG} doğrulaması başarısızdı.
Bozuk dosya .bozuk-* olarak saklandı, en son yedek ($(basename "$backup")) geri yüklendi ve cloudflared yeniden başlatıldı. Şu an ayakta."
    else
      notify "cf_config" "🚨 cc_admin watchdog: yedek geri yüklendi ama cloudflared ayağa kalkmadı. Elle müdahale gerekiyor.
$(journalctl -u "$CLOUDFLARED_UNIT" -n 15 --no-pager 2>/dev/null | tail -c 1000)"
    fi
  else
    notify "cf_config" "🚨 cc_admin watchdog: ${CF_CONFIG} bozuk ve yedek geri yüklenemedi. Elle müdahale gerekiyor."
  fi
}

# ── 4 — disk ──────────────────────────────────────────────────────────────
check_disk() {
  local free_kb free_gb
  free_kb="$(df -Pk / | awk 'NR==2 {print $4}')"
  [ -z "${free_kb:-}" ] && return 0
  free_gb=$((free_kb / 1024 / 1024))

  if [ "$free_gb" -lt "$DISK_MIN_GB" ]; then
    log "TESPIT: / üzerinde boş alan ${free_gb} GB (< ${DISK_MIN_GB} GB)"
    notify "disk_low" "⚠️ cc_admin watchdog: / üzerinde yalnızca ${free_gb} GB boş alan kaldı (eşik ${DISK_MIN_GB} GB).
En büyük dizinler:
$(du -xh --max-depth=2 / 2>/dev/null | sort -rh | head -n 8)"
  else
    notify_clear "disk_low"
  fi
}

# ══════════════════════════════════════════════════════════════════════════
main() {
  if [ -f "$OFF_FLAG" ]; then
    log "WATCHDOG_OFF bayrağı var — hiçbir kontrol çalıştırılmadı"
    exit 0
  fi

  ensure_running "$CLOUDFLARED_UNIT" "cloudflared"
  ensure_running "$CCADMIN_UNIT" "ccadmin"
  check_cloudflared_config
  check_disk
  exit 0
}

main "$@"
