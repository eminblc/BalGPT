#!/usr/bin/env bash
# RCC-USER-2: scripts/backend/.env içine REMOTE_CC_* alanlarını yazar.
#
# ÖNEMLİ — bu scripti KENDİ TERMİNALİNDE çalıştır:
#   - Claude Code sohbetine `!` ile YAZMA (o mekanizma interaktif `read` prompt'larını
#     düzgün işlemeyebilir ve çıktısı sohbete geri yansır).
#   - Bu makinede doğrudan bir terminal aç (yerel ya da SSH) ve orada çalıştır:
#       bash scripts/setup_rcc_secrets.sh
#
# Girdiğin hiçbir gizli değer (CLIENT_SECRET, JWT_SECRET) ekrana basılmaz,
# dosyaya yazılmadan önce hiçbir yere loglanmaz/echo edilmez.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO_ROOT/scripts/backend/.env"
ENV_EXAMPLE="$REPO_ROOT/scripts/backend/.env.example"

if [ ! -f "$ENV_FILE" ]; then
  if [ -f "$ENV_EXAMPLE" ]; then
    cp "$ENV_EXAMPLE" "$ENV_FILE"
    echo "→ .env yoktu, .env.example'dan oluşturuldu: $ENV_FILE"
  else
    echo "HATA: ne $ENV_FILE ne $ENV_EXAMPLE bulunamadı." >&2
    exit 1
  fi
fi

BACKUP="${ENV_FILE}.bak.$(date +%s)"
cp "$ENV_FILE" "$BACKUP"
echo "→ Yedek alındı: $BACKUP"

upsert_env() {
  # $1=key $2=value — değeri asla stdout'a yazmadan dosyada yerinde günceller/ekler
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
echo "=== RCC-USER-2: 99-root .env kurulumu ==="
echo "Girdiğin gizli değerler ekrana basılmaz."
echo ""

read -r -p "REMOTE_CC_CLIENT_ID (örn. 'dev-machine', boş bırakırsan bu varsayılan kullanılır): " CLIENT_ID
CLIENT_ID="${CLIENT_ID:-dev-machine}"

echo ""
echo "REMOTE_CC_CLIENT_SECRET — dev makinesiyle paylaşacağın sabit sır."
read -r -p "  Kendi değerini mi gireceksin, yoksa otomatik rastgele mi üretilsin? [g=gir / O=otomatik]: " secret_choice
if [[ "$secret_choice" =~ ^[gG]$ ]]; then
  read -rs -p "  REMOTE_CC_CLIENT_SECRET (gizli, ekrana yazılmaz): " CLIENT_SECRET
  echo ""
else
  CLIENT_SECRET="$(openssl rand -hex 32)"
  echo "  → Otomatik üretildi (${#CLIENT_SECRET} karakter)."
fi

JWT_SECRET="$(openssl rand -hex 48)"
echo ""
echo "REMOTE_CC_JWT_SECRET → otomatik üretildi (${#JWT_SECRET} karakter, her zaman otomatik)."

echo ""
DEFAULT_SCOPES="chat,jobs:read,backlog:run,backlog:read,git:push,agents:read"
read -r -p "REMOTE_CC_ALLOWED_SCOPES (boş = hepsi: $DEFAULT_SCOPES): " SCOPES
SCOPES="${SCOPES:-$DEFAULT_SCOPES}"

upsert_env "REMOTE_CC_ENABLED" "true"
upsert_env "REMOTE_CC_CLIENT_ID" "$CLIENT_ID"
upsert_env "REMOTE_CC_CLIENT_SECRET" "$CLIENT_SECRET"
upsert_env "REMOTE_CC_JWT_SECRET" "$JWT_SECRET"
upsert_env "REMOTE_CC_ALLOWED_SCOPES" "$SCOPES"

echo ""
echo "=== Tamamlandı ==="
echo "Yazılan alanlar: REMOTE_CC_ENABLED=true, REMOTE_CC_CLIENT_ID, REMOTE_CC_CLIENT_SECRET,"
echo "                 REMOTE_CC_JWT_SECRET, REMOTE_CC_ALLOWED_SCOPES"
echo "REMOTE_CC_CLIENT_ID=$CLIENT_ID   (gizli değil — dev makinesine bunu birebir aktaracaksın)"
echo "REMOTE_CC_CLIENT_SECRET ve REMOTE_CC_JWT_SECRET bu ekrana YAZILMADI."
echo ""
echo "RCC-USER-3'e geçtiğinde dev makinesine REMOTE_CC_CLIENT_SECRET değerini aktarman gerekecek."
echo "O an bu terminalde (Claude'a değil) şu komutla kendi gözünle oku:"
echo "  grep '^REMOTE_CC_CLIENT_SECRET=' '$ENV_FILE'"
echo ""
echo "Değişikliklerin etkili olması için servisi yeniden başlat:"
echo "  sudo systemctl restart personal-agent.service"
