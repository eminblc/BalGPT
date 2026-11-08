#!/usr/bin/env bash
# Kalite kapıları — CLAUDE.md "Syntax Check and Tests (Same as CI)" komutları tek giriş noktasında (geliştirici konsolunun
# "Kalite kapıları" kartı; konsol profil eylemine yorumlayıcı seçeneği veremediği için komutlar burada).
#
#   scripts/ops/quality-gate.sh pytest       # cd scripts && backend/venv/bin/python -m pytest tests/
#   scripts/ops/quality-gate.sh bats         # bats tests/install/ tests/ops/
#   scripts/ops/quality-gate.sh node-check   # node --check scripts/claude-code-bridge/server.js
#
# Klonun kökünde koşar (betiğin yerinden bulunur). Çıkış: denetimin kendi kodu · 3 araç yok (venv, bats, node) ·
# 64 kullanım hatası.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

missing() {
  echo "✗ $1 bulunamadı — $2"
  exit 3
}

case "${1:-}" in
  pytest)
    [[ -x "$ROOT/scripts/backend/venv/bin/python" ]] || missing "scripts/backend/venv/bin/python" "sanal ortamı kur (install.sh ya da docs/deployment)"
    cd "$ROOT/scripts" && exec backend/venv/bin/python -m pytest tests/ -q -p no:cacheprovider
    ;;
  bats)
    command -v bats >/dev/null || missing "bats" "kur (brew install bats-core / apt install bats)"
    cd "$ROOT" && exec bats tests/install/ tests/ops/
    ;;
  node-check)
    command -v node >/dev/null || missing "node" "Node.js kur"
    cd "$ROOT" && exec node --check scripts/claude-code-bridge/server.js
    ;;
  *)
    echo "kullanım: scripts/ops/quality-gate.sh pytest|bats|node-check" >&2
    exit 64
    ;;
esac
