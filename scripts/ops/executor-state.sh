#!/usr/bin/env bash
# Backlog executor'ın durumu: `busy`, `idle` ya da `unknown` yazar (çıkış kodu kullanım hatası dışında her zaman 0).
#
#   scripts/ops/executor-state.sh --host <ssh adı> --clone <sunucu klonu> [--projects]   # Mac'ten, ssh ile salt okur
#   scripts/ops/executor-state.sh --local [--projects]                                   # executor'ın makinesinde
#   Ortam karşılıkları: OPS_HOST, OPS_CLONE (argüman ortamı ezer); OPS_DATA_DIR verilirse klonun data/ dizini yerine o.
#
# Kaynak executor'ın KENDİ ilerleme dosyalarıdır (`<klon>/data/backlog_progress_<proje>.json`) — rcc kapısına bağlı
# değildir. Kural: herhangi bir projede koşu (`status: running`) ya da sıradaki koşuyu bekleyen zincir
# (`chain.status: running`) meşguldür; tek executor bütün projelere hizmet ettiği için biri meşgulse executor meşguldür.
# Okunamayan durum `unknown`dur; çağıran onu meşgul sayar. `--projects`: meşgulse projeleri de yazar ("busy a b").
# Çıkış: 0 (durum yazıldı) · 64 kullanım hatası.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/ops/lib/ops-args.sh
. "$HERE/lib/ops-args.sh"

HOST="${OPS_HOST:-}"
CLONE="${OPS_CLONE:-}"
LOCAL=0
PROJECTS=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) ops_need_value "$@"; HOST="$2"; shift 2 ;;
    --clone) ops_need_value "$@"; CLONE="$2"; shift 2 ;;
    --local) LOCAL=1; shift ;;
    --projects) PROJECTS=1; shift ;;
    *) ops_usage_error "bilinmeyen seçenek: $1" ;;
  esac
done

PROBE='import glob, json
busy = []
for f in sorted(glob.glob("backlog_progress_*.json")):
    d = json.load(open(f))
    if d.get("status") == "running" or (d.get("chain") or {}).get("status") == "running":
        busy.append(f[len("backlog_progress_"):-5])
print("busy " + " ".join(busy) if busy else "idle")'

if [[ $LOCAL -eq 1 ]]; then
  DATA="${OPS_DATA_DIR:-$HERE/../../data}"
  out="$(cd "$DATA" 2>/dev/null && python3 -c "$PROBE" 2>/dev/null)" || out=""
else
  ops_check_host "$HOST"
  ops_check_clone "$CLONE"
  DATA="${OPS_DATA_DIR:-$(ops_remote_path "$CLONE")/data}"
  out="$(printf '%s\n' "$PROBE" | ssh -o ConnectTimeout=15 -o BatchMode=yes -- "$HOST" "cd $(printf '%q' "$DATA") && python3 -" 2>/dev/null)" || out=""
fi
case "$out" in
  busy*) [[ $PROJECTS -eq 1 ]] && echo "$out" || echo busy ;;
  idle) echo idle ;;
  *) echo unknown ;;
esac
