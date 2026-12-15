#!/usr/bin/env bash
# Yalnız sistem sahibi kendi terminalinde çalıştırır. Paket sudo ile başlatılmaz.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ $EUID != 0 && $(id -un) == owner ]] || { echo "Sunucudaki owner hesabında çalıştır."; exit 1; }
advisor=/opt/cc-advisor
managed=/opt/cc-admin-managed
account=ccadvisor
home=/var/lib/ccadvisor
units=/etc/systemd/system
entry=$units/cc-admin.service.d/95-managed.conf
socket=cc-admin-codex.socket
worker=cc-admin-codex@.service
run_as_advisor() {
  sudo -H -u "$account" -- /usr/bin/env -i HOME="$home" PATH=/usr/bin:/bin LANG=C.UTF-8 CODEX_HOME="$home/.codex" "$@"
}
check_account() {
  [[ $(id -u "$account") != 0 && $(id -Gn "$account") == "$account" ]]
  [[ $(getent passwd "$account" | cut -d: -f6,7) == "$home:/usr/sbin/nologin" ]]
  [[ $(sudo stat -c '%U:%G:%a' "$home") == "$account:$account:700" ]]
  # CLI, açıkça verilen CODEX_HOME dizinini ilk çağrıdan önce bekler.
  # Yalnız işçi hesabı kendi dizinini oluşturur. Mevcut kimliklere dokunma.
  (cd / && run_as_advisor /usr/bin/python3 -I -c '
import os, stat
path = os.environ["CODEX_HOME"]
try:
    os.mkdir(path, 0o700)
except FileExistsError:
    pass
info = os.lstat(path)
if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
    raise SystemExit("CODEX_HOME dizin, sahiplik veya izin kontrolü başarısız")
')
}
prepare() {
  command -v npm >/dev/null
  command -v rsync >/dev/null
  sudo -v
  for p in "$advisor" "$managed" "$units/$socket" "$units/$worker" "$entry"; do
    if sudo test -e "$p" || sudo test -L "$p"; then echo "Mevcut kuruluma dokunulmadı · $p"; exit 1; fi
  done
  if ! id "$account" >/dev/null 2>&1; then
    if sudo test -e "$home" || sudo test -L "$home"; then exit 1; fi
    sudo useradd --system --user-group --no-create-home --home-dir "$home" --shell /usr/sbin/nologin "$account"
    sudo install -d -m 0700 -o "$account" -g "$account" "$home"
  fi
  check_account
  # Paket betikleri root olarak çalıştırılmaz. Kaynak dizin yalnız kurulum sahibine açık.
  local stage
  stage=$(mktemp -d "$HOME/.cc-advisor-build.XXXXXXXX")
  (umask 022; npm install --global --prefix "$stage" --no-audit --no-fund \
    @openai/codex@0.177.4 @anthropic-ai/claude-code@2.1.296)
  "$stage/bin/codex" --version
  "$stage/bin/claude" --version
  sudo install -d -m 0755 -o root -g root "$advisor"
  sudo rsync -a --safe-links --chown=root:root --chmod=go-w,go+rX "$stage/" "$advisor/"
  sudo install -m 0644 -o root -g root deploy/worker.mjs "$advisor/worker.mjs"
  sudo chmod 0755 "$advisor"
  (cd / && run_as_advisor "$advisor/bin/codex" --version && run_as_advisor "$advisor/bin/claude" --version)
  sudo install -d -o root -g ccadmin -m 0750 "$managed"
  sudo rsync -a --chown=root:ccadmin --chmod=D750,F640 src/ "$managed/src/"
  sudo install -m 0644 "deploy/$socket" "deploy/$worker" "$units/"
  sudo systemd-analyze verify "$units/$socket" "$units/$worker"
  sudo systemctl daemon-reload
  echo "Bağımsız işçi hazır. Henüz yönetim servisi değişmedi."
}
executor_state() {
  /home/user/projects/workspace/99-root/scripts/ops/executor-state.sh --local
}
wait_for_executor() {
  local state
  while true; do
    state=$(executor_state) || state=unknown
    case "$state" in
      idle) return 0 ;;
      busy) echo "Executor çalışıyor. 30 saniye sonra tekrar bakılacak. Beklemeyi Ctrl+C ile bırakabilirsin."; sleep 30 ;;
      *) echo "Executor durumu okunamadı. Geçiş durdu."; return 1 ;;
    esac
  done
}
idle() {
  local state
  state=$(executor_state) || state=unknown
  [[ "$state" == idle ]] || { echo "Executor boşta doğrulanamadı ($state). Geçiş durdu."; return 1; }
  sudo test -f /var/lib/cc-admin/DISABLED || { echo "Yönetim kapısının kapalı olduğu doğrulanamadı."; return 1; }
  /usr/bin/python3 -I deploy/managed_check.py
}
restore() {
  sudo cmp -s deploy/managed.conf "$entry" || { echo "Servis ayarı değişmiş, geri dönüş durdu."; return 1; }
  sudo mv "$entry" "$managed/inactive.conf"
  sudo systemctl daemon-reload
  sudo systemctl restart cc-admin.service
  sudo systemctl disable --now "$socket"
}
activate() {
  sudo -v
  check_account
  (cd / && run_as_advisor "$advisor/bin/codex" login status)
  if sudo test -e "$entry" || sudo test -L "$entry"; then exit 1; fi
  (cd / && sudo -u ccadmin -- /usr/bin/node --check "$managed/src/server.mjs")
  idle
  local old_pid
  old_pid=$(systemctl show cc-admin.service -p MainPID --value)
  [[ "$old_pid" =~ ^[1-9][0-9]*$ ]] || return 1
  sudo systemctl enable --now "$socket"
  if ! sudo test -d "$units/cc-admin.service.d"; then sudo install -d -m 0755 "$units/cc-admin.service.d"; fi
  if ! idle || ! sudo install -o root -g root -m 0644 deploy/managed.conf "$entry"; then
    sudo systemctl disable --now "$socket"
    return 1
  fi
  if sudo systemctl daemon-reload && sudo systemctl restart cc-admin.service; then
    for _ in {1..12}; do
      sleep 1
      if /usr/bin/python3 -I deploy/managed_check.py "$old_pid" 2>/dev/null; then
        echo "Yönetim servisi etkin. Motor yanıtı ve onaylar ayrıca doğrulanmalı."
        return
      fi
    done
  fi
  echo "Başlangıç doğrulanamadı. Önceki hizmete dönülüyor."
  restore
  exit 1
}
case "${1:-}" in
  setup)
    sha256sum --check --quiet SHA256SUMS
    prepare
    (cd / && run_as_advisor "$advisor/bin/codex" login --device-auth)
    activate
    ;;
  resume)
    sha256sum --check --quiet SHA256SUMS
    sudo -v
    check_account
    if ! (cd / && run_as_advisor "$advisor/bin/codex" login status >/dev/null 2>&1); then
      (cd / && run_as_advisor "$advisor/bin/codex" login --device-auth)
    fi
    activate
    ;;
  prepare) prepare ;;
  login) sudo -v; check_account; cd /; run_as_advisor "$advisor/bin/codex" login --device-auth ;;
  claude-login) sudo -v; check_account; cd /; run_as_advisor "$advisor/bin/claude" auth login ;;
  wait-activate) wait_for_executor; sha256sum --check --quiet SHA256SUMS; activate ;;
  activate) sha256sum --check --quiet SHA256SUMS; activate ;;
  rollback) sudo -v; idle; restore ;;
  *) echo "setup | resume | prepare | login | claude-login | wait-activate | activate | rollback"; exit 2 ;;
esac
