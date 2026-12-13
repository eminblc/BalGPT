#!/usr/bin/env bash
# 99-root'u Mac'ten güncelle — bu klonun ana dalını sunucuya alır, sunucuda sınar, ileri sarar, sunucunun `origin`ine
# (özel Gitea) gönderir ve executor boştaysa arka ucu (Bridge dosyaları değiştiyse Bridge'i de) yeniden başlatır.
# Çağıran: geliştirici konsolunun 99-root profilindeki "99-root'u güncelle" ve "Yalnız gönder (yeniden başlatma)"
# eylemleri (yerel kanal — ssh'ı betik kendisi yapar) ya da uçbirim. Sunucu, klon ve dal betikte SABİT DEĞİLDİR.
#
#   scripts/ops/update-from-mac.sh --host <ssh adı> --clone <sunucu klonu> --deny-pattern <desen>
#                                  [--branch main] [--remote server] [--no-restart]
#   Ortam karşılıkları: OPS_HOST, OPS_CLONE, OPS_DENY_PATTERN, OPS_BRANCH, OPS_REMOTE (argüman ortamı ezer).
#
#   --clone         sunucudaki klon: mutlak yol ya da sunucu ev dizinine göre göreli (`~/` kabul edilir)
#   --remote        bu klonda sunucu klonunu gösteren uzak (vars. `server`)
#   --deny-pattern  farkta GEÇMEMESİ gereken özel adların büyük/küçük harfe duyarsız ERE deseni — ZORUNLU: verilmezse
#                   hiçbir şey gönderilmez (depo kamuya açık bir aynaya da gider; özel ad oraya sızmamalı)
#   --no-restart    yalnız gönder + sına; servis eski kodla sürer
#
# Sınama: sunucuda iki geçici çalışma ağacı (bugünkü ana dal ve gelen) aynı venv ile tam pytest koşar; YENİ başarısız
# test varsa durur (sunucunun ortamına özgü eski başarısızlar engel değildir). Yeniden başlatma sunucudaki
# `scripts/ops/restart-backend.sh`tedir (executor koşarken başlatmaz).
# Çıkış: 0 tamam · 2 executor meşgul (gönderildi ama yeniden başlatılmadı) · 3 Mac klonu kirli/ayrışmış ·
# 4 yeni başarısız test ya da sınama kurulamadı · 6 özel ad sızıntısı ya da desen verilmedi · 7 servis ayağa kalkmadı ·
# 64 kullanım hatası.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
# shellcheck source=scripts/ops/lib/ops-args.sh
. "$HERE/lib/ops-args.sh"

HOST="${OPS_HOST:-}"
CLONE="${OPS_CLONE:-}"
DENY="${OPS_DENY_PATTERN:-}"
BRANCH="${OPS_BRANCH:-main}"
REMOTE="${OPS_REMOTE:-server}"
RESTART=1
while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) ops_need_value "$@"; HOST="$2"; shift 2 ;;
    --clone) ops_need_value "$@"; CLONE="$2"; shift 2 ;;
    --deny-pattern) ops_need_value "$@"; DENY="$2"; shift 2 ;;
    --branch) ops_need_value "$@"; BRANCH="$2"; shift 2 ;;
    --remote) ops_need_value "$@"; REMOTE="$2"; shift 2 ;;
    --no-restart) RESTART=0; shift ;;
    *) ops_usage_error "bilinmeyen seçenek: $1" ;;
  esac
done
ops_check_host "$HOST"
ops_check_clone "$CLONE"
ops_check_ref "dal" "$BRANCH"
ops_check_ref "uzak" "$REMOTE"
say() { printf '%s\n' "$*"; }

# Özel ad deseni zorunlu ve derlenebilir olmalı (grep: 0 eşleşti · 1 eşleşmedi · 2 desen bozuk).
[[ -n "$DENY" ]] || { say "✗ özel ad deseni verilmedi (--deny-pattern ya da OPS_DENY_PATTERN) — gönderilmedi"; exit 6; }
rc=0; printf '' | grep -qiE -- "$DENY" || rc=$?
[[ $rc -le 1 ]] || { say "✗ özel ad deseni geçersiz (grep -E) — gönderilmedi"; exit 6; }

RCLONE="$(ops_remote_path "$CLONE")"
q() { printf '%q' "$1"; }

[[ "$(git -C "$ROOT" branch --show-current)" == "$BRANCH" ]] || { say "✗ Mac klonu $BRANCH dalında değil"; exit 3; }
[[ -z "$(git -C "$ROOT" status --porcelain)" ]] || { say "✗ Mac klonunda commit'lenmemiş değişiklik var"; exit 3; }
git -C "$ROOT" fetch -q "$REMOTE" "$BRANCH"
git -C "$ROOT" merge-base --is-ancestor "$REMOTE/$BRANCH" "$BRANCH" || { say "✗ sunucudaki $BRANCH dalında Mac'te olmayan commit var — önce Mac'e al"; exit 3; }
ahead="$(git -C "$ROOT" rev-list --count "$REMOTE/$BRANCH..$BRANCH")"
# Bridge (Node) dosyaları değiştiyse o servis de yeniden başlar (süreç grubu öldürme düzeltmeleri Bridge'tedir).
bridge_changed=0
# `grep -q` YOK: erken çıkan grep `pipefail` altında git'i SIGPIPE'la düşürür ve boru "eşleşmedi" sayılır.
git -C "$ROOT" diff --name-only "$REMOTE/$BRANCH..$BRANCH" | grep '^scripts/claude-code-bridge/' > /dev/null && bridge_changed=1

if [[ "$ahead" -gt 0 ]]; then
  say "→ $ahead commit gönderilecek: $(git -C "$ROOT" log --format=%s -1)"
  # Yalnız EKLENEN satırlar ve giden commit mesajları sızıntıdır; silinen satır (ad temizliği) adı geri getirmez.
  if git -C "$ROOT" diff --no-color "$REMOTE/$BRANCH..$BRANCH" | grep -E '^\+' | grep -vE '^\+\+\+ ' \
      | grep -iE -- "$DENY" > /dev/null \
    || git -C "$ROOT" log --format=%B "$REMOTE/$BRANCH..$BRANCH" | grep -iE -- "$DENY" > /dev/null; then
    say "✗ farkta ya da commit mesajında özel proje adı var — gönderilmedi"; exit 6
  fi
  git -C "$ROOT" push -q "$REMOTE" "$BRANCH:refs/heads/mac-update" 2>&1 | grep -v '^remote:' || true
  say "→ sunucuda sınanıyor (bugünkü $BRANCH ile karşılaştırmalı tam pytest)…"
  # Uzak betik tırnaklı heredoc'tur (Mac'te hiçbir şey genişlemez); klon ve dal konumsal argümanla, tırnaklanarak gider.
  if ! ssh -o BatchMode=yes -- "$HOST" "bash -s -- $(q "$RCLONE") $(q "$BRANCH")" <<'REMOTE_EOF'
set -uo pipefail
cd "$1" || { echo "  sunucu klonu yok: $1"; exit 4; }
BRANCH="$2"
PY=$PWD/scripts/backend/venv/bin/python
T=$(mktemp -d)
fails() { git worktree add -q --detach "$T/$1" "$2" || { echo "SINAMA-KURULAMADI"; return; }; (cd "$T/$1/scripts" && $PY -m pytest -q -p no:cacheprovider 2>&1 | grep '^FAILED' | sed 's/ - .*//' | sort); git worktree remove --force "$T/$1"; }
fails base "$BRANCH" > "$T/base.txt"
fails new mac-update > "$T/new.txt"
if grep -q SINAMA-KURULAMADI "$T/base.txt" "$T/new.txt"; then echo "  sınama ağacı kurulamadı"; rm -rf "$T"; git branch -q -D mac-update; exit 4; fi
new=$(comm -13 "$T/base.txt" "$T/new.txt")
echo "  bugünkü $BRANCH: $(wc -l < "$T/base.txt") başarısız · gelen: $(wc -l < "$T/new.txt") başarısız"
rm -rf "$T"
if [ -n "$new" ]; then echo "  YENİ başarısız testler:"; echo "$new" | sed 's/^/    /'; git branch -q -D mac-update; exit 4; fi
git merge -q --ff-only mac-update && git branch -q -D mac-update && git push -q origin "$BRANCH" 2>&1 | grep -v '^remote:'
echo "  ✓ $BRANCH ileri sarıldı, origin'e gönderildi: $(git rev-parse --short HEAD) · origin $(git ls-remote origin "refs/heads/$BRANCH" | cut -c1-7)"
REMOTE_EOF
  then say "✗ sınama ya da gönderim düştü — sunucuda $BRANCH değişmedi"; exit 4; fi
else
  say "✓ sunucudaki klon zaten Mac'teki $BRANCH'de ($(git -C "$ROOT" rev-parse --short HEAD))"
fi

[[ $RESTART -eq 1 ]] || { say "ℹ --no-restart: arka uç eski kodla sürüyor"; exit 0; }
state="$("$HERE/executor-state.sh" --host "$HOST" --clone "$CLONE" --projects)"
if [[ "$state" != idle ]]; then
  say "⏸ executor: $state — arka uç yeniden BAŞLATILMADI (koşan maddeyi öldürürdü). Boşalınca yeniden çağır."; exit 2
fi
restart_args=""
[[ $bridge_changed -eq 1 ]] && restart_args=" --with-bridge"
# Yeniden başlatma sunucudaki betikte: executor'ı orada bir kez daha sorar, servisleri bekler.
ssh -o BatchMode=yes -- "$HOST" "cd $(q "$RCLONE") && bash scripts/ops/restart-backend.sh$restart_args"
