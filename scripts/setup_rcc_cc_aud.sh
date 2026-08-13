#!/usr/bin/env bash
# RCC-CF-AUD-1: scripts/backend/.env içine REMOTE_CC_CF_AUD'u yazar.
#
# Ne zaman lazım: /remote-cc/* için Cloudflare Access'te AYRI bir Application
# oluşturduysan (yani /remote/*'ın kullandığı Application'dan farklı), o
# Application'ın kendi AUD tag'i var — bu script onu .env'e yazar.
#
# AUD tag'i nereden alınır (Cloudflare Zero Trust dashboard):
#   Access → Applications → agent.example.invalid/remote-cc/* Application'ı aç
#   → Overview sekmesi → "Application Audience (AUD) Tag"
#
# ÖNEMLİ — bu scripti KENDİ TERMİNALİNDE çalıştır (Claude Code sohbetine `!`
# ile yazma — interaktif `read` prompt'unu düzgün işlemeyebilir):
#   bash scripts/setup_rcc_cc_aud.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO_ROOT/scripts/backend/.env"
ENV_EXAMPLE="$REPO_ROOT/scripts/backend/.env.example"

if [ ! -f "$ENV_FILE" ]; then
  echo "HATA: $ENV_FILE bulunamadı. Önce RCC-USER-2 (setup_rcc_secrets.sh) çalıştırılmış olmalı." >&2
  exit 1
fi

BACKUP="${ENV_FILE}.bak.$(date +%s)"
cp "$ENV_FILE" "$BACKUP"
echo "→ Yedek alındı: $BACKUP"

upsert_env() {
  local key="$1" value="$2" tmp
  if grep -qE "^${key}=" "$ENV_FILE"; then
    tmp="$(mktemp)"
    awk -v k="$key" -v v="$value" 'BEGIN{FS=OFS="="} $1==k{$0=k"="v} {print}' "$ENV_FILE" > "$tmp"
    mv "$tmp" "$ENV_FILE"
  else
    printf '%s=%s\n' "$key" "$value" >> "$ENV_FILE"
  fi
}

echo ""
echo "=== RCC-CF-AUD-1: /remote-cc/* için ayrı Cloudflare Access Application AUD'u ==="
echo ""
read -r -p "REMOTE_CC_CF_AUD (Cloudflare dashboard'dan kopyaladığın AUD tag): " CC_AUD

if [ -z "$CC_AUD" ]; then
  echo "HATA: boş değer girildi, hiçbir şey yazılmadı." >&2
  exit 1
fi

upsert_env "REMOTE_CC_CF_AUD" "$CC_AUD"

echo ""
echo "=== Tamamlandı ==="
echo "REMOTE_CC_CF_AUD yazıldı: $CC_AUD"
echo ""
echo "Değişikliğin etkili olması için servisi yeniden başlat:"
echo "  sudo systemctl restart personal-agent.service"
