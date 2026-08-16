#!/usr/bin/env bash
#
# cc-admin-egress.sh — ccadmin kullanıcısının GİDEN trafiğini allowlist'e indirger.
#
# ══════════════════════════════════════════════════════════════════════════
# NE İŞE YARAR
# ══════════════════════════════════════════════════════════════════════════
# cc_admin'in en büyük riski prompt injection'dır: ajan log/git/docker
# çıktısı okur, o çıktıya gömülmüş bir talimat ajanı kandırabilir. Kilitlenme
# kalıpları (`lockout_patterns.json`) bunu KAPSAMAZ — `.env` dosyasını
# `curl` ile dışarı göndermek hiçbir kuralı ihlal etmez.
#
# Bunun bir kalıpla çözülememesi bilinçli bir kabuldür: dışarı çıkış aracı
# sayısı sonsuzdur (curl, wget, python, nc, ssh, dig, openssl s_client,
# /dev/tcp…). Komut kalıbıyla kapatmak imkânsızdır; ağ katmanında ise TEK
# bir kural yeter — hangi araçla denenirse denensin paket düşer.
#
# ⚠️ Bu betik KURAL YAZAR, kural UYGULAMAZ. owner çalıştırır (root gerekir).
#
# ══════════════════════════════════════════════════════════════════════════
# KULLANIM
# ══════════════════════════════════════════════════════════════════════════
#   sudo ./cc-admin-egress.sh install log     # 1. AŞAMA: yalnız LOG, hiçbir şey düşmez
#   sudo ./cc-admin-egress.sh status          # ne eşleşti, kaç paket
#   sudo ./cc-admin-egress.sh install drop    # 2. AŞAMA: allowlist dışı DROP
#   sudo ./cc-admin-egress.sh refresh         # allowlist adlarını yeniden çöz
#   sudo ./cc-admin-egress.sh remove          # her şeyi geri al
#
# Ayrıntılı gerekçe, doğrulama ve geri alma: deploy/egress-firewall.md
set -euo pipefail

CHAIN="CC_ADMIN_EGRESS"
SET4="cc_admin_allow_v4"
SET6="cc_admin_allow_v6"
EGRESS_USER="${CC_ADMIN_EGRESS_USER:-ccadmin}"
ALLOW_FILE="${CC_ADMIN_EGRESS_ALLOWLIST:-/etc/cc-admin-egress.allow}"
# Yalnızca test edilebilirlik için değişken: üretimde her zaman /etc/resolv.conf.
RESOLV_CONF="${CC_ADMIN_EGRESS_RESOLV_CONF:-/etc/resolv.conf}"

# Çözülen IP'ler bu süre boyunca sette kalır. Anthropic/Telegram Cloudflare
# arkasındadır ve IP'leri sık döner; TTL dolduğunda seti BOŞALTIP yeniden
# doldurmak, tam o anda süren bir isteği koparırdı. Bunun yerine `ipset`in
# kendi timeout'u kullanılır: her tazeleme `add -exist` yapar, eski kayıtlar
# kendiliğinden düşer. Böylece dönen IP'ler birikir, hiçbir an boşluk olmaz.
IP_TIMEOUT="${CC_ADMIN_EGRESS_IP_TIMEOUT:-7200}"

log()  { printf '  %s\n' "$*"; }
warn() { printf '  ⚠️  %s\n' "$*" >&2; }
die()  { printf '  ❌ %s\n' "$*" >&2; exit 1; }

require_root() {
  [ "$(id -u)" -eq 0 ] || die "root gerekiyor: sudo $0 $*"
}

require_tools() {
  local missing=()
  for t in iptables ip6tables ipset getent; do
    command -v "$t" >/dev/null 2>&1 || missing+=("$t")
  done
  if [ ${#missing[@]} -gt 0 ]; then
    die "eksik araç: ${missing[*]} — kur: apt install -y ipset iptables"
  fi
}

# ══════════════════════════════════════════════════════════════════════════
# Allowlist
# ══════════════════════════════════════════════════════════════════════════

# Dosya yoksa bu varsayılanlarla oluşturulur. Liste DAR tutulmuştur: her yeni
# ad, injection'ın kullanabileceği yeni bir kanaldır.
default_allowlist() {
  cat <<'EOF'
# /etc/cc-admin-egress.allow
#
# ccadmin kullanıcısının ulaşabileceği HOST ADLARI (her satır bir ad).
# `#` ile yorum, boş satırlar yok sayılır. Değişiklikten sonra:
#   sudo /opt/cc-admin/deploy/cc-admin-egress.sh refresh
#
# ⚠️ Her ek satır saldırı yüzeyidir: bu listedeki HERHANGİ bir hedefe veri
# yazabilen bir servis (pastebin, webhook toplayıcı, genel bir CDN) listeye
# girerse kural pratikte anlamını yitirir.

# — Claude Code CLI (ajanın kendisi çalışamazsa kanal ölür) —
api.anthropic.com
statsig.anthropic.com

# — Telegram bildirimleri (onay jetonları ve uyarılar buradan gider) —
api.telegram.org

# — npm (pinlenmiş CLI güncellemesi / bağımlılık onarımı) —
registry.npmjs.org

# — apt depoları —
# NOT: `sudo apt` kök kullanıcı olarak çalışır ve owner kuralına HİÇ TAKILMAZ
# (bkz. egress-firewall.md §"sudo boşluğu"). Bu satırlar yalnız ccadmin
# kimliğiyle yapılan doğrudan indirmeler içindir.
deb.debian.org
security.debian.org
archive.ubuntu.com
security.ubuntu.com

# — İsteğe bağlı: git uzak sunucuları. Ajanın depo klonlaması/çekmesi
#   gerekiyorsa aç. `github.com` aynı zamanda bir VERİ YAZMA kanalıdır
#   (gist/issue/push) — açmadan önce egress-firewall.md §"github riski".
# github.com
# git.example.invalid
EOF
}

ensure_allowlist() {
  if [ ! -f "$ALLOW_FILE" ]; then
    default_allowlist > "$ALLOW_FILE"
    chmod 0644 "$ALLOW_FILE"
    log "allowlist oluşturuldu: $ALLOW_FILE"
  fi
}

allow_hosts() {
  sed -e 's/#.*//' -e 's/[[:space:]]//g' "$ALLOW_FILE" | grep -v '^$' || true
}

ensure_sets() {
  ipset create "$SET4" hash:ip family inet  timeout "$IP_TIMEOUT" -exist
  ipset create "$SET6" hash:ip family inet6 timeout "$IP_TIMEOUT" -exist
}

# Adları çözüp setlere EKLER (silmez — bkz. IP_TIMEOUT gerekçesi).
refresh_sets() {
  ensure_allowlist
  ensure_sets

  local host ip added4=0 added6=0
  while read -r host; do
    [ -n "$host" ] || continue
    # Tek bir adın çözülememesi TAZELEMENİN TAMAMINI düşürmemeli: geri
    # kalan adlar (özellikle api.anthropic.com) çözülmeye devam etmeli.
    # Aynı `set -e` tuzağı için `if`; `|| true` ile de hata yutulur.
    while read -r ip _; do
      [ -n "$ip" ] || continue
      if ipset add "$SET4" "$ip" -exist 2>/dev/null; then added4=$((added4 + 1)); fi
    done < <(getent ahostsv4 "$host" 2>/dev/null | awk '{print $1}' | sort -u || true)
    while read -r ip _; do
      [ -n "$ip" ] || continue
      if ipset add "$SET6" "$ip" -exist 2>/dev/null; then added6=$((added6 + 1)); fi
    done < <(getent ahostsv6 "$host" 2>/dev/null | awk '{print $1}' | sort -u || true)
  done < <(allow_hosts)

  log "çözülen kayıt: IPv4=$added4  IPv6=$added6"
  log "settteki toplam: IPv4=$(set_count "$SET4")  IPv6=$(set_count "$SET6")"
}

# Her zaman bir SAYI basar. Boş dize basarsa `[ "$(set_count …)" -lt 1 ]`
# karşılaştırması sözdizimi hatası verir ve `set -e` kurulumu yarıda keser —
# zincir yarım kalır, koruma yoktur, kimse fark etmez.
set_count() {
  local n
  n="$(ipset list "$1" 2>/dev/null | awk '/^Number of entries:/ {print $NF}' || true)"
  case "$n" in ''|*[!0-9]*) printf '0\n' ;; *) printf '%s\n' "$n" ;; esac
}

# ══════════════════════════════════════════════════════════════════════════
# Zincir kurulumu
# ══════════════════════════════════════════════════════════════════════════

# Zinciri sıfırdan kurar (idempotent): önce temizle, sonra kuralları yaz.
#
# Kural sırası önemlidir — RETURN eden her kural zincirden ÇIKAR, en sondaki
# LOG/DROP'a ulaşmaz:
#   1. lo            → 99-root'un kendi API'si, systemd-resolved (127.0.0.53)
#   2. ESTABLISHED   → zaten kurulmuş bağlantının dönüş/devam paketleri
#   3. DNS           → yalnız yapılandırılmış çözücülere (bkz. §DNS sızıntısı)
#   4. allowlist seti
#   5. LOG (+ DROP)  → geri kalan her şey
build_chain() {
  local ipt="$1" set_name="$2" mode="$3" prefix="$4"

  "$ipt" -N "$CHAIN" 2>/dev/null || true
  "$ipt" -F "$CHAIN"

  "$ipt" -A "$CHAIN" -o lo -j RETURN
  "$ipt" -A "$CHAIN" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN

  local resolver
  for resolver in $(resolvers_for "$ipt"); do
    "$ipt" -A "$CHAIN" -p udp --dport 53 -d "$resolver" -j RETURN
    "$ipt" -A "$CHAIN" -p tcp --dport 53 -d "$resolver" -j RETURN
  done

  "$ipt" -A "$CHAIN" -m set --match-set "$set_name" dst -j RETURN

  "$ipt" -A "$CHAIN" -m limit --limit 12/min --limit-burst 24 \
    -j LOG --log-prefix "$prefix" --log-level 4
  if [ "$mode" = "drop" ]; then
    "$ipt" -A "$CHAIN" -j REJECT --reject-with icmp-port-unreachable 2>/dev/null \
      || "$ipt" -A "$CHAIN" -j DROP
  fi

  # OUTPUT'tan zincire atlama — yalnız ccadmin'e ait soketler.
  if ! "$ipt" -C OUTPUT -m owner --uid-owner "$EGRESS_USER" -j "$CHAIN" 2>/dev/null; then
    "$ipt" -A OUTPUT -m owner --uid-owner "$EGRESS_USER" -j "$CHAIN"
  fi
}

# Sistemin gerçek DNS çözücüleri. systemd-resolved kullanılıyorsa istek
# 127.0.0.53'e gider ve `lo` kuralıyla zaten geçer; asıl sorgu root'a ait
# `systemd-resolved` sürecinden çıkar ve owner kuralına HİÇ takılmaz.
resolvers_for() {
  local want_v6="no"
  [ "$1" = "ip6tables" ] && want_v6="yes"

  # ⚠️ `if` kullanılıyor, `[ … ] && printf` DEĞİL: `set -e` altında döngü
  # gövdesinin SON komutu bir `&&` listesiyse ve test başarısızsa kabuk
  # KOMPLE ÇIKAR. Eşleşmeyen ilk satır (ör. IPv4 kuralı için listedeki bir
  # IPv6 çözücü) döngüyü orada kesip geri kalan çözücüleri sessizce
  # düşürürdü — DNS kuralı eksik kurulur, `drop` modunda cc_admin ad
  # çözemez hâle gelirdi. Regresyon testi: test/egress.test.mjs.
  local addr is_v6
  while read -r _ addr _; do
    [ -n "$addr" ] || continue
    case "$addr" in *:*) is_v6="yes" ;; *) is_v6="no" ;; esac
    if [ "$is_v6" = "$want_v6" ]; then printf '%s\n' "$addr"; fi
  done < <(grep -E '^[[:space:]]*nameserver[[:space:]]' "$RESOLV_CONF" 2>/dev/null || true)
}

install_rules() {
  local mode="${1:-log}"
  case "$mode" in log|drop) ;; *) die "mod 'log' ya da 'drop' olmalı (verilen: $mode)" ;; esac

  id "$EGRESS_USER" >/dev/null 2>&1 || die "kullanıcı yok: $EGRESS_USER"

  refresh_sets

  # GÜVENLİK KİLİDİ: boş allowlist ile DROP moduna geçmek, cc_admin'i
  # api.anthropic.com'dan koparır — yani kanalı sessizce öldürür. Çözümleme
  # başarısızsa (açılışta ağ henüz hazır değil, DNS düşük) DROP'a GEÇME.
  if [ "$mode" = "drop" ] && [ "$(set_count "$SET4")" -lt 1 ]; then
    warn "allowlist çözülemedi (IPv4 set boş) — DROP moduna GEÇİLMEDİ, LOG modunda kalınıyor."
    warn "ağ/DNS düzelince tekrar çalıştır: $0 install drop"
    mode="log"
  fi

  local prefix4 prefix6
  if [ "$mode" = "drop" ]; then
    prefix4="CC_ADMIN_EGRESS_DROP4 "; prefix6="CC_ADMIN_EGRESS_DROP6 "
  else
    prefix4="CC_ADMIN_EGRESS_TEST4 "; prefix6="CC_ADMIN_EGRESS_TEST6 "
  fi

  build_chain iptables  "$SET4" "$mode" "$prefix4"
  build_chain ip6tables "$SET6" "$mode" "$prefix6"

  log "kurallar yüklendi — mod: $mode, kullanıcı: $EGRESS_USER"
  if [ "$mode" = "log" ]; then
    log "hiçbir paket DÜŞMÜYOR. İzlemek için:"
    log "  journalctl -k -f | grep CC_ADMIN_EGRESS_TEST"
  fi
}

remove_rules() {
  local ipt
  for ipt in iptables ip6tables; do
    while "$ipt" -C OUTPUT -m owner --uid-owner "$EGRESS_USER" -j "$CHAIN" 2>/dev/null; do
      "$ipt" -D OUTPUT -m owner --uid-owner "$EGRESS_USER" -j "$CHAIN"
    done
    "$ipt" -F "$CHAIN" 2>/dev/null || true
    "$ipt" -X "$CHAIN" 2>/dev/null || true
  done
  ipset destroy "$SET4" 2>/dev/null || true
  ipset destroy "$SET6" 2>/dev/null || true
  log "kurallar ve setler kaldırıldı (allowlist dosyası duruyor: $ALLOW_FILE)"
}

show_status() {
  printf '\n── iptables (IPv4) ──\n'
  iptables -L "$CHAIN" -n -v --line-numbers 2>/dev/null || log "zincir yok"
  printf '\n── ip6tables (IPv6) ──\n'
  ip6tables -L "$CHAIN" -n -v --line-numbers 2>/dev/null || log "zincir yok"
  printf '\n── allowlist setleri ──\n'
  log "IPv4 kayıt: $(set_count "$SET4")   IPv6 kayıt: $(set_count "$SET6")"
  printf '\n── son engellenen/işaretlenen paketler ──\n'
  journalctl -k -n 20 --no-pager 2>/dev/null | grep CC_ADMIN_EGRESS || log "kayıt yok"
}

case "${1:-}" in
  install) require_root "$@"; require_tools; install_rules "${2:-log}" ;;
  refresh) require_root "$@"; require_tools; refresh_sets ;;
  remove)  require_root "$@"; require_tools; remove_rules ;;
  status)  require_root "$@"; require_tools; show_status ;;
  *)
    sed -n '2,30p' "$0"
    exit 1
    ;;
esac
