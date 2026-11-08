#!/usr/bin/env bash
# Arka ucu (ve istenirse Bridge'i) yeniden başlatır — SUNUCUDA, klonun kökünden koşar (geliştirici konsolunun 99-root
# profilindeki "Arka ucu yeniden başlat" ssh ile çağırır; `update-from-mac.sh` ileri sarmadan sonra aynı betiği çağırır).
#
#   scripts/ops/restart-backend.sh [--with-bridge]
#   Ortam: OPS_BACKEND_UNIT (vars. personal-agent.service) · OPS_BRIDGE_UNIT (vars. personal-agent-bridge.service)
#
# Executor koşarken (ya da durumu okunamazken) yeniden BAŞLATMAZ: tek executor bütün projelere hizmet eder, arka ucun
# yeniden başlaması koşan maddeyi öldürür. Yeniden başlatma `sudo -n` ister (parolasız izin yoksa düşer, parola sormaz).
# Arka uç "Application startup complete" yazana dek beklenir. Not: arka uç yeniden başlayınca uzak kanal kapısı
# sıfırlanır — sahibi kapıyı yeniden açar.
# Çıkış: 0 ayakta · 2 executor meşgul / okunamadı (yeniden başlatılmadı) · 7 servis ayağa kalkmadı · 64 kullanım hatası.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/ops/lib/ops-args.sh
. "$HERE/lib/ops-args.sh"

BACKEND_UNIT="${OPS_BACKEND_UNIT:-personal-agent.service}"
BRIDGE_UNIT="${OPS_BRIDGE_UNIT:-personal-agent-bridge.service}"
WITH_BRIDGE=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --with-bridge) WITH_BRIDGE=1; shift ;;
    *) ops_usage_error "bilinmeyen seçenek: $1" ;;
  esac
done
for unit in "$BACKEND_UNIT" "$BRIDGE_UNIT"; do
  [[ "$unit" =~ ^[A-Za-z0-9][A-Za-z0-9@._-]*\.service$ ]] || ops_usage_error "systemd birimi geçersiz: $unit"
done

state="$("$HERE/executor-state.sh" --local --projects)"
if [[ "$state" != idle ]]; then
  echo "⏸ executor: $state — arka uç yeniden BAŞLATILMADI (koşan maddeyi öldürürdü). Boşalınca yeniden çağır."
  exit 2
fi

if [[ $WITH_BRIDGE -eq 1 ]]; then
  echo "→ $BRIDGE_UNIT yeniden başlatılıyor…"
  sudo -n /usr/bin/systemctl restart "$BRIDGE_UNIT" && sleep 4 && systemctl is-active --quiet "$BRIDGE_UNIT" \
    || { echo "✗ Bridge ayağa kalkmadı — journalctl -u $BRIDGE_UNIT -n 50"; exit 7; }
fi
echo "→ $BACKEND_UNIT yeniden başlatılıyor…"
if sudo -n /usr/bin/systemctl restart "$BACKEND_UNIT" && sleep 8 && systemctl is-active --quiet "$BACKEND_UNIT" \
  && journalctl -u "$BACKEND_UNIT" --since "-1 min" --no-pager | grep -q "Application startup complete"; then
  echo "✓ arka uç yeni kodla ayakta. Not: uzak kanalın kapısı sıfırlandı — rcc 503 verirse sahibi kapıyı yeniden açar."
else
  echo "✗ servis ayağa kalkmadı — journalctl -u $BACKEND_UNIT -n 50"
  exit 7
fi
