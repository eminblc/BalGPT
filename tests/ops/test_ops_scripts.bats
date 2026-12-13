#!/usr/bin/env bats
# scripts/ops/* — Mac'ten güncelleme, executor durumu, arka ucu yeniden başlatma, kalite kapıları. Ağ ve sudo yok: ssh
# isteyen yollar kullanım denetiminde ya da ssh'tan ÖNCE durur; executor durumu yerel sahte data/ dizininden okunur.

setup() {
  ROOT_DIR="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
  OPS="$ROOT_DIR/scripts/ops"
  SCRATCH="$(mktemp -d)"
  unset OPS_HOST OPS_CLONE OPS_DENY_PATTERN OPS_BRANCH OPS_REMOTE OPS_DATA_DIR
}

teardown() {
  rm -rf "$SCRATCH"
}

progress() { # <dizin> <proje> <durum> [zincir durumu]
  mkdir -p "$1"
  printf '{"status": "%s", "chain": {"status": "%s"}}\n' "$3" "${4:-idle}" > "$1/backlog_progress_$2.json"
}

# Betiklerin kopyasını taşıyan geçici "Mac klonu" ve onun `server` uzağı (yerel depo — ssh'sız).
mac_clone_with_server() {
  git init -q -b main "$SCRATCH/server"
  git -C "$SCRATCH/server" config receive.denyCurrentBranch updateInstead
  git -C "$SCRATCH/server" -c user.email=t@t -c user.name=t commit -q --allow-empty -m ilk
  git clone -q "$SCRATCH/server" "$SCRATCH/mac"
  git -C "$SCRATCH/mac" remote rename origin server
  mkdir -p "$SCRATCH/mac/scripts"
  cp -R "$OPS" "$SCRATCH/mac/scripts/ops"
  git -C "$SCRATCH/mac" add scripts
  git -C "$SCRATCH/mac" -c user.email=t@t -c user.name=t commit -q -m "betikler"
}

@test "ops scripts: bash -n syntax check" {
  for script in "$OPS"/*.sh "$OPS"/lib/*.sh; do
    run bash -n "$script"
    [ "$status" -eq 0 ] || { echo "$script"; false; }
  done
}

@test "update-from-mac: no host given -> usage error 64 (no hard-coded server)" {
  run "$OPS/update-from-mac.sh" --clone x --deny-pattern y
  [ "$status" -eq 64 ]
  [[ "$output" == *"sunucu verilmedi"* ]]
}

@test "update-from-mac: option-like or shell-metachar values are rejected" {
  run "$OPS/update-from-mac.sh" --host '-oProxyCommand=x' --clone x --deny-pattern y
  [ "$status" -eq 64 ]
  run "$OPS/update-from-mac.sh" --host box --clone 'x;rm' --deny-pattern y
  [ "$status" -eq 64 ]
  run "$OPS/update-from-mac.sh" --host box --clone x --branch 'main;x' --deny-pattern y
  [ "$status" -eq 64 ]
}

@test "update-from-mac: no deny pattern -> nothing is pushed (6)" {
  run "$OPS/update-from-mac.sh" --host box --clone projects/agent
  [ "$status" -eq 6 ]
  [[ "$output" == *"özel ad deseni verilmedi"* ]]
}

@test "update-from-mac: private name in diff -> not pushed (6), no branch on server" {
  mac_clone_with_server
  echo "gizliproje burada" > "$SCRATCH/mac/not.txt"
  git -C "$SCRATCH/mac" add not.txt
  git -C "$SCRATCH/mac" -c user.email=t@t -c user.name=t commit -q -m "not"
  run "$SCRATCH/mac/scripts/ops/update-from-mac.sh" --host box --clone projects/agent --deny-pattern 'GizliProje|baska'
  [ "$status" -eq 6 ]
  [[ "$output" == *"özel proje adı var"* ]]
  run git -C "$SCRATCH/server" rev-parse --verify -q refs/heads/mac-update
  [ "$status" -ne 0 ]
}

@test "update-from-mac: private name only in removed lines -> not blocked by the name gate" {
  mac_clone_with_server
  echo "gizliproje burada" > "$SCRATCH/mac/not.txt"
  git -C "$SCRATCH/mac" add not.txt
  git -C "$SCRATCH/mac" -c user.email=t@t -c user.name=t commit -q -m "not"
  git -C "$SCRATCH/mac" push -q server main
  echo "jenerik proje burada" > "$SCRATCH/mac/not.txt"
  git -C "$SCRATCH/mac" -c user.email=t@t -c user.name=t commit -q -am "ad temizligi"
  run "$SCRATCH/mac/scripts/ops/update-from-mac.sh" --host bats-yok.invalid --clone projects/agent --deny-pattern 'GizliProje|baska' --no-restart
  [ "$status" -ne 6 ]
  [[ "$output" != *"özel proje adı var"* ]]
}

@test "update-from-mac: private name in an outgoing commit message -> not pushed (6)" {
  mac_clone_with_server
  echo "jenerik" > "$SCRATCH/mac/not.txt"
  git -C "$SCRATCH/mac" add not.txt
  git -C "$SCRATCH/mac" -c user.email=t@t -c user.name=t commit -q -m "gizliproje icin duzeltme"
  run "$SCRATCH/mac/scripts/ops/update-from-mac.sh" --host bats-yok.invalid --clone projects/agent --deny-pattern 'GizliProje|baska'
  [ "$status" -eq 6 ]
  run git -C "$SCRATCH/server" rev-parse --verify -q refs/heads/mac-update
  [ "$status" -ne 0 ]
}

@test "update-from-mac: dirty Mac clone -> not pushed (3)" {
  mac_clone_with_server
  echo x > "$SCRATCH/mac/kirli.txt"
  run "$SCRATCH/mac/scripts/ops/update-from-mac.sh" --host box --clone projects/agent --deny-pattern gizli
  [ "$status" -eq 3 ]
}

@test "update-from-mac: server already up to date + --no-restart -> 0 without ssh" {
  mac_clone_with_server
  git -C "$SCRATCH/mac" push -q server main
  run "$SCRATCH/mac/scripts/ops/update-from-mac.sh" --host box --clone projects/agent --deny-pattern gizli --no-restart
  [ "$status" -eq 0 ]
  [[ "$output" == *"zaten"* ]]
}

@test "executor-state --local: idle, busy with projects, pending chain busy, unreadable" {
  export OPS_DATA_DIR="$SCRATCH/data"
  progress "$OPS_DATA_DIR" a idle
  run "$OPS/executor-state.sh" --local
  [ "$output" = idle ]
  progress "$OPS_DATA_DIR" b running
  run "$OPS/executor-state.sh" --local --projects
  [ "$output" = "busy b" ]
  progress "$OPS_DATA_DIR" b idle running
  run "$OPS/executor-state.sh" --local
  [ "$output" = busy ]
  export OPS_DATA_DIR="$SCRATCH/yok"
  run "$OPS/executor-state.sh" --local
  [ "$status" -eq 0 ]
  [ "$output" = unknown ]
}

@test "executor-state: ssh mode needs host and clone (64)" {
  run "$OPS/executor-state.sh"
  [ "$status" -eq 64 ]
}

@test "restart-backend: busy executor -> no restart (2), never reaches sudo" {
  export OPS_DATA_DIR="$SCRATCH/data"
  progress "$OPS_DATA_DIR" a running
  run "$OPS/restart-backend.sh"
  [ "$status" -eq 2 ]
  [[ "$output" == *"BAŞLATILMADI"* ]]
}

@test "restart-backend: bad unit name or unknown option -> 64" {
  OPS_BACKEND_UNIT='x;y.service' run "$OPS/restart-backend.sh"
  [ "$status" -eq 64 ]
  run "$OPS/restart-backend.sh" --bilinmeyen
  [ "$status" -eq 64 ]
}

@test "wait-executor-idle: --local idle -> 0; no host -> 64" {
  export OPS_DATA_DIR="$SCRATCH/data"
  progress "$OPS_DATA_DIR" a idle
  run "$OPS/wait-executor-idle.sh" --local --every-sec 1
  [ "$status" -eq 0 ]
  unset OPS_DATA_DIR
  run "$OPS/wait-executor-idle.sh" --timeout-min 0
  [ "$status" -eq 64 ]
}

@test "quality-gate: unknown gate -> 64; node-check checks syntax" {
  run "$OPS/quality-gate.sh" yok
  [ "$status" -eq 64 ]
  command -v node >/dev/null 2>&1 || skip "node yok"
  run "$OPS/quality-gate.sh" node-check
  [ "$status" -eq 0 ]
}
