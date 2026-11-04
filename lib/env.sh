#!/usr/bin/env bash
# lib/env.sh — .env mutation + JSON extraction helpers.
#
# Sourced by install.sh; do not execute directly.
# shellcheck shell=bash

_env_set() {
  local key="$1" val="$2" file="$3" quoted _sq="'" _esc="\\'"
  # Always single-quote the value.  Unquoted values break in several ways:
  # a '#' starts a comment for python-dotenv (silently truncating secrets),
  # spaces / '$' / '"' confuse the systemd + dotenv parsers.  Inside single
  # quotes everything is literal; a literal "'" is escaped as \' — the exact
  # encoding python-dotenv's own set_key() emits, so it round-trips.
  # Pattern and replacement live in variables, assigned outside double quotes:
  # Bash 3.2 keeps the backslash of an inline \' inside "${val//…}".
  quoted=${val//$_sq/$_esc}
  quoted="'$quoted'"
  if grep -q "^${key}=" "$file" 2>/dev/null; then
    # Use awk instead of sed to avoid breakage when val contains sed delimiters (@ / \).
    # The value is passed via ENVIRON, not -v: awk interprets escape sequences in
    # -v assignments, so a backslash in the value would be mangled.
    local tmp; tmp="$(mktemp "${file}.XXXXXX")"
    _ENV_SET_K="$key" _ENV_SET_V="$quoted" awk '
      BEGIN { OFS=""; k = ENVIRON["_ENV_SET_K"]; v = ENVIRON["_ENV_SET_V"] }
      index($0, k "=") == 1 { print k "=" v; next }
      { print }' "$file" > "$tmp"
    mv "$tmp" "$file"
  else
    printf '%s=%s\n' "$key" "$quoted" >> "$file"
  fi
  # .env holds secrets (TOTP secret, API keys, tokens) — keep it owner-only.
  # mv above replaces the inode, so this must run after every write.
  chmod 600 "$file" 2>/dev/null || true
}


_tg_extract_next_offset() {
  local _json="$1"
  if [[ -n "${PY:-}" ]]; then
    printf '%s' "$_json" | "$PY" -c "
import sys,json
try:
    r=json.load(sys.stdin)['result']
    print(r[-1]['update_id']+1 if r else 0)
except: print(0)" 2>/dev/null || echo 0
  else
    # awk: "update_id":12345 pattern'lerinden sonuncusunu bul, +1 yaz
    local _last
    _last="$(printf '%s' "$_json" | grep -oE '"update_id":[0-9]+' | tail -1 | grep -oE '[0-9]+' || true)"
    if [[ -n "$_last" ]]; then echo $((_last + 1)); else echo 0; fi
  fi
}


_extract_json_field() {
  local _json="$1" _field="$2"
  if [[ -n "${PY:-}" ]]; then
    printf '%s' "$_json" | "$PY" -c "
import sys,json
try: print(json.load(sys.stdin).get('$_field',''))
except: pass" 2>/dev/null || true
  else
    printf '%s' "$_json" | grep -oE "\"${_field}\":\"[^\"]*\"" | head -1 | cut -d'"' -f4 || true
  fi
}


_lower() {
  # `${var,,}` yerine: Bash 3.2'de (macOS'un hazır kabuğu) yoktur.
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}


_sed_i() {
  # Portable in-place sed: GNU sed (Linux) and BSD sed (macOS) have
  # incompatible -i syntax; temp-file approach works on both.
  # Usage: _sed_i FILE EXPR
  local _file="$1" _expr="$2" _tmp
  _tmp="$(mktemp "${_file}.XXXXXX")"
  sed "$_expr" "$_file" > "$_tmp" && mv "$_tmp" "$_file" || { rm -f "$_tmp"; return 1; }
}


_env_comment_out() {
  local key="$1" file="$2"
  if grep -q "^${key}=" "$file" 2>/dev/null; then
    _sed_i "$file" "s@^${key}=@# ${key}=@"
  fi
}


_env_uncomment() {
  local key="$1" file="$2"
  if grep -q "^# ${key}=" "$file" 2>/dev/null; then
    _sed_i "$file" "s@^# ${key}=@${key}=@"
  fi
}


_env_unquote() {
  # Strip a single layer of surrounding double or single quotes; for the
  # single-quoted form _env_set writes, also undo the \' escape.
  local _val="$1" _sq="'" _esc="\\'"
  if [[ "$_val" == \"*\" ]]; then _val="${_val#\"}"; _val="${_val%\"}"
  elif [[ "$_val" == \'*\' ]]; then
    _val=${_val#"$_sq"}
    _val=${_val%"$_sq"}
    _val=${_val//"$_esc"/$_sq}
  fi
  printf '%s' "$_val"
}


_read_env_var() {
  local _val
  _val="$(grep "^${1}=" "${2}" 2>/dev/null | head -1 | cut -d= -f2-)" || true
  _val="${_val%$'\r'}"
  _env_unquote "$_val"
}


_parse_wiz() {
  local _json="$1" _key="$2" _def="${3:-}"
  echo "$_json" | "$PY" -c \
    "import sys,json; d=json.load(sys.stdin); print(d.get(sys.argv[1],sys.argv[2]))" \
    "$_key" "$_def" \
    2>/dev/null || echo "$_def"
}


_env_get() {
  # Bash/grep-only — avoids Git Bash + native Windows Python path-conversion
  # quirks where open(sys.argv[N]) on /c/Users/... silently fails inside
  # try/except: pass and returns empty (this skipped the Telegram wizard).
  # Behavior matches _read_env_var: strips surrounding "/' and trailing CR.
  local _key="$1" _file="$2" _line _val
  _line="$(grep "^${_key}=" "$_file" 2>/dev/null | head -1)"
  [[ -z "$_line" ]] && return 0
  _val="${_line#${_key}=}"
  _val="${_val%$'\r'}"
  _env_unquote "$_val"
}

