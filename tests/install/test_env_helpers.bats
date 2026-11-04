#!/usr/bin/env bats
# Tests for .env reader/writer helpers in install.sh.  These are the
# most bug-prone functions (CRLF parsing, sed delimiter clashes, missing
# keys) so they get the most coverage.

setup() {
  # Resolve repo root regardless of where bats is invoked from
  ROOT_DIR="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
  export ROOT_DIR
  # shellcheck source=/dev/null
  source "$ROOT_DIR/install.sh"

  # Per-test scratch .env file
  ENV_FILE="$BATS_TEST_TMPDIR/test.env"
  : > "$ENV_FILE"
}

# ── _read_env_var ────────────────────────────────────────────────────────────

@test "_read_env_var: reads a basic value" {
  echo 'FOO=hello' > "$ENV_FILE"
  result="$(_read_env_var FOO "$ENV_FILE")"
  [ "$result" = "hello" ]
}

@test "_read_env_var: strips surrounding double quotes" {
  echo 'FOO="quoted-value"' > "$ENV_FILE"
  result="$(_read_env_var FOO "$ENV_FILE")"
  [ "$result" = "quoted-value" ]
}

@test "_read_env_var: strips trailing carriage return (CRLF .env)" {
  printf 'FOO=value\r\n' > "$ENV_FILE"
  result="$(_read_env_var FOO "$ENV_FILE")"
  [ "$result" = "value" ]
  # Length must be exactly 5, not 6 (would include \r)
  [ "${#result}" = "5" ]
}

@test "_read_env_var: returns empty for missing key" {
  echo 'OTHER=x' > "$ENV_FILE"
  result="$(_read_env_var MISSING "$ENV_FILE")"
  [ -z "$result" ]
}

@test "_read_env_var: returns empty for missing file" {
  result="$(_read_env_var FOO /nonexistent/path.env)"
  [ -z "$result" ]
}

@test "_read_env_var: preserves '=' inside value" {
  echo 'TOKEN=a=b=c' > "$ENV_FILE"
  result="$(_read_env_var TOKEN "$ENV_FILE")"
  [ "$result" = "a=b=c" ]
}

@test "_read_env_var: returns first match when key duplicated" {
  printf 'FOO=first\nFOO=second\n' > "$ENV_FILE"
  result="$(_read_env_var FOO "$ENV_FILE")"
  [ "$result" = "first" ]
}

# ── _env_set ─────────────────────────────────────────────────────────────────

@test "_env_set: inserts a new key" {
  _env_set FOO "bar" "$ENV_FILE"
  result="$(_read_env_var FOO "$ENV_FILE")"
  [ "$result" = "bar" ]
}

@test "_env_set: updates an existing key in-place" {
  echo 'FOO=old' > "$ENV_FILE"
  _env_set FOO "new" "$ENV_FILE"
  result="$(_read_env_var FOO "$ENV_FILE")"
  [ "$result" = "new" ]
  # File should still have exactly one line
  [ "$(wc -l < "$ENV_FILE")" -eq 1 ]
}

@test "_env_set: preserves other keys" {
  printf 'A=1\nB=2\nC=3\n' > "$ENV_FILE"
  _env_set B "updated" "$ENV_FILE"
  [ "$(_read_env_var A "$ENV_FILE")" = "1" ]
  [ "$(_read_env_var B "$ENV_FILE")" = "updated" ]
  [ "$(_read_env_var C "$ENV_FILE")" = "3" ]
}

@test "_env_set: handles values with '@' and '/' (sed delimiter clash)" {
  _env_set URL "https://user@example.com/path" "$ENV_FILE"
  result="$(_read_env_var URL "$ENV_FILE")"
  [ "$result" = "https://user@example.com/path" ]
}

@test "_env_set: handles values with backslash" {
  _env_set REGEX 'a\b\c' "$ENV_FILE"
  result="$(_read_env_var REGEX "$ENV_FILE")"
  [ "$result" = 'a\b\c' ]
}

# AUDIT-006 — values must be single-quoted so shell/systemd/python-dotenv all
# read them back verbatim, and .env must never be world/group readable.

@test "_env_set: '#' in value is not truncated into a comment" {
  _env_set SECRET 'sk-abc#def' "$ENV_FILE"
  [ "$(_read_env_var SECRET "$ENV_FILE")" = 'sk-abc#def' ]
  [ "$(_env_get   SECRET "$ENV_FILE")" = 'sk-abc#def' ]
}

@test "_env_set: preserves '$' and \${...} literally" {
  _env_set PW 'p$a${HOME}s' "$ENV_FILE"
  [ "$(_read_env_var PW "$ENV_FILE")" = 'p$a${HOME}s' ]
}

@test "_env_set: preserves spaces" {
  _env_set MSG 'a b  c' "$ENV_FILE"
  [ "$(_read_env_var MSG "$ENV_FILE")" = 'a b  c' ]
}

@test "_env_set: preserves double quotes in value" {
  _env_set Q 'a"b' "$ENV_FILE"
  [ "$(_read_env_var Q "$ENV_FILE")" = 'a"b' ]
}

@test "_env_set: preserves single quotes in value" {
  _env_set Q "it's fine" "$ENV_FILE"
  [ "$(_read_env_var Q "$ENV_FILE")" = "it's fine" ]
  [ "$(_env_get   Q "$ENV_FILE")" = "it's fine" ]
}

@test "_env_set: preserves an empty value" {
  _env_set EMPTY "" "$ENV_FILE"
  [ -z "$(_read_env_var EMPTY "$ENV_FILE")" ]
  grep -q "^EMPTY=''$" "$ENV_FILE"
}

@test "_env_set: update path (awk) survives backslashes and quotes" {
  printf 'A=1\nTRICKY=old\nB=2\n' > "$ENV_FILE"
  _env_set TRICKY 'p@ss#w "or$d'"'"'x\y' "$ENV_FILE"
  [ "$(_read_env_var TRICKY "$ENV_FILE")" = 'p@ss#w "or$d'"'"'x\y' ]
  [ "$(_read_env_var A "$ENV_FILE")" = "1" ]
  [ "$(_read_env_var B "$ENV_FILE")" = "2" ]
  [ "$(wc -l < "$ENV_FILE")" -eq 3 ]
}

@test "_env_set: repeated writes are idempotent (round-trip stable)" {
  _env_set K 'a#b$c \d "e'"'"'f' "$ENV_FILE"
  first="$(cat "$ENV_FILE")"
  _env_set K "$(_read_env_var K "$ENV_FILE")" "$ENV_FILE"
  [ "$(cat "$ENV_FILE")" = "$first" ]
}

@test "_env_set: tightens .env permissions to 600" {
  chmod 644 "$ENV_FILE"
  _env_set FOO "bar" "$ENV_FILE"
  [ "$(stat -c '%a' "$ENV_FILE" 2>/dev/null || stat -f '%Lp' "$ENV_FILE")" = "600" ]
  # update path replaces the inode via mv — must still end up 600
  chmod 644 "$ENV_FILE"
  _env_set FOO "baz" "$ENV_FILE"
  [ "$(stat -c '%a' "$ENV_FILE" 2>/dev/null || stat -f '%Lp' "$ENV_FILE")" = "600" ]
}

# ── _env_comment_out / _env_uncomment ────────────────────────────────────────

@test "_env_comment_out: comments an active line" {
  echo 'FOO=bar' > "$ENV_FILE"
  _env_comment_out FOO "$ENV_FILE"
  grep -q '^# FOO=bar$' "$ENV_FILE"
}

@test "_env_comment_out: no-op when key absent" {
  echo 'OTHER=x' > "$ENV_FILE"
  _env_comment_out MISSING "$ENV_FILE"
  # File unchanged
  [ "$(cat "$ENV_FILE")" = "OTHER=x" ]
}

@test "_env_uncomment: restores a commented line" {
  echo '# FOO=bar' > "$ENV_FILE"
  _env_uncomment FOO "$ENV_FILE"
  grep -q '^FOO=bar$' "$ENV_FILE"
}

@test "_env_comment_out then _env_uncomment is a round-trip" {
  echo 'FOO=baz' > "$ENV_FILE"
  _env_comment_out FOO "$ENV_FILE"
  _env_uncomment   FOO "$ENV_FILE"
  [ "$(cat "$ENV_FILE")" = "FOO=baz" ]
}
