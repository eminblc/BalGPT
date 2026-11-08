#!/usr/bin/env bash
# Executor boşalana dek bekler (geliştirici konsolunun "Executor boşalınca koş" seçeneğinin ilk adımı).
#
#   scripts/ops/wait-executor-idle.sh [--timeout-min 480] [--every-sec 60] (--host <ssh adı> --clone <klon> | --local)
#   Ortam karşılıkları: OPS_HOST, OPS_CLONE (executor-state.sh'a geçer).
#
# Her `--every-sec` saniyede `executor-state.sh` sorar; `idle` görünce 0 ile çıkar. Süre dolarsa 3 ile çıkar (sonraki
# adım koşmaz). `unknown` meşgul sayılır (ağ kopukken iş başlamaz). Bekleme süresince Mac uyumasın diye kendi ömrü
# boyunca `caffeinate` tutar (macOS'ta). Çıkış: 0 boşaldı · 3 süre doldu · 64 kullanım hatası.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/ops/lib/ops-args.sh
. "$HERE/lib/ops-args.sh"

TIMEOUT_MIN=480
EVERY=60
STATE_ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --timeout-min) ops_need_value "$@"; TIMEOUT_MIN="$2"; shift 2 ;;
    --every-sec) ops_need_value "$@"; EVERY="$2"; shift 2 ;;
    --host | --clone) ops_need_value "$@"; STATE_ARGS+=("$1" "$2"); shift 2 ;;
    --local) STATE_ARGS+=(--local); shift ;;
    *) ops_usage_error "bilinmeyen seçenek: $1" ;;
  esac
done
[[ "$TIMEOUT_MIN" =~ ^[0-9]+$ && "$EVERY" =~ ^[1-9][0-9]*$ ]] || ops_usage_error "--timeout-min ve --every-sec tam sayı olmalı"
# Sunucu verilmediyse (ne argüman ne ortam) baştan söyle — her turda "unknown" beklemesin.
if [[ ${#STATE_ARGS[@]} -eq 0 ]]; then
  ops_check_host "${OPS_HOST:-}"
  ops_check_clone "${OPS_CLONE:-}"
fi

command -v caffeinate >/dev/null && { caffeinate -ims -w $$ & }
deadline=$(( $(date +%s) + TIMEOUT_MIN * 60 ))
last=""
while :; do
  state="$("$HERE/executor-state.sh" "${STATE_ARGS[@]}" --projects)"
  if [[ "$state" == idle ]]; then echo "✓ executor boşta — sonraki adıma geçiliyor"; exit 0; fi
  [[ "$state" != "$last" ]] && echo "⏳ $(date +%H:%M) executor: $state — bekleniyor (her ${EVERY} sn)"
  last="$state"
  if (( $(date +%s) >= deadline )); then echo "✗ ${TIMEOUT_MIN} dk içinde executor boşalmadı; iş koşmadı"; exit 3; fi
  sleep "$EVERY"
done
