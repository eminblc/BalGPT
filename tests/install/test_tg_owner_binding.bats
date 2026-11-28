#!/usr/bin/env bats
# SEC-SKILL-P16A-044: the installer must bind the permanent Telegram owner only to
# the account that sends the one-time code shown in the operator's terminal.

setup() {
  ROOT_DIR="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
  export ROOT_DIR
  command -v python3 >/dev/null 2>&1 || skip "python3 not available"
  # shellcheck source=/dev/null
  source "$ROOT_DIR/install.sh"
  PY="$(command -v python3)"
  export PY
}

_upd() {  # _upd UPDATE_ID CHAT_ID CHAT_TYPE TEXT [IS_BOT]
  printf '{"update_id":%s,"message":{"chat":{"id":%s,"type":"%s"},"from":{"id":%s,"is_bot":%s,"username":"u%s","first_name":"F"},"text":"%s"}}' \
    "$1" "$2" "$3" "$2" "${5:-false}" "$2" "$4"
}

@test "_tg_pick_owner: first message without the code is NOT bound as owner" {
  run _tg_pick_owner "abcd1234" <<< "{\"ok\":true,\"result\":[$(_upd 10 111 private hello)]}"
  [ "$status" -eq 0 ]
  [[ "$output" == NEXT* ]]
  [[ "$output" != *OWNER* ]]
}

@test "_tg_pick_owner: stranger's earlier message is skipped, code sender wins" {
  run _tg_pick_owner "abcd1234" <<< "{\"ok\":true,\"result\":[$(_upd 10 111 private hello),$(_upd 11 222 private 'abcd1234')]}"
  [ "$status" -eq 0 ]
  [[ "$output" == $'OWNER\t222\tu222\tF' ]]
}

@test "_tg_pick_owner: code embedded in other words is not accepted" {
  run _tg_pick_owner "abcd1234" <<< "{\"ok\":true,\"result\":[$(_upd 10 111 private 'xabcd1234y')]}"
  [[ "$output" == NEXT* ]]
}

@test "_tg_pick_owner: /start <code> deep link is accepted" {
  run _tg_pick_owner "abcd1234" <<< "{\"ok\":true,\"result\":[$(_upd 10 333 private '/start abcd1234')]}"
  [[ "$output" == OWNER*333* ]]
}

@test "_tg_pick_owner: group chat and bot senders are ignored even with the code" {
  run _tg_pick_owner "abcd1234" <<< "{\"ok\":true,\"result\":[$(_upd 10 -100 group abcd1234),$(_upd 11 444 private abcd1234 true)]}"
  [[ "$output" == NEXT* ]]
}

@test "_tg_pick_owner: NEXT carries the offset past the last inspected update" {
  run _tg_pick_owner "abcd1234" <<< "{\"ok\":true,\"result\":[$(_upd 10 111 private hi),$(_upd 12 111 private yo)]}"
  [ "$output" = $'NEXT\t13' ]
}

@test "_tg_pick_owner: ok:false / garbage input yields ERR, never an owner" {
  run _tg_pick_owner "abcd1234" <<< '{"ok":false,"error_code":409}'
  [ "$output" = "ERR" ]
  run _tg_pick_owner "abcd1234" <<< 'not json'
  [ "$output" = "ERR" ]
}

@test "_tg_pick_owner: empty code never matches" {
  run _tg_pick_owner "" <<< "{\"ok\":true,\"result\":[$(_upd 10 111 private hello)]}"
  [[ "$output" == NEXT* ]]
}

@test "_tg_gen_pair_code: 8 hex chars, differs between calls" {
  local a b
  a="$(_tg_gen_pair_code)"; b="$(_tg_gen_pair_code)"
  [[ "$a" =~ ^[0-9a-f]{8}$ ]]
  [ "$a" != "$b" ]
}

@test "wizard no longer takes the first getUpdates message as owner" {
  ! grep -n "print(u\['message'\]\['chat'\]\['id'\])" "$ROOT_DIR/lib/wizard.sh"
  grep -q "_tg_wait_owner" "$ROOT_DIR/lib/wizard.sh"
}

@test "_tg_wait_owner: skips code-less messages across polls and returns the code sender" {
  local n="$BATS_TEST_TMPDIR/n"; echo 0 > "$n"
  curl() {
    local c; c="$(cat "$n")"; echo $((c + 1)) > "$n"
    if [ "$c" -eq 0 ]; then
      printf '{"ok":true,"result":[%s]}' "$(_upd 10 111 private hello)"
    else
      printf '{"ok":true,"result":[%s]}' "$(_upd 11 222 private abcd1234)"
    fi
  }
  run _tg_wait_owner "tok" "abcd1234" 30
  [ "$status" -eq 0 ]
  [ "$output" = $'OWNER\t222\tu222\tF' ]
}

@test "_tg_wait_owner: times out (status 1) when nobody sends the code" {
  curl() { printf '{"ok":true,"result":[%s]}' "$(_upd 10 111 private hello)"; }
  sleep() { :; }
  run _tg_wait_owner "tok" "abcd1234" 1
  [ "$status" -eq 1 ]
}

@test "_tg_clear_webhook: fails unless Telegram confirms ok:true" {
  curl() { printf '{"ok":false,"error_code":401}'; }
  run _tg_clear_webhook "bad"
  [ "$status" -ne 0 ]
  curl() { printf '{"ok":true,"result":true}'; }
  run _tg_clear_webhook "good"
  [ "$status" -eq 0 ]
}
