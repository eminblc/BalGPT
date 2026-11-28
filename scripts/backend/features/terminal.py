"""Terminal executor — WhatsApp üzerinden shell komutu çalıştırma (FEAT-12a).

Yalnızca owner kullanabilir; tehlikeli komutlar admin TOTP onayı gerektirir.

Kullanım:
    from backend.features.terminal import execute_command, is_dangerous, TerminalResult
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..constants import TERMINAL_MAX_OUTPUT_CHARS
from .terminal_env import get_terminal_env_filter

logger = logging.getLogger(__name__)

# Proje kökü: scripts/backend/features/ → ../../../ → proje kökü
_PROJECT_ROOT = Path(__file__).parents[3]

# guardrails_loader'dan gelmeyen ek tehlikeli ilk token'lar
_EXTRA_DANGEROUS: frozenset[str] = frozenset({
    "rm", "dd", "mkfs", "shred", "wipefs", "fdisk", "parted",
    "chmod", "chown", "chattr",
    "sudo", "su", "pkexec",
    "kill", "killall", "pkill",
    "reboot", "shutdown", "poweroff", "halt", "init",
    "mv",        # hedef bağlamına göre tehlikeli olabilir
    "truncate",
    "wget", "curl",   # indirme + çalıştırma zinciri için
    "pip", "pip3",    # paket kurulum/silme
    "apt", "apt-get", "dpkg",
    "systemctl", "service",
    "crontab",
    "useradd", "userdel", "usermod", "passwd", "visudo",
    "iptables", "ip6tables", "ufw", "nft",
    "mount", "umount",
    "docker", "podman",
    "git",        # force push, reset --hard gibi alt komutları var
    "ssh", "scp", "rsync",
    "nc", "netcat", "ncat",
    "python", "python3", "node", "ruby", "perl", "php",  # kod çalıştırma
    "bash", "sh", "zsh", "dash", "ksh",                  # sub-shell
    "eval", "exec",
    # AUDIT-013: ek yorumlayıcılar ve kod çalıştırma vekilleri. `awk
    # 'BEGIN{system("rm -rf /")}'` gibi çağrılarda tehlikeli komut tırnak
    # içinde kaldığı için hiçbir ipucu kelimesi görünmez; kapı yalnız
    # yorumlayıcının kendi adıyla kurulabilir.
    "awk", "gawk", "mawk", "lua", "deno", "npx", "bunx", "source",
    # AUDIT-013: kodlama/çözme araçları — `base64 -d payload | sh` zincirinde
    # yükün içeriği hiçbir tarama tarafından görülmez; ayrıca çözülen dosya
    # ayrı bir komutla çalıştırıldığında zincir tamamen gizlenir.
    "base64", "base32", "basenc", "xxd", "od", "uudecode",
})


# Komut sınırı sayılan shell noktalama karakterleri. shlex'in varsayılan
# kümesi `();<>|&`; komut ikamesi için backtick ve yeni komut satırı eklendi.
_PUNCTUATION_CHARS = "();<>|&`\n"

# Komut adı sınırı — `${IFS}` gibi genişletme ekleri bu noktada kesilir.
_NAME_BOUNDARY_RE = re.compile(r"[^\w.\-/]")

# SEC-SKILL-P16A-006: komut konumundaki bir token'da bu karakterlerden biri
# varsa gerçek komut adı çalışma anında shell tarafından kurulur (değişken,
# glob, tilde, süslü parantez genişletmesi) — statik olarak bilinemez.
_EXPANSION_CHARS = frozenset("$*?[~{")

# `VAR=değer` — komut konumunda önek ataması; gerçek komut adı bundan sonra gelir.
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=")

# Ardından yeni bir komut gelen shell ayrılmış sözcükleri (`if x; then reboot`).
_COMMAND_PREFIX_WORDS = frozenset({
    "!", "{", "}", "if", "then", "else", "elif", "fi", "do", "done",
    "while", "until", "time", "coproc",
})


@dataclass
class TerminalResult:
    """Shell komutu çalıştırma sonucu."""
    stdout: str          # stdout + stderr birleşik, max TERMINAL_MAX_OUTPUT_CHARS
    returncode: int      # Süreç çıkış kodu; zaman aşımında -1
    timed_out: bool      # True → komut timeout'a uğradı, süreç öldürüldü
    cwd: str = ""        # Komutun çalıştırıldığı dizin


def _tokenize(cmd_str: str) -> list[str] | None:
    """Komutu, shell noktalamasını ayrı token'lara çıkararak böler.

    SEC-INJ-2: `shlex.split()` metakarakterleri kelimenin içinde bırakır —
    `whoami;reboot` tek token `'whoami;reboot'` olur, hiçbir kümeyle eşleşmez,
    ama komut `shell=True` ile çalıştığı için `reboot` yine de yürütülür.
    `punctuation_chars` kipi tırnak farkındalığını koruyarak
    `; & | ( ) < > backtick` ve satır sonunu ayrı token'lara ayırır; tırnak
    içindeki metakarakterler (`echo 'a;b'`) tek parça kalır — yani gerçek
    zincirler yakalanırken düz metin yanlış pozitif üretmez.

    Returns:
        Token listesi; parse edilemezse (kapanmamış tırnak vb.) None.
    """
    lexer = shlex.shlex(cmd_str, posix=True, punctuation_chars=_PUNCTUATION_CHARS)
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"   # \n artık noktalama olarak ele alınıyor
    # SEC-SKILL-P16A-006: shlex varsayılanı `#`'i kelime ortasında da yorum
    # sayıp satırın kalanını siler (`echo a# ; reboot`); sh ise yalnız kelime
    # başındaki `#`'i yorum sayar. Yorum ayrıştırması kapalı: şüpheli fazlalık
    # token (false-positive), kaybolan token'dan (false-negative) iyidir.
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return None


def _command_name(token: str) -> str:
    """Komut konumundaki token'dan çalıştırılabilir adını çıkarır.

    `/bin/rm` → `rm`, `rm${IFS}-rf` → `rm` — yol öneki ve değişken
    genişletmesiyle gizleme denemelerini normalize eder.
    """
    head = _NAME_BOUNDARY_RE.split(token.lower(), maxsplit=1)[0]
    return PurePosixPath(head).name if head else ""


def is_dangerous(cmd_str: str) -> bool:
    """Komutun tehlikeli sayılıp sayılmayacağını belirler.

    Kontroller:
      1. GUARDRAILS.md bash bloklarından türetilen hint words (guardrails_loader)
      2. _EXTRA_DANGEROUS sabit seti

    Komut önce shell noktalama karakterlerinde (`;` `&&` `||` `|` `(` `)` `<`
    `>` backtick, satır sonu) alt komutlara bölünür. **Her alt komutun** ilk
    token'ı her iki kümeye, kalan token'lar _EXTRA_DANGEROUS'a karşı denetlenir.
    Böylece `whoami;reboot`, `printf x$(reboot)` veya `whoami;/bin/rm -rf /`
    gibi metakarakterle gizlenmiş zincirler de TOTP kapısına takılır (SEC-INJ-2).

    Kural: şüphe varsa tehlikeli say (false-negative yerine false-positive tercih edilir).
    """
    if not cmd_str or not cmd_str.strip():
        return False

    # GUARDRAILS.md'den gelen hint words (lazy import — modül başlar başlamaz
    # dosya okunmasın; ilk kullanımda yükle)
    from ..guards.guardrails_loader import load_hint_words
    hint_words = load_hint_words()

    tokens = _tokenize(cmd_str)
    if tokens is None:
        # IMP-FEAT-13: Kapanmamış tırnak vb. shell parse hatası → tehlikeli say.
        # cmd_str.split() fallback atlatma vektörü oluşturabilir; güvenli tarafta kal.
        logger.debug("is_dangerous: shlex parse başarısız (muhtemelen kapanmamış tırnak) → tehlikeli sayılıyor")
        return True

    at_command_start = True   # sıradaki token bir komut adı mı?
    for tok in tokens:
        if not tok:
            continue

        # Saf noktalama token'ı (`;`, `&&`, `|`, `(` …) → sonrası yeni bir komut
        if all(ch in _PUNCTUATION_CHARS for ch in tok):
            at_command_start = True
            continue

        if at_command_start:
            # SEC-SKILL-P16A-006: `FOO=1 reboot` — önek ataması komut adı
            # değildir; asıl komut ondan sonra gelir.
            if _ASSIGNMENT_RE.match(tok):
                continue
            # `then reboot`, `! reboot` — ayrılmış sözcüğün ardı komut konumudur.
            if tok in _COMMAND_PREFIX_WORDS:
                continue
            # `$X`, `${a}rm`, `/bin/r?` — ad çalışma anında oluşur ve boş/kesik
            # normalize adla hiçbir kümeyle eşleşmez → tehlikeli say.
            if _EXPANSION_CHARS.intersection(tok) or not _command_name(tok):
                logger.debug("is_dangerous: komut adı genişletme içeriyor → %r", tok)
                return True
            # Komut konumu: guardrails hint words + extra dangerous.
            # Hem ham token hem normalize ad denenir — `/bin/rm` → `rm` yakalansın,
            # ama `scripts/git-push-lock.sh` gibi yol içeren hint word'ler de eşleşsin.
            for cand in (tok.lower(), _command_name(tok)):
                if cand and (cand in hint_words or cand in _EXTRA_DANGEROUS):
                    logger.debug("is_dangerous: komut konumu eşleşti → %r", cand)
                    return True
            at_command_start = False
            continue

        # Argüman konumu: extra dangerous (`find . -exec rm {} \;`, `xargs rm`)
        t = tok.lower().lstrip("-")   # --force gibi flag'leri atla
        if t in _EXTRA_DANGEROUS:
            logger.debug("is_dangerous: argüman token eşleşti → %r", t)
            return True

    return False


# SEC-SKILL-P16A-003: ham metinde kelime olarak geçen sudo (`x;sudo id`,
# `/usr/bin/sudo`, `echo sudo`) — şüphe varsa sudo say.
_SUDO_WORD_RE = re.compile(r"\bsudo\b", re.IGNORECASE)


def _sudo_split(cmd_str: str) -> list[str]:
    """Parola enjeksiyonu kararının dayandığı token listesi.

    SEC-SKILL-P16A-006: `is_dangerous` ile AYNI ayrıştırıcıyı (`_tokenize`)
    kullanır; iki ayrı ayrıştırma shell'in gördüğünden farklı sonuç verip kapı
    ile parola kararını birbirinden koparabiliyordu. Parse hatasında ham split.
    """
    tokens = _tokenize(cmd_str)
    return tokens if tokens is not None else cmd_str.split()


def mentions_sudo(cmd_str: str) -> bool:
    """Komut sudo çağırıyor olabilir mi? (SEC-SKILL-P16A-003)

    `_sudo_stdin`'in parola verdiği her komutu kapsar (aynı `_sudo_split`
    listesi) ve onun ötesine geçer: ham metinde ya da noktalama-farkında
    token'larda (`s"u"do` → `sudo`) kelime olarak geçen her sudo da sayılır.
    Yanlış pozitif (`echo sudo`) kabul; bir yanlış negatif yine de parolayı
    vermez, çünkü parola ayrıca `allow_sudo_password` ile açıkça istenmelidir.
    """
    if not cmd_str:
        return False
    if _SUDO_WORD_RE.search(cmd_str) or "sudo" in _sudo_split(cmd_str):
        return True
    tokens = _tokenize(cmd_str) or []
    return any(_SUDO_WORD_RE.search(tok) for tok in tokens)


def _sudo_stdin(cmd_str: str) -> bytes | None:
    """sudo komutu için SYSTEM_PSSWRD'yi döndürür; yoksa veya sudo yoksa None.

    Güvenlik (SEC-SCAN2-D19): Parola string referansı try/finally bloğunda `del`
    ile kaldırılır; Python GC'nin nesneyi mümkün olan en kısa sürede toplaması sağlanır.
    bytearray kullanımı bellekten sıfırlama imkânı tanır.
    """
    if "sudo" not in _sudo_split(cmd_str):
        return None
    from ..config import settings
    pw = settings.system_psswrd.get_secret_value()
    if not pw:
        return None
    try:
        # bytearray ile oluştur; kullanım sonrası sıfırlanabilir
        pw_bytes = bytearray((pw + "\n").encode())
        result = bytes(pw_bytes)
        return result
    finally:
        # Parola string referansını bellekten kaldır
        del pw
        # bytearray içeriğini sıfırla (en iyi çaba — Python tam garanti vermez)
        try:
            pw_bytes[:] = b"\x00" * len(pw_bytes)
        except Exception:
            pass


def _inject_sudo_s(cmd_str: str) -> str:
    """'sudo ' → 'sudo -S ' (zaten -S varsa dokunma)."""
    if "sudo -S" in cmd_str:
        return cmd_str
    return cmd_str.replace("sudo ", "sudo -S ", 1)


async def execute_command(
    cmd_str: str,
    timeout: int = 30,
    cwd: str | Path | None = None,
    *,
    allow_sudo_password: bool = True,
) -> TerminalResult:
    """Shell komutunu çalıştır ve sonucu döndür.

    Args:
        cmd_str:  Çalıştırılacak shell komutu (shell=True — owner tek kullanıcı).
        timeout:  Saniye cinsinden zaman aşımı (varsayılan 30).
        cwd:      Çalışma dizini. None → proje kökü (_PROJECT_ROOT).
        allow_sudo_password: False → sudo içeren komuta SYSTEM_PSSWRD verilmez
                  (SEC-SKILL-P16A-003). Messenger /terminal tehlikeli komutu
                  (sudo dahil) zaten owner TOTP'sinden geçirdiği için varsayılan
                  True; /internal/terminal yalnız komut başına TOTP doğrulandığında
                  True geçer.

    Returns:
        TerminalResult  — stdout (truncated), returncode, timed_out.

    Not:
        Alt süreç ortamından sırlar çıkarılır (`terminal_env`) — servis sırları
        systemd EnvironmentFile ile ortamında taşıdığından `printenv SYSTEM_PSSWRD`
        aksi hâlde parolayı TOTP'siz verirdi (SEC-SKILL-P16A-003).
        stdout ve stderr ayrı toplanır; sudo şifre prompt satırları filtrelenir,
        ardından birleştirilerek döndürülür.
        Çıktı TERMINAL_MAX_OUTPUT_CHARS karakterle sınırlandırılır; uzunsa başına
        truncation uyarısı eklenir.
    """
    work_dir = str(cwd) if cwd is not None else str(_PROJECT_ROOT)

    # sudo içeren komutlarda -S flag ekle ve şifreyi stdin'e pipe et
    stdin_data = _sudo_stdin(cmd_str) if allow_sudo_password else None
    run_cmd = _inject_sudo_s(cmd_str) if stdin_data is not None else cmd_str

    try:
        proc = await asyncio.create_subprocess_shell(
            run_cmd,
            stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=work_dir,
            env=get_terminal_env_filter().filter(os.environ),
        )
    except Exception as exc:
        logger.error("execute_command: süreç başlatılamadı: %s", exc)
        return TerminalResult(
            stdout=f"❌ Komut başlatılamadı: {exc}",
            returncode=-1,
            timed_out=False,
            cwd=work_dir,
        )

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(input=stdin_data), timeout=timeout
        )
        timed_out = False
        returncode = proc.returncode if proc.returncode is not None else -1
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        logger.warning("execute_command: zaman aşımı (%ds) — %r", timeout, cmd_str[:80])
        return TerminalResult(
            stdout=f"⏱️ Komut {timeout} saniyede tamamlanamadı ve durduruldu.",
            returncode=-1,
            timed_out=True,
            cwd=work_dir,
        )

    out = stdout_bytes.decode(errors="replace") if stdout_bytes else ""
    err = stderr_bytes.decode(errors="replace") if stderr_bytes else ""
    # IMP-DESK-2: sudo şifre prompt satırlarını gizle — büyük/küçük harf bağımsız
    # 'password', '[sudo]', 'sudo' içeren tüm satırlar filtrelenir (parola sızdırma önlemi)
    err_clean = "\n".join(
        line for line in err.splitlines()
        if not any(kw in line.lower() for kw in ("password", "[sudo]", "sudo"))
    )
    raw = (out + ("\n" + err_clean if err_clean else "")).strip()
    output = _truncate_output(raw)

    logger.info(
        "execute_command: returncode=%d, çıktı=%d karakter — %r",
        returncode, len(output), cmd_str[:80],
    )
    return TerminalResult(stdout=output, returncode=returncode, timed_out=False, cwd=work_dir)


def _truncate_output(text: str) -> str:
    """Çıktıyı TERMINAL_MAX_OUTPUT_CHARS ile sınırlandırır; uzunsa uyarı ekler.

    IMP-FEAT-7: Yalnızca kuyruk yerine başlangıç + son stratejisi — hata başlığı kaybolmaz.
    İlk N/2 karakter + [KIRPILDI] + son N/2 karakter.
    """
    if len(text) <= TERMINAL_MAX_OUTPUT_CHARS:
        return text
    half = TERMINAL_MAX_OUTPUT_CHARS // 2
    separator = f"\n\n[⚠️ Çıktı uzun — {len(text)} karakter, başı ve sonu gösteriliyor]\n\n"
    return text[:half] + separator + text[-half:]
