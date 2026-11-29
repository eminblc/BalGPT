"""EXEC-WT-1 — Worktree modunun doğurduğu alt süreçler için beyaz listeli ortam.

Backend süreci `scripts/backend/.env`'in tamamıyla ayağa kalkar (systemd
`EnvironmentFile=`); `{**os.environ}` ile doğan her alt süreç — git'in
çalıştırdığı proje hook'ları (husky vb.), projenin `.executor/worktree-hook`
kancası ve onun çağırdığı `pnpm`/`docker` — TOTP sırlarını, bot token'larını,
sudo parolasını ortamında görür. Bridge aynı deliği `_spawn_env.js`
(BUG-BR-5) ile beyaz listeyle kapattı; burası onun Python aynasıdır ve aynı
gerekçeyle kara liste değil beyaz liste kullanır: yeni bir sır eklenip listeye
yazılmayı unutulursa sonuç sızıntı değil "değişken görünmüyor" olur.

`ANTHROPIC_*` / `CLAUDE_*` önekleri Bridge'in listesinden kasıtlı olarak
ÇIKARILDI: kanca ve git bir LLM çağırmaz.
"""
from __future__ import annotations

import os
from pathlib import Path

from ._user_toolchain import UserToolchainPath

# İşletim sistemi / kabuk / araç zinciri tabanı — git, node, pnpm, docker bunlarsız
# düzgün çalışmaz. Liste `_spawn_env.js` SYSTEM_KEYS ile aynı aileden gelir.
_SYSTEM_KEYS: frozenset[str] = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "PWD", "SHLVL",
    "TERM", "NO_COLOR", "FORCE_COLOR",
    "TMPDIR", "TMP", "TEMP", "HOSTNAME",
    "LANG", "LANGUAGE", "TZ",
    "SSH_AUTH_SOCK", "SSH_AGENT_PID",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "NVM_DIR", "NVM_BIN", "NODE_PATH", "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS",
    "NPM_CONFIG_PREFIX", "COREPACK_ENABLE_AUTO_PIN", "PNPM_HOME",
    "DOCKER_HOST", "DOCKER_CONFIG",
})

_PREFIXES: tuple[str, ...] = ("LC_", "XDG_")


def scrubbed_env(
    extra: dict[str, str] | None = None, cwd: Path | str | None = None,
) -> dict[str, str]:
    """Beyaz listeye indirgenmiş ortam kopyası + çağıranın ek değişkenleri.

    PATH'in önüne kullanıcı araç zinciri (cwd'nin `.nvmrc` Node'u, pnpm,
    `~/.local/bin`) konur — EXEC-AGENT-USER-TOOLCHAIN-PATH-1, `_user_toolchain.py`.
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if key in _SYSTEM_KEYS or key.startswith(_PREFIXES)
    }
    env = UserToolchainPath.from_env(env).apply(env, cwd)
    if extra:
        env.update(extra)
    return env
