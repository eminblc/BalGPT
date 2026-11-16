"""Git operasyonları — /worktree ve /git_push komutlarının iş mantığı (GITOPS-1).

SRP: Bu modül yalnızca git depo durumu okuma ve pull/push/branch işlemlerini
yürütür. Mesajlaşma, i18n ve komut yönlendirmesi komut katmanındadır
(guards/commands/worktree_cmd.py, git_push_cmd.py).

Güvenlik:
  - Komutlar shell=False (create_subprocess_exec) ile çalışır — injection yüzeyi yok.
  - HTTPS remote kimlik bilgileri (github_username / github_access_token) yalnızca
    env üzerinden geçici credential helper'a aktarılır; komut satırına ve loglara
    yazılmaz. Çıktıda token görülürse maskelenir.
  - force push / reset gibi yıkıcı işlemler bu modülde YOKTUR (GUARDRAILS uyumu).
  - PUSHLOCK-1: `push()` her çağrıda `features/git_push_lock.py`'ye danışır;
    depo kilitliyse git'e HİÇ gidilmez, gerekçeli bir hata döner. Bu tek nokta
    hem `/git_push` komutunu hem RCC `git_push` tool'unu kapsar.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .git_push_lock import GitPushLock, get_push_lock

logger = logging.getLogger(__name__)

# Varsayılan çalışma branch'i — kullanıcı workflow'u develop üzerinden yürür
DEFAULT_BRANCH = "develop"

_NETWORK_TIMEOUT = 90   # fetch/pull/push için saniye
_LOCAL_TIMEOUT = 15     # lokal git komutları için saniye
_MAX_OUTPUT = 1500      # mesaja eklenecek maksimum çıktı karakteri

# push() kilit nedeniyle reddettiğinde dönen returncode — ağ/git hatalarından
# ayırt edilebilsin diye git'in kendi kodlarıyla çakışmayan bir değer (PUSHLOCK-1).
PUSH_LOCKED_RC = 99

# Env üzerinden kimlik döndüren geçici credential helper (token argv'de görünmez)
_CRED_HELPER = '!f() { echo "username=${GIT_OPS_USER}"; echo "password=${GIT_OPS_PASS}"; }; f'


@dataclass
class GitCmdResult:
    """Tek bir git komutunun sonucu."""
    ok: bool
    output: str
    returncode: int


@dataclass
class GitStatus:
    """Depo durum özeti (git status --porcelain=v2 --branch)."""
    branch: str = ""
    staged: int = 0
    unstaged: int = 0
    untracked: int = 0
    conflicted: int = 0
    ahead: int = 0
    behind: int = 0
    has_upstream: bool = False
    has_remote: bool = False
    fetch_ok: bool = True
    branches: list[str] = field(default_factory=list)

    @property
    def synced(self) -> bool:
        return (
            self.has_upstream and self.ahead == 0 and self.behind == 0
            and self.staged == 0 and self.unstaged == 0 and self.conflicted == 0
        )

    @property
    def clean(self) -> bool:
        return self.staged == 0 and self.unstaged == 0 and self.untracked == 0 and self.conflicted == 0


class GitOps:
    """Tek bir depo üzerinde güvenli git işlemleri."""

    def __init__(self, repo_path: str | Path, push_lock: "GitPushLock | None" = None) -> None:
        self.repo_path = Path(repo_path)
        # DIP: kilit politikası dışarıdan verilebilir; verilmezse paylaşılan örnek.
        self._push_lock = push_lock or get_push_lock()

    # ── Düşük seviye çalıştırıcı ─────────────────────────────────────────

    def _credentials(self) -> tuple[str, str]:
        """config'ten HTTPS kimlik bilgilerini döndür (yoksa boş)."""
        from ..config import settings
        user = getattr(settings, "github_username", "") or ""
        token_field = getattr(settings, "github_access_token", None)
        token = token_field.get_secret_value() if token_field else ""
        return user, token

    async def _run(
        self,
        *args: str,
        timeout: int = _LOCAL_TIMEOUT,
        with_credentials: bool = False,
    ) -> GitCmdResult:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/true"}
        cmd: list[str] = ["git", "-C", str(self.repo_path)]
        token = ""
        if with_credentials:
            user, token = self._credentials()
            if user and token:
                env["GIT_OPS_USER"] = user
                env["GIT_OPS_PASS"] = token
                # Önce sistem helper'larını sıfırla, sonra env tabanlı helper ekle
                cmd += ["-c", "credential.helper=", "-c", f"credential.helper={_CRED_HELPER}"]
        cmd += list(args)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            logger.warning("git_ops: zaman aşımı (%ds) — git %s", timeout, args[0] if args else "?")
            return GitCmdResult(ok=False, output=f"⏱️ git {args[0] if args else ''} {timeout}s içinde tamamlanamadı", returncode=-1)
        except Exception as exc:  # noqa: BLE001
            logger.error("git_ops: süreç başlatılamadı: %s", exc)
            return GitCmdResult(ok=False, output=str(exc), returncode=-1)

        out = (stdout or b"").decode(errors="replace").strip()
        out = self._sanitize(out, token)
        rc = proc.returncode if proc.returncode is not None else -1
        return GitCmdResult(ok=(rc == 0), output=out[:_MAX_OUTPUT], returncode=rc)

    @staticmethod
    def _sanitize(text: str, token: str) -> str:
        """Token ve URL gömülü kimlik bilgilerini çıktıdan maskele."""
        if token:
            text = text.replace(token, "***")
        # https://user:pass@host → https://***@host
        # Kullanıcı adı `:` içermez — iki parçanın örtüşmesi (S8786) kalkar, silinen aralık aynı.
        return re.sub(r"(https?://)[^@/\s:]+:[^@/\s]+@", r"\1***@", text)

    # ── Sorgular ─────────────────────────────────────────────────────────

    async def is_repo(self) -> bool:
        res = await self._run("rev-parse", "--is-inside-work-tree")
        return res.ok and res.output.strip() == "true"

    async def current_branch(self) -> str:
        res = await self._run("branch", "--show-current")
        return res.output.strip() if res.ok else ""

    async def local_branches(self) -> list[str]:
        res = await self._run("for-each-ref", "--format=%(refname:short)", "refs/heads/")
        if not res.ok:
            return []
        return [b.strip() for b in res.output.splitlines() if b.strip()]

    async def status(self, fetch: bool = True) -> GitStatus:
        """Durum özeti; fetch=True ise önce remote bilgisi güncellenir."""
        st = GitStatus()

        remotes = await self._run("remote")
        st.has_remote = bool(remotes.ok and remotes.output.strip())

        if fetch and st.has_remote:
            fetch_res = await self._run("fetch", "--quiet", timeout=_NETWORK_TIMEOUT, with_credentials=True)
            st.fetch_ok = fetch_res.ok
        elif not st.has_remote:
            st.fetch_ok = False

        res = await self._run("status", "--porcelain=v2", "--branch")
        if not res.ok:
            return st

        for line in res.output.splitlines():
            if line.startswith("# branch.head "):
                st.branch = line.split(" ", 2)[2]
            elif line.startswith("# branch.upstream "):
                st.has_upstream = True
            elif line.startswith("# branch.ab "):
                m = re.match(r"# branch\.ab \+(\d+) -(\d+)", line)
                if m:
                    st.ahead, st.behind = int(m.group(1)), int(m.group(2))
            elif line.startswith(("1 ", "2 ")):
                xy = line.split(" ", 2)[1]
                if len(xy) == 2:
                    if xy[0] != ".":
                        st.staged += 1
                    if xy[1] != ".":
                        st.unstaged += 1
            elif line.startswith("u "):
                st.conflicted += 1
            elif line.startswith("? "):
                st.untracked += 1

        st.branches = await self.local_branches()
        return st

    # ── İşlemler ─────────────────────────────────────────────────────────

    async def pull(self) -> GitCmdResult:
        """Mevcut branch'i upstream'den çeker (fast-forward tercihli)."""
        return await self._run("pull", "--ff-only", timeout=_NETWORK_TIMEOUT, with_credentials=True)

    async def push(self) -> GitCmdResult:
        """Mevcut branch'i remote'a gönderir; upstream yoksa -u ile kurar.

        PUSHLOCK-1: Depo kilitliyse git'e hiç gidilmez — `ok=False` +
        `returncode=PUSH_LOCKED_RC` ile gerekçeli hata döner. Kilit sessizce
        "başarılı" görünmez; çağıran katmanlar bu çıktıyı kullanıcıya aynen
        gösterir.
        """
        lock = self._push_lock.check(self.repo_path)
        if lock.locked:
            logger.warning("git_ops: push reddedildi — depo kilitli (%s)", self.repo_path)
            return GitCmdResult(
                ok=False,
                output=self._push_lock.describe(lock),
                returncode=PUSH_LOCKED_RC,
            )

        branch = await self.current_branch()
        if not branch:
            return GitCmdResult(ok=False, output="detached HEAD — push yapılamaz", returncode=1)

        upstream = await self._run("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
        if upstream.ok:
            return await self._run("push", timeout=_NETWORK_TIMEOUT, with_credentials=True)

        remotes = await self._run("remote")
        remote_list = [r.strip() for r in remotes.output.splitlines() if r.strip()] if remotes.ok else []
        if not remote_list:
            return GitCmdResult(ok=False, output="remote tanımlı değil", returncode=1)
        remote = "origin" if "origin" in remote_list else remote_list[0]
        return await self._run("push", "-u", remote, branch, timeout=_NETWORK_TIMEOUT, with_credentials=True)

    async def switch(self, branch: str) -> GitCmdResult:
        """Branch değiştirir; lokalde yoksa remote'tan izleyerek oluşturur (git switch DWIM)."""
        if not re.fullmatch(r"[\w./-]+", branch):
            return GitCmdResult(ok=False, output=f"geçersiz branch adı: {branch!r}", returncode=1)
        return await self._run("switch", branch, timeout=_NETWORK_TIMEOUT)
