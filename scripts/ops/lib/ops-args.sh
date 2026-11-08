# shellcheck shell=bash
# scripts/ops/* betiklerinin ortak argüman denetimi. Sunucu adı, klon ve dal betiğe argümanla ya da ortamla gelir —
# hiçbiri betikte sabit yazılmaz. Değerler ssh komut satırına girdiği için dar karakter kümesiyle sınanır; geçmeyen değer
# kullanım hatasıdır (çıkış 64). Kaynak olarak okunur (`. lib/ops-args.sh`), tek başına koşmaz.

ops_usage_error() {
  printf '✗ %s\n' "$*" >&2
  exit 64
}

# `--anahtar <değer>` biçiminde değer verilmiş mi (çağıran "$@"yi verir).
ops_need_value() {
  [[ $# -ge 2 && -n "${2:-}" && "${2:0:1}" != "-" ]] || ops_usage_error "$1 bir değer ister"
}

# ssh adı: harf/rakamla başlar, yalnız harf, rakam ve . _ @ - (seçenek gibi okunamaz).
ops_check_host() {
  [[ -n "${1:-}" ]] || ops_usage_error "sunucu verilmedi (--host <ssh adı> ya da OPS_HOST)"
  [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._@-]*$ ]] || ops_usage_error "sunucu adı geçersiz: $1"
}

# Sunucudaki klon: mutlak ya da ev dizinine göre göreli (`~/` öneki kabul edilir); yalnız güvenli yol karakterleri.
ops_check_clone() {
  [[ -n "${1:-}" ]] || ops_usage_error "sunucu klonu verilmedi (--clone <yol> ya da OPS_CLONE)"
  [[ "$1" =~ ^[A-Za-z0-9._/~-]+$ && "$1" != -* ]] || ops_usage_error "sunucu klonu geçersiz: $1"
}

# Dal / uzak adı.
ops_check_ref() {
  [[ "${2:-}" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ ]] || ops_usage_error "$1 geçersiz: ${2:-}"
}

# Uzak kabukta kullanılacak klon yolu: `~/x` → `x` (ssh ev dizininde açılır; tırnaklı `~` genişlemez).
ops_remote_path() {
  case "$1" in
    "~/"*) printf '%s' "${1#\~/}" ;;
    "~") printf '.' ;;
    *) printf '%s' "$1" ;;
  esac
}
