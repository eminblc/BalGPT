#!/usr/bin/env bash
# git-push-lock.sh — bir depoya push'u geçici olarak kapat/aç (PUSHLOCK-1).
#
# Kullanım:
#   scripts/git-push-lock.sh status            # durumu göster
#   scripts/git-push-lock.sh lock [gerekçe]    # kilitle
#   scripts/git-push-lock.sh unlock            # KİLİDİ AÇ (tek adım)
#
# Bu betik SADECE push yolunu kapatır/açar. Commit, geçmiş, remote tanımı ve
# fetch/pull'a DOKUNMAZ — veri kaybı riski yoktur.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

COMMON_DIR="$(git rev-parse --git-common-dir)"
case "$COMMON_DIR" in
  /*) ;;
  *)  COMMON_DIR="$REPO_ROOT/$COMMON_DIR" ;;
esac

LOCK_FILE="$COMMON_DIR/push-lock"
SAVED_URL_FILE="$COMMON_DIR/push-lock.orig-pushurl"   # kilit öncesi pushurl yedeği
HOOK_FILE="$COMMON_DIR/hooks/pre-push"
HOOK_TEMPLATE="$REPO_ROOT/scripts/git-hooks/pre-push"
REMOTE="${PUSH_LOCK_REMOTE:-origin}"

# Push URL'i olarak konan, kendini açıklayan geçersiz değer. Git remote'a
# pre-push hook'undan ÖNCE bağlandığı için pratikte `git push` çıktısında
# görünen metin BUDUR — bu yüzden tek başına anlaşılır olmak zorunda.
# İki kural: (1) iki nokta üst üste YOK — git `host:path` (scp) sanıp kafa
# karıştırıcı bir ssh hatası verirdi; (2) ASCII — terminal kodlamasına takılmasın.
BLOCKED_URL="PUSH KILITLI - repo public - acmak icin scripts/git-push-lock.sh unlock"

usage() { sed -n '2,14p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

# ── status ────────────────────────────────────────────────────────────────
cmd_status() {
  if [ -f "$LOCK_FILE" ]; then
    echo "🔒 KİLİTLİ — push kapalı"
  else
    echo "🔓 AÇIK — push serbest"
  fi
  echo "  kilit dosyası : $LOCK_FILE"
  echo "  pre-push hook : $([ -x "$HOOK_FILE" ] && echo 'kurulu' || echo 'YOK')"
  echo "  fetch url     : $(git remote get-url "$REMOTE" 2>/dev/null || echo '-')"
  echo "  push  url     : $(git remote get-url --push "$REMOTE" 2>/dev/null || echo '-')"
  if [ -f "$LOCK_FILE" ]; then
    echo "  ── gerekçe ──"
    sed 's/^/  /' "$LOCK_FILE"
    echo
    echo "  Açmak için: scripts/git-push-lock.sh unlock"
  fi
}

# ── lock ──────────────────────────────────────────────────────────────────
cmd_lock() {
  local reason="${1:-Push, owner kararıyla geçici olarak kapatıldı.}"

  # 1) Kilit dosyası — tek doğruluk kaynağı (hook + backend ikisi de bunu okur).
  #    İçeriği SADECE gerekçedir: başlık/unlock satırı gibi çerçeveyi her
  #    gösterim katmanı kendisi ekler (hook ve git_push_lock.describe()).
  #    Aksi halde aynı metin iki kez basılırdı.
  printf '%s\n' "$reason" > "$LOCK_FILE"

  # 2) pre-push hook — elle `git push` yolunu kapatır
  mkdir -p "$(dirname "$HOOK_FILE")"
  cp "$HOOK_TEMPLATE" "$HOOK_FILE"
  chmod +x "$HOOK_FILE"

  # 3) Ek kemer: push URL'ini geçersiz kıl (`--no-verify` hook'u atlarsa da tutar).
  #    Fetch URL'ine DOKUNULMAZ → fetch/pull çalışmaya devam eder.
  if [ ! -f "$SAVED_URL_FILE" ]; then
    if git config --get "remote.$REMOTE.pushurl" > "$SAVED_URL_FILE" 2>/dev/null; then
      : # ayrı bir pushurl vardı; kilit açılınca aynen geri yazılır
    else
      # pushurl tanımlı değildi → unlock'ta config'ten tamamen silinmeli
      : > "$SAVED_URL_FILE"
    fi
  fi
  git remote set-url --push "$REMOTE" "$BLOCKED_URL"

  echo "🔒 Push kilitlendi."
  cmd_status
}

# ── unlock ────────────────────────────────────────────────────────────────
cmd_unlock() {
  rm -f "$LOCK_FILE"

  # Push URL'ini kilit ÖNCESİ haline döndür
  if [ -f "$SAVED_URL_FILE" ]; then
    local saved
    saved="$(cat "$SAVED_URL_FILE")"
    if [ -n "$saved" ]; then
      git remote set-url --push "$REMOTE" "$saved"
    else
      git config --unset "remote.$REMOTE.pushurl" 2>/dev/null || true
    fi
    rm -f "$SAVED_URL_FILE"
  elif [ "$(git remote get-url --push "$REMOTE" 2>/dev/null || true)" = "$BLOCKED_URL" ]; then
    # Yedek kaybolmuş ama URL hâlâ bizim placeholder'ımız → güvenle temizle
    git config --unset "remote.$REMOTE.pushurl" 2>/dev/null || true
  fi

  # Hook dosyası kalabilir: kilit dosyası yokken hiçbir şey yapmaz (exit 0).
  echo "🔓 Push kilidi kaldırıldı."
  cmd_status
}

case "${1:-status}" in
  status) cmd_status ;;
  lock)   shift; cmd_lock "${*:-}" ;;
  unlock) cmd_unlock ;;
  -h|--help|help) usage ;;
  *) echo "Bilinmeyen komut: $1" >&2; usage >&2; exit 2 ;;
esac
