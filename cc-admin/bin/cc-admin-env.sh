#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════════════
# cc-admin-env.sh — /etc/cc-admin.env'i KABUĞA SOKMADAN okur ve doğrular.
#
# NEDEN VAR
#   Kurulumda `set -a; . /etc/cc-admin.env` yöntemi kullanılıyordu. Bu yöntem
#   dosyayı KABUK KODU olarak çalıştırır: tırnaksız bir `<` karakteri girdi
#   yönlendirmesi, `$(...)` komut çalıştırma, `;` komut ayracı olur. Yer
#   tutucu içeren yarım dolu bir dosya source'u ortada patlatır ve ALTINDAKİ
#   satırlar hiç okunmaz — belirti (Telegram 404) sebebi (satır 32'de sözdizim
#   hatası) gizler. Kurulumda tam olarak bu yaşandı.
#
#   systemd `EnvironmentFile=` dosyayı çalıştırmaz, KEY=VALUE olarak ayrıştırır.
#   Bu betik systemd'nin davranışını taklit eder: hiçbir değer yorumlanmaz,
#   genişletilmez, çalıştırılmaz. Dolayısıyla kabuk enjeksiyonuna da kapalıdır
#   (dosyayı yazan root olsa da, ajanın root olabildiği bir makinede bu ucuz
#   bir güvence).
#
# KULLANIM
#   cc-admin-env.sh check [--phase0] [dosya]   Sözdizimi + eksik alan denetimi
#   cc-admin-env.sh get  KEY       [dosya]     Tek bir değeri yazdırır
#   cc-admin-env.sh dump           [dosya]     Ayrıştırılan tüm KEY=VALUE'lar
#                                              (SIR İÇERİR — ekrana basmadan önce düşün)
#
#   --phase0 : yalnızca watchdog'un ihtiyacı olan Telegram alanlarını arar
#              (FAZ 0'da servis henüz kurulmamıştır, diğerleri boş olabilir).
#
# ÇIKIŞ KODU: 0 = temiz, 1 = sorun var (satır satır rapor edilir), 2 = kullanım hatası
# ══════════════════════════════════════════════════════════════════════════

set -u

ENV_DEFAULT="/etc/cc-admin.env"

usage() {
  sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'
  exit 2
}

# ── Ayrıştırıcı ───────────────────────────────────────────────────────────
# systemd EnvironmentFile kuralları (kullandığımız altküme):
#   • boş satır ve `#` ile başlayan satır atlanır
#   • diğer her satır  KEY=VALUE  olmalı, KEY = [A-Za-z_][A-Za-z0-9_]*
#   • değeri saran tek/çift tırnak çifti soyulur; İÇERİK YORUMLANMAZ
parse_awk() {
  awk -v mode="$1" '
    function strip(v) {
      if (length(v) >= 2) {
        f = substr(v, 1, 1); l = substr(v, length(v), 1)
        if ((f == "\"" && l == "\"") || (f == "'"'"'" && l == "'"'"'"))
          return substr(v, 2, length(v) - 2)
      }
      return v
    }
    {
      line = $0
      sub(/^[ \t]+/, "", line)
      if (line == "" || substr(line, 1, 1) == "#") next
      eq = index(line, "=")
      key = (eq > 0) ? substr(line, 1, eq - 1) : ""
      sub(/[ \t]+$/, "", key)
      if (eq == 0 || key !~ /^[A-Za-z_][A-Za-z0-9_]*$/) {
        if (mode == "bad") printf "%d\t%s\n", NR, $0
        next
      }
      if (mode == "kv") printf "%s=%s\n", key, strip(substr(line, eq + 1))
    }
  ' "$2"
}

value_of() {   # value_of KEY FILE
  parse_awk kv "$2" | awk -v k="$1" 'index($0, k "=") == 1 { print substr($0, length(k) + 2) }' | tail -n1
}

# ── check ─────────────────────────────────────────────────────────────────
cmd_check() {
  local phase0=0
  [ "${1:-}" = "--phase0" ] && { phase0=1; shift; }
  local file="${1:-$ENV_DEFAULT}"
  local problems=0

  if [ ! -r "$file" ]; then
    printf '❌ %s okunamıyor (yok ya da izin yok — sudo ile dene)\n' "$file"
    return 1
  fi

  # 1) systemd'nin ayrıştıramayacağı satırlar
  local bad
  bad="$(parse_awk bad "$file")"
  if [ -n "$bad" ]; then
    printf '❌ KEY=VALUE olmayan satır(lar) — systemd bunları SESSİZCE atar:\n'
    printf '%s\n' "$bad" | while IFS=$'\t' read -r n text; do
      printf '     satır %s: %s\n' "$n" "$text"
    done
    problems=$((problems + 1))
  fi

  # 2) Kabuk sözdizimi — dosyayı `source` eden ESKİ komutlar (ve owner'in
  #    alışkanlığı) kırılmasın diye ayrıca kontrol edilir.
  if ! bash -n "$file" 2>/dev/null; then
    printf '❌ dosya KABUKTA source edilemez (bash -n hata veriyor):\n'
    bash -n "$file" 2>&1 | sed 's/^/     /'
    printf '     → tırnaksız < > $ ; karakteri içeren bir yer tutucu kalmış olabilir.\n'
    problems=$((problems + 1))
  fi

  # 3) Zorunlu alanlar
  local required
  if [ "$phase0" = "1" ]; then
    required="CC_ADMIN_TELEGRAM_BOT_TOKEN CC_ADMIN_TELEGRAM_CHAT_ID"
  else
    required="CC_ADMIN_CLIENT_ID CC_ADMIN_CLIENT_SECRET CC_ADMIN_JWT_SECRET CC_ADMIN_CONFIRM_SECRET CC_ADMIN_TELEGRAM_BOT_TOKEN CC_ADMIN_TELEGRAM_CHAT_ID"
    case "$(value_of CC_ADMIN_BYPASS_CF "$file")" in
      1|true|yes|on|True|TRUE) printf '⚠️  CC_ADMIN_BYPASS_CF açık — Cloudflare Access doğrulaması KAPALI. Üretimde olmamalı.\n' ;;
      *) required="$required CC_ADMIN_CF_TEAM_DOMAIN CC_ADMIN_CF_AUD" ;;
    esac
  fi

  local key val
  for key in $required; do
    val="$(value_of "$key" "$file")"
    if [ -z "$val" ]; then
      printf '❌ eksik/boş: %s\n' "$key"
      problems=$((problems + 1))
    elif case "$val" in *"<"*|*">"*) true ;; *) false ;; esac; then
      printf '❌ doldurulmamış yer tutucu: %s=%s\n' "$key" "$val"
      problems=$((problems + 1))
    fi
  done

  # 4) Uzunluk kuralları — servisin fail-fast kontrolüyle AYNI eşikler
  #    (config.mjs::assertServerConfig). Burada yakalanırsa servis hiç
  #    başlatılmadan görülür.
  if [ "$phase0" != "1" ]; then
    check_len CC_ADMIN_CLIENT_SECRET  24 "$file" || problems=$((problems + 1))
    check_len CC_ADMIN_JWT_SECRET     32 "$file" || problems=$((problems + 1))
    check_len CC_ADMIN_CONFIRM_SECRET 32 "$file" || problems=$((problems + 1))

    local jwt confirm
    jwt="$(value_of CC_ADMIN_JWT_SECRET "$file")"
    confirm="$(value_of CC_ADMIN_CONFIRM_SECRET "$file")"
    if [ -n "$jwt" ] && [ "$jwt" = "$confirm" ]; then
      printf '❌ CC_ADMIN_JWT_SECRET ile CC_ADMIN_CONFIRM_SECRET AYNI — ayrı olmalı (API jetonu onay jetonu yerine geçemesin).\n'
      problems=$((problems + 1))
    fi
  fi

  # 5) Bilgi
  if [ "$problems" -eq 0 ]; then
    printf '✅ %s temiz (%s)\n' "$file" \
      "$([ "$phase0" = 1 ] && echo 'FAZ 0 alanları' || echo 'tüm zorunlu alanlar')"
    return 0
  fi
  printf '\n%d sorun bulundu. Düzelt, sonra tekrar çalıştır.\n' "$problems"
  return 1
}

check_len() {   # check_len KEY MIN FILE
  local val; val="$(value_of "$1" "$3")"
  [ -z "$val" ] && return 0            # "eksik" olarak zaten raporlandı
  if [ "${#val}" -lt "$2" ]; then
    printf '❌ %s çok kısa (%d karakter, en az %d) — openssl rand -hex 32\n' "$1" "${#val}" "$2"
    return 1
  fi
  return 0
}

# ══════════════════════════════════════════════════════════════════════════
case "${1:-}" in
  check) shift; cmd_check "$@" ;;
  get)
    [ $# -ge 2 ] || usage
    file="${3:-$ENV_DEFAULT}"
    [ -r "$file" ] || { printf 'cc-admin-env.sh: %s okunamıyor\n' "$file" >&2; exit 1; }
    value_of "$2" "$file"
    ;;
  dump)
    file="${2:-$ENV_DEFAULT}"
    [ -r "$file" ] || { printf 'cc-admin-env.sh: %s okunamıyor\n' "$file" >&2; exit 1; }
    parse_awk kv "$file"
    ;;
  *) usage ;;
esac
