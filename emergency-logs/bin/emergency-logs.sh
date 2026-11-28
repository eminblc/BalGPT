#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════════════
# emergency-logs — yetkisiz/anormal erişim uyarı sistemi
#
# AYRI bir Telegram botundan (emergency_logs_bot) haber verir. Ayrı bot
# olmasının sebebi: diğer botlarda trafik yoğun, uyarı kayboluyor.
#
# ── ÇERÇEVE ──────────────────────────────────────────────────────────────
# "Başarısız denemeleri bildir" YANLIŞ EKSENDİR. Alt alan adları
# Certificate Transparency günlüklerinde göründüğü için otomatik tarayıcılar
# 7/24 deneyecektir; başarısızlığa anında uyarı bağlanırsa bildirimler bir
# hafta içinde susturulur ve sistem ÖLÜR.
#
# ASIL ACİL DURUM: owner'in YAPMADIĞI BAŞARILI bir erişim.
#   → instant.rules   : nadir, başarılı, anında bildirilir (eşiksiz)
#   → threshold.rules : başarısızlıklar, imza+eşik+cooldown ile toplanır
#   → heartbeat       : günde bir "ayaktayım" + 24 saatlik özet
#
# HEARTBEAT NEDEN VAR: sessizlik belirsizdir. Bot susuyorsa ya her şey
# yolundadır ya da izleyici ölmüştür. Heartbeat bu ikisini ayırır.
#
# ── NEDEN SHELL + CURL (Node DEĞİL) ──────────────────────────────────────
# Bu makinenin IPv6 TCP yolu kırık. Node'un fetch'i AAAA kaydını önce
# deneyip ~10 sn timeout yiyor; cc_admin'in bildirimleri bugün tam olarak
# bu yüzden düştü (`journalctl -t cc-admin-audit` → telegram_poll_error:
# "fetch failed"). curl Happy Eyeballs ile IPv4'e düşer ve etkilenmez —
# cc-admin-watchdog.sh'ın sağlam çalışmasının sebebi de budur.
# BU BETİĞE ASLA NODE BAĞIMLILIĞI EKLEMEYİN.
#
# root olarak çalışır: journald + docker logs + 99-root logları okur.
# ══════════════════════════════════════════════════════════════════════════

set -u
set -o pipefail
# `set -e` BİLEREK YOK: bir kaynağın okunamaması diğerlerini atlatmamalı.
# İzleyicinin yarısı çalışmaktansa tamamı çalışsın (watchdog ile aynı gerekçe).

umask 077

# ── Yapılandırma ─────────────────────────────────────────────────────────
STATE="${EL_STATE_DIR:-/var/lib/emergency-logs}"
RULES="${EL_RULES_DIR:-/opt/emergency-logs/rules}"
N99_LOGS="${EL_99ROOT_LOGS:-/home/user/projects/workspace/99-root/outputs/logs}"

DEF_THRESHOLD="${EL_THRESHOLD:-3}"        # "15 dk içinde >3 olay"
DEF_WINDOW_MIN="${EL_WINDOW_MIN:-15}"
DEF_COOLDOWN_MIN="${EL_COOLDOWN_MIN:-30}"
HEARTBEAT_HOUR="${EL_HEARTBEAT_HOUR:-9}"

# cc_admin'in bekleyen onay isteklerini bıraktığı "bırakma kutusu".
# Bu betiğin İKİNCİ görevi: cc_admin'in kendi Telegram kolu öldüğünde
# BLOCK/CONFIRM onay bağlantısını KENDİ botundan iletmek (bkz. aşağıdaki
# `process_approval_spool` ve cc-admin/src/notify/approval_spool.mjs).
APPROVAL_SPOOL="${EL_APPROVAL_SPOOL:-/var/lib/cc-admin/approval_spool}"
APPROVAL_SPOOL_MAX="${EL_APPROVAL_SPOOL_MAX:-50}"

MAX_READ_BYTES="${EL_MAX_READ_BYTES:-2000000}"
# cc_admin denetim satirlarinin journal'da hangi kullanici adiyla yazildigi.
# Journal secimi sahtelenebilir `-t` etiketine DEGIL, journald'nin kendi
# doldurdugu (istemcinin yazamadigi) _SYSTEMD_UNIT/_UID alanlarina dayanir.
CCADMIN_USER="${EL_CCADMIN_USER:-ccadmin}"
MAX_LINE_CHARS="${EL_MAX_LINE_CHARS:-800}"
EXCERPT_CHARS="${EL_EXCERPT_CHARS:-320}"
SPOOL_MAX="${EL_SPOOL_MAX:-200}"

BOT_TOKEN="${EMERGENCY_BOT_TOKEN:-}"
CHAT_ID="${EMERGENCY_CHAT_ID:-}"

# İzlenecek docker konteynerleri — "kaynak_anahtari:konteyner_adi" çiftleri,
# boşlukla ayrılmış (ör. "sampleapp:<konteyner-adi> gitea:<konteyner-adi>",
# bkz. deploy/emergency-logs.env.example). Gerçek konteyner adları özeldir;
# koda GÖMÜLMEZ, yalnızca /etc/emergency-logs.env içinde yaşar (git dışı).
# Bir anahtar burada yoksa docker_container_for() boş döner, collect_docker
# o kaynağı sessizce atlar (bkz. aşağıdaki fonksiyon).
DOCKER_CONTAINERS="${EMERGENCY_DOCKER_CONTAINERS:-}"

# systemd EnvironmentFile ile zaten yükleniyor; bu blok ELDEN çalıştırma
# içindir (kendini sınama, hata ayıklama) — böylece owner'in tek satırlık
# `sudo EMERGENCY_LOGS_SELFTEST=1 /opt/emergency-logs/bin/emergency-logs.sh`
# komutu yeterli olur, env dosyasını ayrıca source etmesi gerekmez.
# Yalnızca DEĞERLER BOŞSA okunur; systemd'den gelen değerler ezilmez.
ENV_FILE="${EL_ENV_FILE:-/etc/emergency-logs.env}"
if { [ -z "$BOT_TOKEN" ] || [ -z "$CHAT_ID" ]; } && [ -r "$ENV_FILE" ]; then
  # `set -a` ile source: env dosyası yalnız KEY=VALUE içerir (yer tutucular
  # yorumludur — bkz. deploy/emergency-logs.env.example'daki gerekçe).
  # shellcheck disable=SC1090
  set -a; . "$ENV_FILE" 2>/dev/null; set +a
  BOT_TOKEN="${EMERGENCY_BOT_TOKEN:-}"
  CHAT_ID="${EMERGENCY_CHAT_ID:-}"
  DOCKER_CONTAINERS="${EMERGENCY_DOCKER_CONTAINERS:-$DOCKER_CONTAINERS}"
fi

DRY_RUN="${EL_DRY_RUN:-0}"
DRY_OUT="${EL_DRY_RUN_OUT:-/dev/stdout}"

mkdir -p "$STATE"/{cursors,sig,cooldown,spool} 2>/dev/null

# Günlük: stdout → journald (SyslogIdentifier=emergency-logs).
# Bilerek DOSYAYA yazmıyoruz: journal, bu betiğin yazamadığı bir depodur;
# cc_admin'in denetim izindeki "ikinci kopya" mantığının aynısı.
log()  { printf '%s %s\n' "$(date -Is)" "$*"; }
warn() { log "UYARI: $*"; }

# ══════════════════════════════════════════════════════════════════════════
# Kaynaklar
# ══════════════════════════════════════════════════════════════════════════
SOURCES="sec rcc raudit ractions ccaudit ccsvc sampleapp gitea"

src_kind() {
  case "$1" in
    sec|rcc|raudit|ractions) echo file ;;
    ccaudit|ccsvc)           echo journal ;;
    sampleapp|gitea)             echo docker ;;
    *)                       echo unknown ;;
  esac
}

# DOCKER_CONTAINERS içinden "anahtar:konteyner_adi" eşleşmesini çözer.
# Anahtar yoksa (yapılandırılmamışsa) boş döner — çağıran taraf (collect_docker)
# bunu "konteyner yok" gibi ele alıp o kaynağı sessizce atlar, hata vermez.
docker_container_for() {
  local key="$1" pair k
  for pair in $DOCKER_CONTAINERS; do
    k="${pair%%:*}"
    [ "$k" = "$key" ] && { printf '%s' "${pair#*:}"; return 0; }
  done
}

# cc_admin denetim izi: `-t cc-admin-audit` tek basina YETMEZ — herhangi bir
# yerel surec `logger -t cc-admin-audit` ile ayni etiketi basabilir (hem sahte
# olay uretir hem gercek olayi gurultuye gomer). _SYSTEMD_UNIT ve _UID
# journald tarafindan eklenen "guvenilir" alanlardir; istemci bunlari yazamaz.
# _UID yalnizca kullanici cozulebiliyorsa eklenir; _SYSTEMD_UNIT her durumda
# vardir, bu yuzden kullanici yoklugu secimi gevsetmez, sadece daraltmaz.
ccaudit_match() {
  local uid
  uid="$(id -u "$CCADMIN_USER" 2>/dev/null)"
  printf '%s' "SYSLOG_IDENTIFIER=cc-admin-audit _SYSTEMD_UNIT=cc-admin.service${uid:+ _UID=$uid}"
}

src_target() {
  case "$1" in
    sec)      echo "$N99_LOGS/security.log" ;;
    rcc)      echo "$N99_LOGS/remote_cc.log" ;;
    raudit)   echo "$N99_LOGS/remote_audit.log" ;;
    ractions) echo "$N99_LOGS/root_actions.log" ;;
    ccaudit)  ccaudit_match ;;
    ccsvc)    echo "-u cc-admin" ;;
    sampleapp)    docker_container_for sampleapp ;;
    gitea)    docker_container_for gitea ;;
  esac
}

SRC_OK=""; SRC_FAIL=""

# ── Imlec hazirlama: DEGERLENDIRMEDEN ONCE KALICILASTIRILMAZ ─────────────
# Eskiden imlec satirlar okunur okunmaz yaziliyordu; kurallar daha
# calismadan tik olurse (TimeoutStartSec=120, OOM, kill) o satirlar bir daha
# okunmuyor ve gercek olay SESSIZCE kaybolabiliyordu. Simdi her kaynak yeni
# imleci `cursors/<anahtar>.next` dosyasina HAZIRLAR; `commit_cursors`,
# yalnizca kurallar + esik degerlendirmesi bittikten sonra (mesajlar ya
# gitti ya da spool'a alindi) bunlari asil imlecin yerine koyar. Tik yarida
# olurse sonraki tik ayni satirlari TEKRAR okur: en kotu halde tekrar
# bildirim (tekrar bastirma kapsar), asla kayip olay degil.
stage_cursor() { printf '%s\n' "$2" > "$STATE/cursors/$1.next"; }

commit_cursors() {
  local f key n=0
  for f in "$STATE"/cursors/*.next; do
    [ -e "$f" ] || continue
    key="$(basename "$f" .next)"
    mv -f "$f" "$STATE/cursors/$key" && n=$((n + 1))
  done
  return 0
}

# Toplama sirasinda stdout batch dosyasina gittigi icin (bkz. main) burada
# log()/warn() KULLANILMAZ: satirlar kurallara sokulur ve journal'a hic
# dusmez. Notlar biriktirilir, toplama bitince main() yazar/bildirir.
DEFERRED_LOGS=""; GAP_NOTES=""
defer_log() { DEFERRED_LOGS="${DEFERRED_LOGS}$1"$'\n'; }
note_gap()  { GAP_NOTES="${GAP_NOTES}$1"$'\n'; defer_log "UYARI: $1"; }

# Okunamayan/ertelenen veri = izleme kor noktasi. Kullaniciya haber verilir;
# bildirim kaynak basina 30 dk'da bir (tahliye birkac tik surerse gurultu
# olmasin diye) gider, ama her tik journal'a ve events.log'a yazilir.
report_gaps() {
  local line key cd last
  [ -n "$GAP_NOTES" ] || return 0
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    key="${line%%:*}"; cd="$STATE/cooldown/gap-$key"
    record_event gap "gap" "$key" - "$line"
    CNT_GAPS=$((CNT_GAPS + 1))
    if [ -f "$cd" ]; then
      last="$(cat "$cd" 2>/dev/null || echo 0)"
      [ $((NOW - last)) -lt 1800 ] && continue
    fi
    send "$(printf '%s\n' \
      "⚠️ emergency-logs KOR NOKTA: okuma eksik" \
      "$line" \
      "Not    : kaynak asiri dolu/donmus olabilir (dolgu ile gercek olay gomme girisimi dahil). Ayrintilar icin sudo journalctl -t emergency-logs." \
      "Zaman  : $(date -Is)")" && printf '%s\n' "$NOW" > "$cd"
  done <<< "$GAP_NOTES"
}

# Dondurulmus (rotasyonla yeniden adlandirilmis) eski dosyayi INODE ile bulur:
# imlec hangi inode'u okuyordu ise onun artik hangi adla durdugu aranir.
# Sikistirilmis kopyalar atlanir (yeni inode alirlar zaten).
find_rotated_copy() {
  local path="$1" inode="$2" c
  [ -n "$inode" ] || return 1
  for c in "$path".[0-9]* "$path"-[0-9]* "$path".old; do
    [ -f "$c" ] && [ -r "$c" ] || continue
    case "$c" in *.gz|*.xz|*.zst|*.bz2) continue ;; esac
    if [ "$(stat -c %i "$c" 2>/dev/null)" = "$inode" ]; then
      printf '%s' "$c"; return 0
    fi
  done
  return 1
}

# [start, end) araligini okur. Aralik MAX_READ_BYTES'i asarsa EN ESKI kisim
# okunur (satir sinirina hizali) ve imlec yalnizca okunan yere kadar ilerler;
# kalan sonraki tiklarda tahliye edilir. Eskiden SON 2 MB okunup imlec sona
# aliniyordu: arada kalan her sey — sahte dolgu ile gomulmus gercek olay
# dahil — bir daha hic okunmuyordu.
#   RR_END  = okunan son offset (yeni imlec)
#   RR_LEFT = okunmadan kalan bayt
RR_END=0; RR_LEFT=0
read_range() {
  local path="$1" start="$2" end="$3" len tmp take last keep
  RR_END="$end"; RR_LEFT=0
  len=$((end - start))
  [ "$len" -gt 0 ] || return 0

  if [ "$len" -le "$MAX_READ_BYTES" ]; then
    # head -c: stat'tan sonra eklenen baytlar bu tikte okunmaz (imlec = end),
    # yoksa ayni baytlar sonraki tikta ikinci kez okunurdu.
    tail -c "+$((start + 1))" "$path" 2>/dev/null | head -c "$len" | cut -c "1-$MAX_LINE_CHARS"
    return 0
  fi

  tmp="$(mktemp "$STATE/.chunk.XXXXXX" 2>/dev/null)" || { RR_END="$start"; RR_LEFT="$len"; return 0; }
  tail -c "+$((start + 1))" "$path" 2>/dev/null | head -c "$MAX_READ_BYTES" > "$tmp"
  take="$MAX_READ_BYTES"
  last="$(tail -c 1 "$tmp" | od -An -tx1 | tr -d ' \n')"
  if [ "$last" != "0a" ]; then
    keep="$(LC_ALL=C sed '$d' "$tmp" | wc -c | tr -d ' ')"
    [ "${keep:-0}" -gt 0 ] && take="$keep"     # tek satir MAX'tan buyukse bolunur
  fi
  head -c "$take" "$tmp" | cut -c "1-$MAX_LINE_CHARS"
  rm -f "$tmp"
  RR_END=$((start + take)); RR_LEFT=$((end - RR_END))
  return 0
}

# ── Dosya kaynağı: bayt imleci + inode (rotasyona dayanıklı) ─────────────
collect_file() {
  local key="$1" path="$2" cur="$STATE/cursors/$key"
  local inode size prev_inode prev_off old osize

  if [ ! -r "$path" ]; then
    warn "$key: okunamiyor ($path)"; SRC_FAIL="$SRC_FAIL $key"; return 0
  fi
  inode="$(stat -c %i "$path" 2>/dev/null)" || return 0
  size="$(stat -c %s "$path" 2>/dev/null)"  || return 0

  prev_inode=""; prev_off=""
  [ -f "$cur" ] && IFS='|' read -r prev_inode prev_off < "$cur"

  # İLK ÇALIŞMA: geçmişi HİÇ okuma, sadece imleci bugüne kur.
  # 4 aylık arşivi "yeni olay" diye bildirmek sistemin ilk gününde
  # güvenilirliğini yok ederdi.
  if [ -z "${prev_off:-}" ]; then
    stage_cursor "$key" "$inode|$size"
    SRC_OK="$SRC_OK $key"; return 0
  fi

  if [ "$inode" != "$prev_inode" ]; then
    # ROTASYON: imlecin okudugu eski dosyanin kalani YENI dosyadan once
    # okunur (eskiden atlaniyordu: rotasyon aninda yazilmis ama okunmamis
    # satirlar kayboluyordu).
    old="$(find_rotated_copy "$path" "$prev_inode")"
    if [ -n "$old" ]; then
      osize="$(stat -c %s "$old" 2>/dev/null || echo 0)"
      if [ "$osize" -gt "$prev_off" ]; then
        read_range "$old" "$prev_off" "$osize"
        if [ "$RR_LEFT" -gt 0 ]; then
          # Eski dosyanin kalani bitmedi: imlec ESKI inode'da kalir, yeni
          # dosyaya sonraki tikta (kalan tahliye edilince) gecilir.
          note_gap "$key: rotasyon sonrasi eski dosyada ${RR_LEFT} bayt birikmis, ${MAX_READ_BYTES} bayt/tik okunuyor (kalan sonraki tiklarda)"
          stage_cursor "$key" "$prev_inode|$RR_END"
          SRC_OK="$SRC_OK $key"; return 0
        fi
      fi
      defer_log "$key: rotasyon algilandi, eski dosyanin ($old) kalani okundu"
    else
      note_gap "$key: rotasyon algilandi ama eski dosya bulunamadi (silinmis/sikistirilmis) — rotasyon aninda okunmamis satirlar okunamadi"
    fi
    prev_off=0
  elif [ "$size" -lt "$prev_off" ]; then
    note_gap "$key: dosya yerinde kisaldi (copytruncate?) — kisaltilmadan onceki okunmamis satirlar okunamadi"
    prev_off=0
  fi

  read_range "$path" "$prev_off" "$size"
  if [ "$RR_LEFT" -gt 0 ]; then
    note_gap "$key: $((size - prev_off)) bayt birikmis, tik basina ${MAX_READ_BYTES} bayt okunuyor — ${RR_LEFT} bayt sonraki tiklara ERTELENDI"
  fi
  stage_cursor "$key" "$inode|$RR_END"
  SRC_OK="$SRC_OK $key"
}

# ── journald kaynağı: --after-cursor (zaman damgası değil) ───────────────
collect_journal() {
  local key="$1" args="$2" cur="$STATE/cursors/$key" prev out newcur first
  prev=""; [ -f "$cur" ] && prev="$(cat "$cur" 2>/dev/null)"

  # shellcheck disable=SC2086  # $args bilerek bölünüyor ("_SYSTEMD_UNIT=… _UID=…")
  if [ -z "$prev" ]; then
    first="$(journalctl $args -n 1 --show-cursor -o cat --no-pager 2>/dev/null \
      | sed -n 's/^-- cursor: //p')"
    [ -n "$first" ] && stage_cursor "$key" "$first"
    SRC_OK="$SRC_OK $key"; return 0
  fi

  # shellcheck disable=SC2086
  out="$(journalctl $args --after-cursor="$prev" --show-cursor -o cat --no-pager 2>/dev/null)"
  if [ $? -ne 0 ]; then SRC_FAIL="$SRC_FAIL $key"; return 0; fi

  # Imlec YALNIZCA hazirlanir; kurallar bitince commit_cursors kalicilastirir.
  newcur="$(printf '%s\n' "$out" | sed -n 's/^-- cursor: //p' | tail -1)"
  [ -n "$newcur" ] && stage_cursor "$key" "$newcur"

  printf '%s\n' "$out" | grep -v '^-- cursor: ' | cut -c "1-$MAX_LINE_CHARS"
  SRC_OK="$SRC_OK $key"
}

# ── docker kaynağı: --since/--until zaman penceresi ──────────────────────
collect_docker() {
  local key="$1" cname="$2" cur="$STATE/cursors/$key" since now

  # Yapılandırılmamış anahtar — `docker_container_for` boş döndü. Kaynak
  # SESSİZCE atlanır; modül başındaki sözleşme (ve docker_container_for'un
  # kendi yorumu) budur. Boş adla `docker inspect ""` çağrılırsa her tikte
  # kalıcı bir `kaynak_hata` üretilir ve GERÇEK kaynak arızalarını maskeler:
  # "kaynak_hata=yok" satırı, hiçbir şey söylemeyen bir satıra dönüşür.
  [ -n "$cname" ] || return 0

  command -v docker >/dev/null 2>&1 || { SRC_FAIL="$SRC_FAIL $key"; return 0; }
  if ! docker inspect "$cname" >/dev/null 2>&1; then
    warn "$key: konteyner yok ($cname)"; SRC_FAIL="$SRC_FAIL $key"; return 0
  fi

  now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  since=""; [ -f "$cur" ] && since="$(cat "$cur" 2>/dev/null)"
  stage_cursor "$key" "$now"

  # İlk çalışma: geçmişi okuma.
  [ -z "$since" ] && { SRC_OK="$SRC_OK $key"; return 0; }

  # NOT: --since kapsayıcıdır; sınırdaki satır iki tik'te birden görülebilir.
  # Etkisi yalnızca eşik sayacında +1'dir, yanlış alarm üretmez.
  docker logs --since "$since" --until "$now" "$cname" 2>&1 | cut -c "1-$MAX_LINE_CHARS"
  SRC_OK="$SRC_OK $key"
}

collect_source() {
  case "$(src_kind "$1")" in
    file)    collect_file    "$1" "$(src_target "$1")" ;;
    journal) collect_journal "$1" "$(src_target "$1")" ;;
    docker)  collect_docker  "$1" "$(src_target "$1")" ;;
  esac
}

# ══════════════════════════════════════════════════════════════════════════
# Maskeleme — mesaj GÖNDERİLMEDEN ÖNCE, istisnasız
# ══════════════════════════════════════════════════════════════════════════
# İki kat:
#   1. desen tabanlı (rules/redact.sed — 99-root LogRedactor'ün karşılığı)
#   2. değer tabanlı (bu botun KENDİ token'ı/chat_id'si literal olarak)
# 2. kat şart: 1. kat deseni tutmasa bile kendi sırrımız asla mesaja düşmez.
redact() {
  local out
  if [ -r "$RULES/redact.sed" ]; then
    out="$(sed -E -f "$RULES/redact.sed" 2>/dev/null)"
  else
    warn "redact.sed YOK — maskeleme yapilamiyor, satir gonderilmeyecek"
    printf '<maskeleme kurallari okunamadi — satir gizlendi>'; return 0
  fi
  printf '%s' "$out" | awk -v s1="$BOT_TOKEN" -v s2="$CHAT_ID" '
    function repl(line, s,   p, out) {
      if (s == "" || length(s) < 6) return line
      out = ""
      while ((p = index(line, s)) > 0) {
        out = out substr(line, 1, p - 1) "<redacted>"
        line = substr(line, p + length(s))
      }
      return out line
    }
    { print repl(repl($0, s1), s2) }'
}

excerpt() { printf '%s' "$1" | redact | tr -d '\r' | cut -c "1-$EXCERPT_CHARS"; }

# ══════════════════════════════════════════════════════════════════════════
# Telegram gönderimi
# ══════════════════════════════════════════════════════════════════════════
# parse_mode BİLEREK YOK (düz metin): log satırları `_ * [ ` ` gibi
# karakterlerle dolu; Markdown/HTML modunda Telegram 400 döner ve mesaj
# SESSİZCE kaybolur. Uyarı sisteminde sessiz kayıp en kötü arızadır.
send_raw() {
  local text="$1"
  if [ "$DRY_RUN" = "1" ]; then
    printf '=== MESAJ ===\n%s\n' "$text" >> "$DRY_OUT"; return 0
  fi
  [ -z "$BOT_TOKEN" ] || [ -z "$CHAT_ID" ] && return 1
  # curl HTTP hatasinda (429/400/5xx) de 0 doner; teslim ANCAK HTTP 2xx +
  # govdede "ok":true ise sayilir. Aksi halde cagiran spool'a alir / dosyayi
  # siler-silmez karar verir; yanlis basari uyarinin sessizce kaybolmasidir.
  local resp code body
  resp="$(curl -sS --max-time 20 -w '\n%{http_code}' \
    -X POST "https://api.telegram.org/bot${BOT_TOKEN}/sendMessage" \
    --data-urlencode "chat_id=${CHAT_ID}" \
    --data-urlencode "text=${text}" \
    --data-urlencode "disable_web_page_preview=true" </dev/null 2>/dev/null)" || return 1
  code="${resp##*$'\n'}"
  body="${resp%$'\n'*}"
  case "$code" in 2??) ;; *) warn "telegram HTTP $code — teslim edilmedi"; return 1 ;; esac
  case "$body" in *'"ok":true'*|*'"ok": true'*) return 0 ;; esac
  warn "telegram yaniti ok:true degil — teslim edilmedi"
  return 1
}

# Gönderilemeyen mesaj KAYBOLMAZ, spool'a yazılır ve sonraki tik'te denenir.
spool() {
  local n; n="$(find "$STATE/spool" -name '*.txt' 2>/dev/null | wc -l)"
  if [ "$n" -ge "$SPOOL_MAX" ]; then
    warn "spool dolu ($n) — en eski mesaj dusuruluyor"
    find "$STATE/spool" -name '*.txt' -printf '%T@ %p\n' 2>/dev/null \
      | sort -n | head -1 | cut -d' ' -f2- | xargs -r rm -f
  fi
  printf '%s' "$1" > "$STATE/spool/$(date +%s).$$.$RANDOM.txt"
}

send() {
  if send_raw "$1"; then return 0; fi
  warn "gonderim BASARISIZ — spool'a alindi"
  spool "$1"; return 1
}

flush_spool() {
  local f
  for f in "$STATE"/spool/*.txt; do
    [ -e "$f" ] || continue
    if send_raw "$(cat "$f" 2>/dev/null)"; then
      rm -f "$f"; log "spool'daki mesaj gonderildi ($(basename "$f"))"
    else
      break   # ağ hâlâ kapalı; sırayı bozmadan bırak
    fi
  done
}

# ══════════════════════════════════════════════════════════════════════════
# Alan çıkarımı — imza (olay tipi + kaynak IP + hedef) için
# ══════════════════════════════════════════════════════════════════════════
extract_ip() {
  local l="$1" ip=""
  # honeypot: cf_ip(doğrulanmamış)=<gerçek istemci>. Peer 127.0.0.1 (tünel)
  # olduğu için ÖNCE buna bakılır. DOĞRULANMAMIŞTIR (spoof edilebilir) —
  # mesajda bu şekilde etiketlenir.
  ip="$(printf '%s' "$l" | grep -oE 'cf_ip\(do[^)]*\)=[0-9a-fA-F.:]+'   | head -1 | sed 's/.*=//')"
  # cf_ip DOĞRULANMAMIŞTIR: honeypot yüzeyi CF Access'in arkasında değil,
  # bot doğrudan origin'e vurup bu başlığı uydurabilir (ban-poisoning).
  # owner bu IP'ye dayanıp işlem yapmasın diye mesajda etiketleniyor.
  [ -n "$ip" ] && { printf '%s' "$ip (dogrulanmamis)"; return 0; }
  [ -z "$ip" ] && ip="$(printf '%s' "$l" | grep -oE '"cf-connecting-ip":"[^"]+"' | head -1 | sed 's/.*:"//; s/"$//')"
  [ -z "$ip" ] && ip="$(printf '%s' "$l" | grep -oE '"ip":"[^"]*"'      | head -1 | sed 's/.*:"//; s/"$//')"
  [ -z "$ip" ] && ip="$(printf '%s' "$l" | grep -oE '\bip=[0-9a-fA-F.:]+' | head -1 | sed 's/.*=//')"
  [ -z "$ip" ] && ip="$(printf '%s' "$l" | grep -oE 'peer=[0-9a-fA-F.:]+' | head -1 | sed 's/.*=//')"
  [ -z "$ip" ] && ip="$(printf '%s' "$l" | grep -oE 'for \[?[0-9a-fA-F.:]+\]?:[0-9]+' | head -1 | sed 's/^for //; s/:[0-9]*$//')"
  printf '%s' "${ip:--}"
}

extract_ray() {
  local r
  r="$(printf '%s' "$1" | grep -oE '(cf_ray=|"cf-ray":")[0-9a-f]+-[A-Z]{3}' | head -1 | sed 's/.*=//; s/.*:"//')"
  printf '%s' "$r"
}

extract_target() {
  local l="$1" t=""
  t="$(printf '%s' "$l" | grep -oE '"path":"[^"]*"' | head -1 | sed 's/.*:"//; s/"$//')"
  [ -z "$t" ] && t="$(printf '%s' "$l" | grep -oE '"url":"[^"]*"'  | head -1 | sed 's/.*:"//; s/"$//')"
  [ -z "$t" ] && t="$(printf '%s' "$l" | grep -oE '\bpath=[^ ",]+' | head -1 | sed 's/.*=//')"
  [ -z "$t" ] && t="$(printf '%s' "$l" | grep -oE '\b(GET|POST|PUT|DELETE|HEAD) /[^ ?]*' | head -1)"
  [ -z "$t" ] && t="$(printf '%s' "$l" | grep -oE '"tool":"[^"]*"'  | head -1 | sed 's/.*:"//; s/"$//')"
  # cc_admin olaylarının çoğunda yol yoktur; bağlam client_id/actor'dadır.
  [ -z "$t" ] && t="$(printf '%s' "$l" | grep -oE '"client_id":"[^"]*"' | head -1 | sed 's/.*:"//; s/"$//; s/^/client=/')"
  [ -z "$t" ] && t="$(printf '%s' "$l" | grep -oE '"actor":"[^"]*"'     | head -1 | sed 's/.*:"//; s/"$//; s/^/actor=/')"
  printf '%s' "${t:--}" | cut -c1-120
}

# İmzada hedefin DEĞİŞKEN kısımları sabitlenir: job/session UUID'leri
# olmasaydı aynı saldırı her istekte YENİ imza üretir, eşiğe hiç ulaşmazdı.
sig_target() { printf '%s' "$1" | sed -E 's/[0-9a-fA-F]{8,}/<id>/g; s/[0-9]{4,}/<n>/g'; }

sig_of() { printf '%s|%s|%s' "$1" "$2" "$3" | sha256sum | cut -c1-16; }

# ══════════════════════════════════════════════════════════════════════════
# Olay işleme
# ══════════════════════════════════════════════════════════════════════════
NOW="$(date +%s)"
EVENTS="$STATE/events.log"
CNT_INSTANT=0; CNT_BUCKETED=0; CNT_ALERTS=0; CNT_SUPPRESSED=0; CNT_GAPS=0

record_event() { printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$NOW" "$1" "$2" "$3" "$4" "$5" >> "$EVENTS"; }

handle_instant() {
  local id="$1" src="$2" title="$3" line="$4" dedupe="${5:-0}"
  local ip ray target msg sh mfile mlast

  ip="$(extract_ip "$line")"; ray="$(extract_ray "$line")"; target="$(extract_target "$line")"

  # ── TEKRAR BASTIRMA (instant.rules 8. sütunu) ──────────────────────────
  # ÖLÇÜM (2026-08-16): `auth_token_issued` 24 saatte 39 kez tetiklendi —
  # ancak 38'i TEK bir saatte, cc_admin'in kurulum/kabul testi penceresinde.
  # Durağan hâlde oturum başına ~1. Yine de aktif bir yönetim oturumunda
  # jeton 30 dakikada bir yenilendiği için seri hâlde tetiklenebiliyor.
  #
  # 38 mesajlık bir saat, görevin uyardığı "bildirimler susturulur ve sistem
  # ölür" arızasının ta kendisidir. Bu yüzden: İLK olay ANINDA gider
  # (gecikme YOK — tespit değeri korunur), aynı imzanın penceredeki
  # TEKRARLARI bastırılır. Bilgi kaybolmaz: hepsi events.log'a yazılır ve
  # günlük heartbeat'te sayısıyla görünür.
  #
  # dedupe=0 → hiç bastırma (gerçekten nadir olaylar: BLOCK onayı, break-glass).
  if [ "${dedupe:-0}" != "0" ] && [ -n "${dedupe:-}" ]; then
    sh="$(sig_of "$id" "$ip" "$(sig_target "$target")")"
    mfile="$STATE/cooldown/i-$sh"
    if [ -f "$mfile" ]; then
      mlast="$(cat "$mfile" 2>/dev/null || echo 0)"
      if [ $((NOW - mlast)) -lt $((dedupe * 60)) ]; then
        record_event instant-repeat "$id" "$src" "$ip" "$target"
        CNT_SUPPRESSED=$((CNT_SUPPRESSED + 1))
        log "ANINDA-TEKRAR bastirildi id=$id ip=$ip (pencere ${dedupe} dk)"
        return 0
      fi
    fi
    printf '%s\n' "$NOW" > "$mfile"
  fi

  msg="$(printf '%s\n' \
    "🚨 ${title}" \
    "Ne     : ${id}  (kaynak: ${src})" \
    "Nereden: ip=${ip}${ray:+  cf-ray=${ray}}" \
    "Hedef  : ${target}" \
    "Zaman  : $(date -Is)" \
    "Satir  : $(excerpt "$line")")"

  send "$msg"
  record_event instant "$id" "$src" "$ip" "$target"
  CNT_INSTANT=$((CNT_INSTANT + 1))
  log "ANINDA id=$id src=$src ip=$ip"
}

handle_threshold() {
  local id="$1" src="$2" title="$3" line="$4" thr="$5" win="$6" cool="$7"
  local ip target st sh

  ip="$(extract_ip "$line")"; target="$(extract_target "$line")"
  st="$(sig_target "$target")"
  sh="$(sig_of "$id" "$ip" "$st")"

  printf '%s\n' "$NOW" >> "$STATE/sig/$sh.ts"
  # Meta her seferinde yazılır: eşik/pencere değerleri kural dosyasından
  # değiştirildiğinde bekleyen imzalar da yeni değerle değerlendirilsin.
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$id" "$src" "$title" "$ip" "$target" "$thr" "$win" > "$STATE/sig/$sh.meta"
  printf '%s\n' "$cool" > "$STATE/sig/$sh.cool"
  excerpt "$line" > "$STATE/sig/$sh.sample"

  record_event bucket "$id" "$src" "$ip" "$target"
  CNT_BUCKETED=$((CNT_BUCKETED + 1))
}

# ── Eşik değerlendirmesi: tüm kaynaklar işlendikten SONRA ────────────────
evaluate_buckets() {
  local ts meta cool sh id src title ip target thr win cooldown
  local cutoff count first last cdfile cdlast msg

  for ts in "$STATE"/sig/*.ts; do
    [ -e "$ts" ] || continue
    sh="$(basename "$ts" .ts)"
    meta="$STATE/sig/$sh.meta"; cool="$STATE/sig/$sh.cool"
    [ -f "$meta" ] || { rm -f "$ts"; continue; }

    IFS=$'\t' read -r id src title ip target thr win < "$meta"
    thr="${thr:-$DEF_THRESHOLD}";  [ -z "$thr" ] && thr="$DEF_THRESHOLD"
    win="${win:-$DEF_WINDOW_MIN}"; [ -z "$win" ] && win="$DEF_WINDOW_MIN"
    cooldown="$DEF_COOLDOWN_MIN"
    [ -f "$cool" ] && { cooldown="$(cat "$cool")"; [ -z "$cooldown" ] && cooldown="$DEF_COOLDOWN_MIN"; }

    # Pencere dışına düşen olayları at — sayaç DAİMA "son WIN dakika"dır.
    cutoff=$((NOW - win * 60))
    awk -v c="$cutoff" '$1 >= c' "$ts" > "$ts.tmp" 2>/dev/null && mv -f "$ts.tmp" "$ts"

    count="$(wc -l < "$ts" 2>/dev/null | tr -d ' ')"; count="${count:-0}"

    # Pencere boşaldıysa imzanın tüm durumunu temizle (durum dizini şişmesin).
    if [ "$count" -eq 0 ]; then
      rm -f "$ts" "$meta" "$cool" "$STATE/sig/$sh.sample"
      continue
    fi

    # Eşik: "15 dk içinde >3 olay" → kesin olarak BÜYÜK, eşit değil.
    [ "$count" -le "$thr" ] && continue

    # Cooldown açıksa sayım DEVAM eder ama mesaj gitmez. Sıfırlamıyoruz:
    # saldırı cooldown boyunca sürerse süre biter bitmez tekrar bildirilsin.
    cdfile="$STATE/cooldown/$sh"
    if [ -f "$cdfile" ]; then
      cdlast="$(cat "$cdfile" 2>/dev/null || echo 0)"
      if [ $((NOW - cdlast)) -lt $((cooldown * 60)) ]; then
        log "ESIK ASILDI ama COOLDOWN acik sh=$sh id=$id count=$count"
        continue
      fi
    fi

    first="$(head -1 "$ts")"; last="$(tail -1 "$ts")"
    msg="$(printf '%s\n' \
      "⚠️ ${title}" \
      "Ne     : ${id} — ${count} olay / son ${win} dk (esik >${thr})" \
      "Nereden: ip=${ip}   hedef: ${target}" \
      "Pencere: $(date -d "@$first" '+%H:%M:%S') → $(date -d "@$last" '+%H:%M:%S')  (kaynak: ${src})" \
      "Ornek  : $(cat "$STATE/sig/$sh.sample" 2>/dev/null)" \
      "Not    : bu imza ${cooldown} dk sessize alindi.")"

    send "$msg"
    printf '%s\n' "$NOW" > "$cdfile"
    : > "$ts"                       # sayacı sıfırla, imza yaşamaya devam etsin
    CNT_ALERTS=$((CNT_ALERTS + 1))
    log "ESIK UYARISI id=$id ip=$ip count=$count"
  done

  # Süresi çoktan geçmiş cooldown dosyalarını temizle (2 gün).
  find "$STATE/cooldown" -type f -mtime +2 -delete 2>/dev/null
}

# ══════════════════════════════════════════════════════════════════════════
# Kural işleme
# ══════════════════════════════════════════════════════════════════════════
BATCH=""
process_rules() {
  local file="$1" mode="$2"
  local id src match excl title thr win cool
  local srclist s f line

  [ -r "$file" ] || { warn "kural dosyasi okunamadi: $file"; return 0; }

  local nf
  while IFS='|' read -r id src match excl title thr win cool extra; do
    case "${id:-}" in ''|\#*) continue ;; esac

    # BİÇİM DENETİMİ — sessiz bozulmaya karşı.
    # `|` hem alan ayırıcı hem ERE alternasyon operatörü olduğu için
    # kurala `(a|b)` yazılırsa satır bölünür ve kural SESSİZCE yanlış
    # çalışır. Burada gürültülü şekilde reddedilir. (Çözüm: alternasyon
    # yerine aynı ID ile birden çok satır.)
    if [ -n "${extra:-}" ]; then
      warn "kural REDDEDILDI (8'den fazla alan — ERE alternasyonu '|' mi kullandiniz?): ${id}"
      continue
    fi
    [ -z "${match:-}" ] && continue

    if [ "$src" = "*" ]; then srclist="$SOURCES"; else srclist="$src"; fi

    for s in $srclist; do
      f="$BATCH/$s"
      [ -s "$f" ] || continue
      while IFS= read -r line; do
        [ -z "$line" ] && continue
        if [ -n "${excl:-}" ] && printf '%s' "$line" | grep -Eq "$excl" 2>/dev/null; then
          continue
        fi
        if [ "$mode" = instant ]; then
          handle_instant "$id" "$s" "${title:-$id}" "$line" "${cool:-0}"
        else
          handle_threshold "$id" "$s" "${title:-$id}" "$line" \
            "${thr:-$DEF_THRESHOLD}" "${win:-$DEF_WINDOW_MIN}" "${cool:-$DEF_COOLDOWN_MIN}"
        fi
      done < <(grep -E "$match" "$f" 2>/dev/null)
    done
  done < "$file"
}

# ══════════════════════════════════════════════════════════════════════════
# Dosya bütünlüğü — sudoers / cloudflared / authorized_keys / env / gate
# ══════════════════════════════════════════════════════════════════════════
check_watched_files() {
  local list="$RULES/watch_files.list"
  local old="$STATE/hashes" new="$STATE/hashes.new"
  local pat p h first=0

  [ -r "$list" ] || { warn "watch_files.list okunamadi"; return 0; }
  [ -f "$old" ] || first=1
  : > "$new"

  while IFS= read -r pat; do
    case "${pat:-}" in ''|\#*) continue ;; esac
    # Glob genişlemesi bilerek tırnaksız.
    for p in $pat; do
      [ -e "$p" ] || continue
      h="$(sha256sum "$p" 2>/dev/null | cut -d' ' -f1)"
      printf '%s\t%s\n' "$p" "${h:-OKUNAMADI}" >> "$new"
    done
  done < "$list"

  sort -o "$new" "$new" 2>/dev/null

  if [ "$first" = 1 ]; then
    mv -f "$new" "$old"
    log "dosya butunlugu: ilk temel alindi ($(wc -l < "$old" | tr -d ' ') dosya)"
    return 0
  fi

  # DEGISTI / OLUSTU / SILINDI
  local path oldh newh msg
  while IFS=$'\t' read -r path newh; do
    oldh="$(awk -F'\t' -v p="$path" '$1 == p {print $2}' "$old" 2>/dev/null)"
    if [ -z "$oldh" ]; then
      msg="$(printf '%s\n' \
        "🚨 Izlenen dosya OLUSTU" \
        "Ne     : ${path}" \
        "Durum  : onceki tik'te YOKTU, simdi VAR" \
        "sha256 : $(printf '%s' "$newh" | cut -c1-12)…" \
        "Zaman  : $(date -Is)")"
      send "$msg"; record_event instant FILE-NEW watch - "$path"
      CNT_INSTANT=$((CNT_INSTANT + 1)); log "DOSYA OLUSTU: $path"
    elif [ "$oldh" != "$newh" ]; then
      msg="$(printf '%s\n' \
        "🚨 Izlenen dosya DEGISTI" \
        "Ne     : ${path}" \
        "Durum  : icerik degisti (icerik BILEREK mesaja konmaz)" \
        "sha256 : $(printf '%s' "$oldh" | cut -c1-12)… → $(printf '%s' "$newh" | cut -c1-12)…" \
        "Zaman  : $(date -Is)")"
      send "$msg"; record_event instant FILE-CHANGED watch - "$path"
      CNT_INSTANT=$((CNT_INSTANT + 1)); log "DOSYA DEGISTI: $path"
    fi
  done < "$new"

  while IFS=$'\t' read -r path oldh; do
    if ! awk -F'\t' -v p="$path" '$1 == p {found=1} END {exit !found}' "$new" 2>/dev/null; then
      msg="$(printf '%s\n' \
        "🚨 Izlenen dosya SILINDI" \
        "Ne     : ${path}" \
        "Durum  : onceki tik'te VARDI, simdi YOK" \
        "Zaman  : $(date -Is)")"
      send "$msg"; record_event instant FILE-DELETED watch - "$path"
      CNT_INSTANT=$((CNT_INSTANT + 1)); log "DOSYA SILINDI: $path"
    fi
  done < "$old"

  mv -f "$new" "$old"
}

# ══════════════════════════════════════════════════════════════════════════
# Heartbeat + günlük özet
# ══════════════════════════════════════════════════════════════════════════
# ══════════════════════════════════════════════════════════════════════════
# cc_admin onay istekleri — İKİNCİ, BAĞIMSIZ BİLDİRİM YOLU
# ══════════════════════════════════════════════════════════════════════════
# 2026-08-16'da yaşanan tavuk-yumurta: cc_admin'in Telegram kolu IPv6
# arızasıyla öldü; BLOCK kademesinin İKİNCİ jetonu yalnız o kanaldan gittiği
# için onay fiilen imkânsızlaştı — üstelik arızayı onaracak deploy da BLOCK'un
# arkasındaydı.
#
# Bu fonksiyon o kilidi açar: cc_admin bekleyen her onayı
# `/var/lib/cc-admin/approval_spool/` altına bırakır, buradan OKUNUR ve BU
# BOTUN kendi curl yoluyla iletilir. Ortak nokta yalnızca api.telegram.org'dur;
# Node fetch, cc_admin'in bot token'ı ve cc_admin süreci devre dışıdır.
#
# ── GÜRÜLTÜ KURALI ────────────────────────────────────────────────────────
# YALNIZCA `telegram_sent:false` olanlar gönderilir. Birincil yol çalışırken
# aynı onayı ikinci kez göndermek, bu sistemin var olma sebebine (bildirim
# yorgunluğu = refleks onay) aykırıdır. `true` olanlar sessizce silinir ve
# günlük heartbeat'te sayı olarak görünür.
#
# ── DOSYALARI SİLEN TARAF BURASIDIR ───────────────────────────────────────
# Bırakma kutusu root:ccadmin 0730'dur: cc_admin yazabilir, listeleyemez,
# silemez. Listeleme ve temizlik root'a (bu betiğe) aittir — ajanın kendi
# bıraktığı jetonu geri toplayamamasının sebebi budur.
#
# ── SÜRESİ DOLMUŞ İSTEK ───────────────────────────────────────────────────
# Onay penceresi 5 dakikadır, bu betik ise timer ile çalışır. Süresi geçmiş
# bir isteğin bağlantısı çalışmaz; bu yüzden "kaçırılmış onay" olarak, ama
# bağlantısız ve tek satır olarak bildirilir — owner bir isteği KAÇIRDIĞINI
# bilmeli, tıklanamaz bir bağlantıyla oyalanmamalı.
process_approval_spool() {
  [ -d "$APPROVAL_SPOOL" ] || return 0

  local f n=0 tier cmd url who exp_at ray ip client sent kind
  for f in "$APPROVAL_SPOOL"/*.json; do
    [ -e "$f" ] || continue
    n=$((n + 1))
    if [ "$n" -gt "$APPROVAL_SPOOL_MAX" ]; then
      warn "onay spool'unda $APPROVAL_SPOOL_MAX'ten fazla kayit — kalani bu tikta atlandi"
      break
    fi

    kind="$(json_str "$f" kind)"
    if [ "$kind" != "approval_request" ]; then
      warn "onay spool'unda taninmayan kayit: $(basename "$f")"; rm -f "$f"; continue
    fi

    sent="$(json_bool "$f" telegram_sent)"
    if [ "$sent" = "true" ]; then
      # Birincil yol çalıştı — tekrar gönderme, yalnızca say ve temizle.
      record_event approval-skip "approval-primary-ok" "cc-admin-spool" "" "$(json_str "$f" tier)"
      rm -f "$f"; continue
    fi

    tier="$(json_str "$f" tier)"
    cmd="$(json_str "$f" command_preview)"
    url="$(json_str "$f" url)"
    client="$(json_str_nested "$f" requester client_id)"
    ip="$(json_str_nested "$f" requester ip)"
    ray="$(json_str_nested "$f" requester ray)"
    exp_at="$(json_num "$f" expires_at)"
    who="${client:-?} · ${ray:-${ip:-kaynak yok}}"

    if [ -n "$exp_at" ] && [ "$((exp_at / 1000))" -lt "$NOW" ]; then
      # send_raw (send degil): basarisizsa kayit onay spool'unda KALIR ve
      # sonraki tikta yeniden denenir; send ayrica tik spool'una kopyalayip
      # ayni mesaji iki kez gonderirdi.
      if ! send_raw "$(printf '%s\n' \
        "⌛️ cc_admin onayi KACIRILDI (${tier})" \
        "$cmd" \
        "$who" \
        "cc_admin bu istegi kendi botundan iletemedi ve suresi doldu. Ajan ayni komutu tekrar denerse yeni bir tur baslar.")"; then
        warn "kacirilan onay bildirimi iletilemedi, sonraki tikta tekrar denenecek: $(basename "$f")"
        continue
      fi
      rm -f "$f"
      CNT_INSTANT=$((CNT_INSTANT + 1))
      record_event instant "approval-expired" "cc-admin-spool" "$ip" "$tier"
      log "ONAY KACIRILDI (suresi dolmus): $tier"
      continue
    fi

    # Mesaj biçimi cc_admin'inkiyle bilerek AYNI (kısa, dört satır) — owner
    # hangi bottan geldiğine bakmadan aynı şeyi okuyor olsun.
    if send_raw "$(printf '%s\n' \
        "${tier} cc_admin onay istiyor (ikincil kanal)" \
        "$cmd" \
        "$who" \
        "$url")"; then
      rm -f "$f"
      CNT_INSTANT=$((CNT_INSTANT + 1))
      record_event instant "approval-forwarded" "cc-admin-spool" "$ip" "$tier"
      log "ONAY ILETILDI (ikincil kanal): $tier"
    else
      warn "onay istegi iletilemedi, sonraki tikta tekrar denenecek: $(basename "$f")"
    fi
  done
}

# ── Bağımsız JSON alan okuyucuları (jq YOK) ──────────────────────────────
# Bu betiğin tek bağımlılığı coreutils + curl olmalı: onarım kanalının
# yardımcısı, onarılan sistemden daha az bağımlılık taşımalı. Kayıtlar
# `JSON.stringify` çıktısıdır (tek satır, boşluksuz), bu yüzden dar
# kalıplar yeterli ve güvenli.
json_str() {
  grep -o "\"$2\":\"[^\"]*\"" "$1" 2>/dev/null | head -1 | sed "s/^\"$2\":\"//; s/\"$//"
}
json_num() {
  grep -o "\"$2\":[0-9]\+" "$1" 2>/dev/null | head -1 | sed "s/^\"$2\"://"
}
json_bool() {
  grep -o "\"$2\":\(true\|false\)" "$1" 2>/dev/null | head -1 | sed "s/^\"$2\"://"
}
# `"requester":{"client_id":"…"}` — önce nesneyi kes, sonra alanı oku.
json_str_nested() {
  grep -o "\"$2\":{[^}]*}" "$1" 2>/dev/null | head -1 \
    | grep -o "\"$3\":\"[^\"]*\"" | head -1 | sed "s/^\"$3\":\"//; s/\"$//"
}

# Sessizlik belirsizdir: bot susuyorsa ya her şey yolundadır ya izleyici
# ölmüştür. Günde bir mesaj bu ikisini ayırır — sistemin en ucuz sigortası.
maybe_heartbeat() {
  local today hour last cutoff total n_inst n_buck top wd_timer wd_last wd_off
  local notify_fail notify_last approvals_fwd approvals_left srcs msg

  today="$(date +%F)"; hour="$(date +%-H)"
  last="$(cat "$STATE/last_heartbeat" 2>/dev/null || echo '')"
  [ "$last" = "$today" ] && return 0
  [ "$hour" -lt "$HEARTBEAT_HOUR" ] && return 0

  cutoff=$((NOW - 86400))
  total=0; n_inst=0; n_buck=0; n_rep=0; top=""
  if [ -f "$EVENTS" ]; then
    total="$(awk -F'\t' -v c="$cutoff" '$1 >= c' "$EVENTS" | wc -l | tr -d ' ')"
    n_inst="$(awk -F'\t' -v c="$cutoff" '$1 >= c && $2 == "instant"' "$EVENTS" | wc -l | tr -d ' ')"
    n_buck="$(awk -F'\t' -v c="$cutoff" '$1 >= c && $2 == "bucket"'  "$EVENTS" | wc -l | tr -d ' ')"
    n_rep="$(awk -F'\t' -v c="$cutoff" '$1 >= c && $2 == "instant-repeat"' "$EVENTS" | wc -l | tr -d ' ')"
    top="$(awk -F'\t' -v c="$cutoff" '$1 >= c {print $3}' "$EVENTS" | sort | uniq -c | sort -rn | head -5 \
           | awk '{printf "%s(%s) ", $2, $1}')"
  fi
  [ -z "$top" ] && top="(yok)"

  # Watchdog durumu — görev tanımı gereği bu mesaja katılır.
  wd_timer="$(systemctl is-active cc-admin-watchdog.timer 2>/dev/null || echo bilinmiyor)"
  wd_last="$(systemctl show cc-admin-watchdog.service -p ExecMainExitTimestamp --value 2>/dev/null)"
  [ -z "$wd_last" ] && wd_last="bilinmiyor"
  if [ -e /var/lib/cc-admin/WATCHDOG_OFF ]; then wd_off="VAR (watchdog devre disi!)"; else wd_off="yok"; fi

  # cc_admin owner'e ulaşabiliyor mu? (Bu botun curl yolu ondan bağımsız.)
  notify_fail="$(journalctl -t cc-admin-audit --since '24 hours ago' -o cat --no-pager 2>/dev/null \
                 | grep -c '"event":"notify_failed"' || true)"

  # SESSİZ BOZULMA: hata sayısı 0 olabilir çünkü hiç DENENMEMİŞ olabilir.
  # cc_admin'in kendi ölçtüğü "son başarılı gönderim" bunu ayırır — kanal
  # aylardır ölüyken de hata sayacı 0 görünürdü (bkz. cc-admin
  # src/notify/telegram.mjs::health).
  notify_last="$(curl -sS --max-time 5 http://127.0.0.1:8014/health 2>/dev/null \
                 | grep -o '"notify_last_success_at":"[^"]*"' | sed 's/.*:"//; s/"$//')"
  [ -z "$notify_last" ] && notify_last="bilinmiyor (uc okunamadi ya da hic gonderim yok)"

  # İkincil kanaldan iletilmiş onaylar — bu botun asıl "kurtarma" işi.
  approvals_fwd="$(awk -F'\t' -v c="$cutoff" '$1 >= c && $3 ~ /^approval-/' "$EVENTS" 2>/dev/null | wc -l | tr -d ' ')"
  approvals_left="$(find "$APPROVAL_SPOOL" -name '*.json' 2>/dev/null | wc -l | tr -d ' ')"

  srcs="$(printf '%s' "${SRC_OK# }" | wc -w | tr -d ' ')/$(printf '%s' "$SOURCES" | wc -w | tr -d ' ')"

  msg="$(printf '%s\n' \
    "✅ emergency-logs ayakta — ${today}" \
    "Son 24s: ${total} olay (${n_inst} aninda, ${n_rep} bastirilan tekrar, ${n_buck} esik girdisi)" \
    "En cok : ${top}" \
    "Watchdog: timer=${wd_timer}  son=${wd_last}  WATCHDOG_OFF=${wd_off}" \
    "Kaynak : ${srcs} okunabildi${SRC_FAIL:+  BASARISIZ:${SRC_FAIL}}" \
    "cc_admin bildirim hatasi (24s): ${notify_fail}  |  bekleyen spool: $(find "$STATE/spool" -name '*.txt' 2>/dev/null | wc -l | tr -d ' ')" \
    "cc_admin son basarili bildirim: ${notify_last}" \
    "Onay (24s): ${approvals_fwd} islendi  |  bekleyen onay istegi: ${approvals_left}")"

  if send "$msg"; then printf '%s\n' "$today" > "$STATE/last_heartbeat"; fi

  # Olay günlüğünü 48 saatte bir buda.
  if [ -f "$EVENTS" ]; then
    awk -F'\t' -v c=$((NOW - 172800)) '$1 >= c' "$EVENTS" > "$EVENTS.tmp" 2>/dev/null \
      && mv -f "$EVENTS.tmp" "$EVENTS"
  fi
}

# ══════════════════════════════════════════════════════════════════════════
main() {
  # TEST TUTAMAĞI: EL_FAKE_BATCH ayarlıysa kaynak toplama atlanır ve
  # kurallar o dizindeki hazır örnek satırlara uygulanır (bkz. bin/test.sh).
  # Üretimde ASLA ayarlanmaz; ayarlıysa günlüğe düşer.
  if [ -n "${EL_FAKE_BATCH:-}" ]; then
    BATCH="$EL_FAKE_BATCH"
    log "TEST MODU: kaynaklar okunmadi, ornek kume kullaniliyor ($BATCH)"
  else
    BATCH="$(mktemp -d /tmp/emergency-logs.XXXXXX)" || { warn "mktemp basarisiz"; exit 1; }
    trap 'rm -rf "$BATCH"' EXIT

    flush_spool

    # Onceki, yarida kesilmis bir tikin hazirlanmis ama KALICILASMAMIS
    # imleclerini at: o tikin satirlari degerlendirilmedi, asil imlec
    # onceki degerinde kaldi ve bu tik onlari yeniden okuyacak.
    rm -f "$STATE"/cursors/*.next "$STATE"/.chunk.* 2>/dev/null

    local key dl
    for key in $SOURCES; do
      collect_source "$key" > "$BATCH/$key" 2>/dev/null
    done

    while IFS= read -r dl; do [ -n "$dl" ] && log "$dl"; done <<< "$DEFERRED_LOGS"
    report_gaps
  fi

  process_rules "$RULES/instant.rules"   instant
  process_rules "$RULES/threshold.rules" threshold
  evaluate_buckets
  # Imleçler ANCAK burada ilerler: kurallar çalıştı, mesajlar gitti ya da
  # spool'a alındı. Bu satırdan önce tik ölürse hiçbir satır kaybolmaz.
  commit_cursors
  check_watched_files
  # Kural motorundan BAĞIMSIZ: bu bir log deseni değil, cc_admin'in doğrudan
  # bıraktığı bir istektir (bkz. process_approval_spool başlığı).
  process_approval_spool
  maybe_heartbeat

  log "tik tamam: aninda=$CNT_INSTANT bastirilan=$CNT_SUPPRESSED kova=$CNT_BUCKETED esik_uyarisi=$CNT_ALERTS kor_nokta=$CNT_GAPS kaynak_hata=${SRC_FAIL:-yok}"
}

# ── Kendini sınama ───────────────────────────────────────────────────────
# `sudo EMERGENCY_LOGS_SELFTEST=1 systemctl start emergency-logs.service`
# Token/chat_id doğru mu, curl Telegram'a ulaşabiliyor mu — tek mesajla
# doğrular. Hiçbir imleç ilerletmez, hiçbir kural işletmez.
if [ "${EMERGENCY_LOGS_SELFTEST:-0}" = "1" ]; then
  if [ -z "$BOT_TOKEN" ] || [ -z "$CHAT_ID" ]; then
    log "SELFTEST BASARISIZ: EMERGENCY_BOT_TOKEN/EMERGENCY_CHAT_ID bos."
    log "  → /etc/emergency-logs.env dosyasinda satir basindaki # kaldirildi mi?"
    exit 1
  fi
  if send_raw "$(printf '%s\n' \
      "🧪 emergency-logs kendini sinama" \
      "Durum  : bot token + chat_id CALISIYOR" \
      "Makine : $(hostname)" \
      "Zaman  : $(date -Is)" \
      "Not    : bu mesaji gorduyseniz kanal hazir. Simdi timer'i enable edin.")"; then
    log "SELFTEST OK — mesaj gonderildi"; exit 0
  else
    log "SELFTEST BASARISIZ: Telegram'a gonderilemedi (token/chat_id/ag?)"; exit 1
  fi
fi

# Üst üste binen çalıştırmaları engelle (imleç yarışını önler).
if [ "${EL_NO_LOCK:-0}" != "1" ]; then
  exec 9>"$STATE/.lock"
  flock -n 9 || { log "onceki calistirma hala suruyor — bu tik atlandi"; exit 0; }
fi

main "$@"
