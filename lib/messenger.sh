#!/usr/bin/env bash
# lib/messenger.sh — WhatsApp/Telegram notify + bot wizard runner.
#
# Sourced by install.sh; do not execute directly.
# shellcheck shell=bash

_wa_notify() {
  local _tok="$1" _pid="$2" _owner="${3#+}" _msg="$4"
  [ -z "$_tok" ] || [ -z "$_pid" ] || [ -z "$_owner" ] && return 0
  local _body
  _body="$("$PY" -c "
import sys, json
msg, owner = sys.argv[1], sys.argv[2]
print(json.dumps({'messaging_product':'whatsapp','to':owner,'type':'text','text':{'body':msg}}))
" "$_msg" "$_owner" 2>/dev/null)" || return 0
  curl -s --max-time 10 --connect-timeout 5 \
    -H "Authorization: Bearer $_tok" \
    -H "Content-Type: application/json" \
    -d "$_body" \
    "https://graph.facebook.com/${_WA_API_VER}/$_pid/messages" \
    >/dev/null 2>&1 || true
}


_tg_notify() {
  local _tok="$1" _cid="$2" _msg="$3"
  [ -z "$_tok" ] || [ -z "$_cid" ] && return 0
  local _body
  _body="$("$PY" -c "import sys,json; print(json.dumps({'chat_id':int(sys.argv[1]),'text':sys.argv[2]}))" \
    "$_cid" "$_msg" 2>/dev/null)" || return 0
  curl -s --max-time 10 --connect-timeout 5 \
    -H "Content-Type: application/json" \
    -d "$_body" \
    "https://api.telegram.org/bot${_tok}/sendMessage" \
    >/dev/null 2>&1 || true
}


# Clears the webhook + pending updates so getUpdates starts clean.
# Returns non-zero when Telegram does not confirm ("ok":true) — getUpdates would
# then answer 409 and owner auto-detection cannot work (caller falls back to manual).
_tg_clear_webhook() {
  local _tok="$1" _resp
  _resp="$(curl -s --max-time 5 -X POST \
    "https://api.telegram.org/bot${_tok}/deleteWebhook?drop_pending_updates=true" 2>/dev/null)" || return 1
  case "$_resp" in *'"ok":true'*) return 0 ;; *) return 1 ;; esac
}


# One-time pairing code shown only in the operator's terminal (8 hex chars).
_tg_gen_pair_code() {
  _gen_api_key | head -c 8
}


# Reads a getUpdates JSON response on stdin and decides who the owner is.
# Usage: _tg_pick_owner CODE
# Only a private-chat message whose text contains CODE as a whole word is
# accepted — any other first message (stranger, group, no code) is ignored.
# Prints one line:
#   OWNER<TAB>chat_id<TAB>username<TAB>display_name   (matching message found)
#   NEXT<TAB>offset                                    (no match; offset may be empty)
#   ERR                                                (unparsable / "ok":false)
_tg_pick_owner() {
  "$PY" -c "
import sys, json
code = sys.argv[1]
def clean(v):
    return ''.join(c for c in str(v or '') if c.isprintable())[:64]
try:
    d = json.load(sys.stdin)
except Exception:
    d = None
if not isinstance(d, dict) or d.get('ok') is not True:
    print('ERR'); sys.exit(0)
nxt = ''
for u in d.get('result', []):
    nxt = u['update_id'] + 1
    m = u.get('message') or {}
    chat = m.get('chat') or {}
    frm = m.get('from') or {}
    if chat.get('type') != 'private' or frm.get('is_bot'):
        continue
    if not isinstance(chat.get('id'), int) or frm.get('id') != chat.get('id'):
        continue
    if code and code in str(m.get('text') or '').split():
        name = ' '.join(x for x in (frm.get('first_name'), frm.get('last_name')) if x)
        print('OWNER\t%d\t%s\t%s' % (chat['id'], clean(frm.get('username')), clean(name)))
        sys.exit(0)
print('NEXT\t%s' % nxt)
" "$1" 2>/dev/null || echo "ERR"
}


# Waits up to TIMEOUT seconds for a message containing CODE (see _tg_pick_owner).
# Prints the OWNER line and returns 0; returns 1 on timeout / API failure.
_tg_wait_owner() {
  local _tok="$1" _code="$2" _timeout="${3:-90}"
  local _deadline=$(( $(date +%s) + _timeout )) _offset="" _now _poll _resp _res _kind _rest
  while true; do
    _now="$(date +%s)"
    [ "$_now" -ge "$_deadline" ] && return 1
    _poll=$(( _deadline - _now )); [ "$_poll" -gt 25 ] && _poll=25
    _resp="$(curl -s --max-time $(( _poll + 10 )) \
      "https://api.telegram.org/bot${_tok}/getUpdates?timeout=${_poll}&limit=20${_offset:+&offset=$_offset}" \
      2>/dev/null || true)"
    _res="$(printf '%s' "$_resp" | _tg_pick_owner "$_code")"
    _kind="${_res%%$'\t'*}"; _rest="${_res#*$'\t'}"
    case "$_kind" in
      OWNER) printf '%s\n' "$_res"; return 0 ;;
      NEXT)  [ -n "$_rest" ] && _offset="$_rest" ;;
      *)     sleep 2 ;;
    esac
  done
}


# Returns current max_update_id+1 so callers can ignore older updates.
_tg_get_offset() {
  local _tok="$1"
  "$PY" -c "
import sys, json, urllib.request
try:
    with urllib.request.urlopen(
        f'https://api.telegram.org/bot{sys.argv[1]}/getUpdates?limit=100&timeout=0', timeout=5
    ) as r:
        d = json.load(r)
    results = d.get('result', [])
    print((results[-1]['update_id'] + 1) if results else 0)
except Exception:
    print(0)
" "$_tok" 2>/dev/null || echo "0"
}


# Send a message with inline keyboard buttons.
# Usage: _tg_send_buttons TOKEN CHAT_ID TEXT "Label:callback_data" ... ["|"] ...
# Use "|" as an argument to start a new button row.
_tg_send_buttons() {
  local _tok="$1" _cid="$2" _txt="$3"
  shift 3
  "$PY" -c "
import sys, json, urllib.request
tok, cid, txt = sys.argv[1], int(sys.argv[2]), sys.argv[3]
rows, row = [], []
for b in sys.argv[4:]:
    if b == '|':
        if row: rows.append(row); row = []
    else:
        label, _, data = b.partition(':')
        row.append({'text': label, 'callback_data': data})
if row:
    rows.append(row)
payload = {'chat_id': cid, 'text': txt, 'parse_mode': 'Markdown',
           'reply_markup': {'inline_keyboard': rows}}
req = urllib.request.Request(
    f'https://api.telegram.org/bot{tok}/sendMessage',
    data=json.dumps(payload).encode(),
    headers={'Content-Type': 'application/json'})
with urllib.request.urlopen(req, timeout=10) as r:
    print(json.load(r)['result']['message_id'])
" "$_tok" "$_cid" "$_txt" "$@" 2>/dev/null || true
}


# Answer a callback query to dismiss the loading spinner in Telegram.
_tg_answer_callback() {
  local _tok="$1" _cb_id="$2"
  curl -s --max-time 5 --connect-timeout 5 \
    -d "callback_query_id=${_cb_id}" \
    "https://api.telegram.org/bot${_tok}/answerCallbackQuery" >/dev/null 2>&1 || true
}


# Poll for a callback_query from CHAT_ID starting at OFFSET, up to TIMEOUT seconds.
# Prints "UPDATE_ID CALLBACK_ID CALLBACK_DATA" on success; exits 1 on timeout.
_tg_poll_callback() {
  local _tok="$1" _cid="$2" _offset="${3:-0}" _timeout="${4:-120}"
  "$PY" -c "
import sys, json, urllib.request, time
tok, cid, offset, timeout = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
deadline = time.time() + timeout
while time.time() < deadline:
    remaining = max(1, min(30, int(deadline - time.time())))
    url = (f'https://api.telegram.org/bot{tok}/getUpdates'
           f'?timeout={remaining}&limit=10&offset={offset}&allowed_updates=callback_query')
    try:
        with urllib.request.urlopen(url, timeout=remaining + 5) as r:
            d = json.load(r)
        for u in d.get('result', []):
            uid = u['update_id']
            if 'callback_query' in u:
                cb = u['callback_query']
                if cb['message']['chat']['id'] == cid:
                    print(uid, cb['id'], cb['data'])
                    sys.exit(0)
            offset = uid + 1
    except Exception:
        time.sleep(2)
sys.exit(1)
" "$_tok" "$_cid" "$_offset" "$_timeout" 2>/dev/null
}


