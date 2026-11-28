"""RCC-FILES-1 — `/remote-cc/*` dosya aktarımı iş mantığı (yaz/oku/listele).

Uzak makinedeki Claude Code'un 99-root'a dosya **gönderebilmesi** ve
99-root'tan dosya **alabilmesi** için gereken tüm dosya sistemi mantığı burada
yaşar. HTTP/JSON/base64/scope/audit katmanı `routers/remote_cc/_tools_files.py`
içindedir (bağımlılık yönü: Router → Features; bu modül router katmanından
hiçbir şey import etmez, kendi `RemoteCcFileError`'ını fırlatır — tool katmanı
onu `RemoteCcToolError`'a çevirir).

Bu modül **bytes** ile çalışır; base64 bir taşıma detayıdır ve bilinçli olarak
tool katmanında bırakılmıştır.

Neden `features/file_upload.py` yeniden kullanılmadı: o modül Telegram/web
sohbetinin **etkileşimli** akışıdır (owner butonlarla proje + dizin seçer,
`pending_upload_dir` oturum state'i, messenger medya hattı) ve owner'ın seçtiği
HER dizine (yalnızca sistem-kritik denylist hariç) yazabilir. Uzaktan
çağrılabilen bu yüzeyde ne oturum ne insan onayı var — bu yüzden model tersine
çevrildi: **yalnızca açıkça adlandırılmış köklerin içi** erişilebilir.

Güvenlik modeli (katmanlı, hepsi zorunlu):
  1. **Adlandırılmış kök zorunluluğu** — istemci mutlak yol GÖNDEREMEZ; yalnızca
     `root` adı + köke göreli yol gönderir (`RemoteCcFileRootRegistry`).
     Varsayılan tek kök `inbox` → `<data_dir>/remote_cc_files/` (kum havuzu);
     ek kökler yalnızca `REMOTE_CC_FILES_ROOTS` ile owner tarafından açılır,
     `:ro` son eki ile salt-okunur işaretlenebilir.
  2. **Kök içi hapsetme** — çözümlenen yol `Path.resolve()` sonrası kökün altında
     değilse reddedilir (`features/backup/_file_exporter.py`'nin
     `is_relative_to` deseni, GUARDRAILS KAT-57).
  3. **Symlink reddi** — göreli yolun HER bileşeni tek tek `is_symlink()` ile
     kontrol edilir; kökün içinden dışarı bakan bir link `resolve()` sonrası
     (2) tarafından da yakalanır, bu iki katman bilerek üst üstedir.
  4. **Bileşen + ad denylist'i** — `.git`, `.ssh`, `.claude`, `browser_sessions`,
     `claude_sessions`, `conv_history` gibi dizinler ve ham günlükler (`*.log*`,
     SEC-SKILL-P16A-020: maskeyi yalnız `logs` aracı uygular) ile
     `.env*`, `id_rsa*`, `*.pem`, `*.db`, `*.99rb` gibi adlar HİÇBİR kökte
     okunamaz/yazılamaz/listelenemez (kök yanlış yapılandırılsa bile).
  4b. **Yazma-özel denylist (RCC-AGENTFILE-1)** — `CLAUDE.md`,
     `.claude-routes.json`, `active_context.json`, `BACKLOG.md`,
     `GUARDRAILS.md` gibi kök ajanın TALİMAT yüzeyini oluşturan dosyalara
     `file_put` ile yazılamaz (okuma serbesttir). Gerekçe:
     `_WRITE_DENIED_NAME_PATTERNS` yorumunda. Executor'ın okuduğu talimat adları
     (AGENTS.md/GEMINI.md/.cursorrules, `*BACKLOG.md`, EXECUTORS_COMMENTS.md,
     `.executor/`, `.cursor/`) `backlog_executor/instruction_inputs.py`'den türetilir
     (SEC-SKILL-P16A-019).
  5. **Mutlak denylist** — `/etc`, `/root`, `/var/lib` … altındaki bir kök
     yapılandırılmışsa yükleme anında düşürülür (log'a uyarı).
  6. **Boyut sınırı** — çağrı başına `REMOTE_CC_FILES_MAX_BYTES` (varsayılan
     8 MiB). Daha büyük dosyalar `offset`/`append` ile parça parça taşınır.
  7. **Ana anahtar: scope** — `files:read`/`files:write` yalnızca
     `REMOTE_CC_ALLOWED_SCOPES`'ta varsa token'a verilebilir; varsayılan boş
     olduğu için bu yetenek yapılandırma yapılmadan tamamen kapalıdır.

Yazma daima 0600, dizinler 0700 ile açılır; çalıştırma biti hiçbir zaman
verilmez. Tam dosya yazımı `os.replace` ile atomiktir (yarım dosya bırakmaz).
"""
from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import logging
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from ...config import settings
from ...security.system_paths import is_system_critical
from ..backlog_executor.instruction_inputs import INSTRUCTION_DIR_COMPONENTS, INSTRUCTION_FILE_PATTERNS

logger = logging.getLogger(__name__)

# Yerleşik kum havuzu kökü — yapılandırma gerekmeden çalışır, yoksa oluşturulur.
BUILTIN_ROOT_NAME = "inbox"
_BUILTIN_ROOT_SUBDIR = "remote_cc_files"

_ROOT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_MAX_COMPONENT_LEN = 255

# Göreli yolun HİÇBİR bileşeni bunlardan biri olamaz (dizin adı olarak da).
_DENIED_COMPONENTS: frozenset[str] = frozenset({
    ".git", ".ssh", ".gnupg", ".aws", ".claude", ".config",
    # SEC-SKILL-P16A-020: oturum çerezi / konuşma geçmişi depoları. Proje kökünü kapsayan
    # bir kök yapılandırılırsa `data/` altındaki bu dizinler tek `file_get` ile okunurdu.
    "browser_sessions", "claude_sessions", "conv_history",
})

# Göreli yolun HİÇBİR bileşeni bu kalıplarla eşleşemez (küçük harfe indirgenmiş).
# Sızdırılması en pahalı dosyalar: sırlar, anahtarlar, veritabanları, yedekler.
_DENIED_NAME_PATTERNS: tuple[str, ...] = (
    ".env", ".env.*", "*.env",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
    "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "*.kdbx",
    ".netrc", ".pgpass", ".htpasswd", "known_hosts", "authorized_keys",
    "credentials", "credentials.*",
    "*.db", "*.db-wal", "*.db-shm", "*.sqlite", "*.sqlite3",
    "*.99rb",            # /export yedeği — env scope'unda .env içerebilir
    "secret_*",
    # SEC-SKILL-P16A-020: ham günlükler (`outputs/logs/*.log`, `app.log.1` … döndürülmüş
    # yedekler). `logs` aracı bunları `LogRedactor`'dan geçirir; `file_get` geçirmez ve
    # günlüklerde gerçek sırlar bulundu (bkz. `log_access.py` başlığı) — maskeyi
    # atlamasın diye günlük dosyalarına dosya aktarımından hiç erişilmez.
    "*.log", "*.log.*",
)

# RCC-AGENTFILE-1 — YALNIZCA YAZMAYA kapalı: kök ajanın talimat yüzeyi.
#
# Mevcut denylist tamamen okuma odaklı yazılmıştı ("sızdırılması pahalı
# dosyalar"); yazma tarafında hiçbir ek kural yoktu. Yazılabilir bir kök
# proje köküne bakacak şekilde yapılandırıldığında (`REMOTE_CC_FILES_ROOTS`)
# uzak bir istemci tek `file_put` çağrısıyla:
#   - `CLAUDE.md`'yi yeniden yazıp Bridge'in HER `/query`'de gönderdiği sistem
#     promptunu (KESİN YASAKLAR bloğu dahil) değiştirebilir,
#   - `.claude-routes.json` / `active_context.json` ile init_prompt'a serbest
#     metin sokabilir,
#   - `BACKLOG.md`'ye madde ekleyip backlog executor'a keyfi görev
#     çalıştırtabilir,
#   - `GUARDRAILS.md`'yi budayıp yasaklı komut listesini boşaltabilir.
# Hepsi kod çalıştırma yetkisi olmayan bir token'la, sessizce.
#
# OKUMA bilerek serbest bırakıldı: uzak ajanın proje kurallarını okuması
# meşru ve zararsız bir ihtiyaçtır — kapatılan yalnızca yazma yönüdür.
# `.claude/` dizini zaten `_DENIED_COMPONENTS` ile her iki yönde de kapalı.
_WRITE_DENIED_NAME_PATTERNS: tuple[str, ...] = (
    "claude.md", "claude.local.md",   # Bridge init_prompt'unun kendisi
    "guardrails.md",                  # guards/guardrails_loader.py'nin okuduğu yasak listesi
    "backlog.md",                     # backlog executor'ın çalıştırdığı görev listesi
    "agent.md", "memory.md",          # ajanın hedef/karar bağlamı
    ".claude-routes.json",            # init_prompt'a giren dosya haritası
    "active_context.json",            # init_prompt'a giren serbest metin (bkz. server.js)
    ".mcp.json", "*.mcp.json",        # MCP sunucu tanımı → yeni tool yüzeyi açar
    # SEC-SKILL-P16A-019: yukarıdaki elle tutulan liste executor'ın gerçek girdilerinden
    # ayrışmıştı (AGENTS.md/GEMINI.md, `*BACKLOG.md` varyantları, EXECUTORS_COMMENTS.md …).
    # Executor'ın okuduğu talimat adları tek kaynaktan türetilir; parite testi korur.
    *INSTRUCTION_FILE_PATTERNS,
)

# SEC-SKILL-P16A-019 — yolun HERHANGİ bir bileşeni bunlardan biriyse yazma kapalı
# (`.executor/worktree-hook` çalıştırılan betiktir, `.cursor/rules` Cursor talimatıdır).
_WRITE_DENIED_COMPONENTS: frozenset[str] = INSTRUCTION_DIR_COMPONENTS


class RemoteCcFileError(Exception):
    """Beklenen (istemci kaynaklı) dosya işlemi hatası.

    `code` makine tarafından okunabilir kısa tanımlayıcı (`unknown_root`,
    `path_denied`, …); `message` istemciye gösterilmesi güvenli metin.
    Tool katmanı bunu `RemoteCcToolError`'a birebir çevirir.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class RemoteCcFileRoot:
    """Adlandırılmış, çözümlenmiş bir kök dizin."""
    name: str
    path: Path          # her zaman resolve() edilmiş mutlak yol
    writable: bool
    auto_create: bool   # yalnızca yerleşik `inbox` — yapılandırılan kökler sessizce oluşturulmaz


class RemoteCcFileRootRegistry:
    """`REMOTE_CC_FILES_ROOTS` + yerleşik `inbox` → ad↦kök haritası (SRP).

    CSV biçimi: `ad:/mutlak/yol[:ro]` — virgülle ayrılmış. `:ro` son eki kökü
    salt-okunur yapar (yalnızca `file_get`/`file_list`). Aynı adı yeniden
    tanımlamak yerleşik `inbox`'ı override eder (owner kum havuzunu başka bir
    yere taşımak isterse tek yol budur).

    Geçersiz girdiler (kötü ad, göreli yol, mutlak denylist içi) yüklenmez ve
    uyarı loglanır — tek bir yazım hatası tüm özelliği kırmasın diye istisna
    fırlatılmaz.
    """

    def _builtin(self) -> RemoteCcFileRoot:
        return RemoteCcFileRoot(
            name=BUILTIN_ROOT_NAME,
            path=(settings.resolved_data_dir / _BUILTIN_ROOT_SUBDIR).resolve(),
            writable=True,
            auto_create=True,
        )

    @staticmethod
    def _parse_entry(entry: str) -> tuple[str, str, bool] | None:
        """`ad:/yol[:ro]` → (ad, yol, writable); ayrıştırılamazsa None."""
        parts = entry.split(":")
        if len(parts) < 2:
            return None
        name = parts[0].strip()
        flag = parts[-1].strip().lower()
        if len(parts) >= 3 and flag in ("ro", "rw"):
            raw_path = ":".join(parts[1:-1]).strip()
            writable = flag == "rw"
        else:
            raw_path = ":".join(parts[1:]).strip()
            writable = True
        if not name or not raw_path:
            return None
        return name, raw_path, writable

    @staticmethod
    def _is_denied_location(resolved: Path) -> bool:
        # Kök yapılandırması dosya sistemi köküne ya da sistem-kritik bir dizine düşerse yok sayılır.
        return resolved == Path(resolved.anchor) or is_system_critical(resolved)

    def all(self) -> list[RemoteCcFileRoot]:
        """Tüm geçerli kökler — yerleşik `inbox` ilk sırada, sonra yapılandırılanlar."""
        roots: dict[str, RemoteCcFileRoot] = {}
        builtin = self._builtin()
        roots[builtin.name] = builtin

        for entry in settings.remote_cc_files_roots.split(","):
            entry = entry.strip()
            if not entry:
                continue
            parsed = self._parse_entry(entry)
            if parsed is None:
                logger.warning("remote_cc files: kök girdisi ayrıştırılamadı: %r", entry)
                continue
            name, raw_path, writable = parsed
            if not _ROOT_NAME_RE.match(name):
                logger.warning("remote_cc files: geçersiz kök adı: %r (izin: a-z0-9_-)", name)
                continue
            candidate = Path(raw_path).expanduser()
            if not candidate.is_absolute():
                logger.warning("remote_cc files: kök yolu mutlak olmalı: %r", raw_path)
                continue
            resolved = candidate.resolve()
            if self._is_denied_location(resolved):
                logger.warning("remote_cc files: kök yasaklı konumda, yok sayıldı: %s", resolved)
                continue
            roots[name] = RemoteCcFileRoot(
                name=name, path=resolved, writable=writable, auto_create=False,
            )
        return list(roots.values())

    def get(self, name: str) -> RemoteCcFileRoot:
        for root in self.all():
            if root.name == name:
                return root
        raise RemoteCcFileError(
            "unknown_root",
            f"Bilinmeyen kök: {name!r}. Geçerli kökler için `file_roots` tool'unu çağır.",
        )

    def require_writable(self, name: str) -> RemoteCcFileRoot:
        root = self.get(name)
        if not root.writable:
            raise RemoteCcFileError("root_not_writable", f"{name!r} kökü salt-okunur.")
        return root


class RemoteCcPathPolicy:
    """Kök + göreli yol → güvenli mutlak yol (SRP: yalnızca yol güvenliği).

    Hiçbir dosya sistemi değişikliği yapmaz; yalnızca doğrular ve çözümler.
    """

    @staticmethod
    def _check_component(part: str) -> None:
        lowered = part.lower()
        if lowered in _DENIED_COMPONENTS:
            raise RemoteCcFileError("path_denied", f"Yasaklı dizin/ad bileşeni: {part!r}")
        for pattern in _DENIED_NAME_PATTERNS:
            if fnmatch.fnmatch(lowered, pattern):
                raise RemoteCcFileError(
                    "path_denied", f"Yasaklı dosya adı kalıbı ({pattern}): {part!r}",
                )

    @staticmethod
    def _check_write_target(part: str) -> None:
        """RCC-AGENTFILE-1 — ajan talimat dosyalarına YAZMAYI reddeder (okuma serbest)."""
        lowered = part.lower()
        if lowered in _WRITE_DENIED_COMPONENTS:
            raise RemoteCcFileError(
                "write_denied",
                f"Ajan talimat dizini uzaktan yazılamaz: {part!r}. Okuma serbesttir.",
            )
        for pattern in _WRITE_DENIED_NAME_PATTERNS:
            if fnmatch.fnmatch(lowered, pattern):
                raise RemoteCcFileError(
                    "write_denied",
                    f"Ajan talimat dosyası uzaktan yazılamaz ({pattern}): {part!r}. "
                    "Okuma serbesttir.",
                )

    def split(self, rel_path: str, *, allow_empty: bool = False) -> tuple[str, ...]:
        """Göreli yolu doğrulanmış bileşenlere ayırır (dosya sistemine dokunmaz)."""
        raw = (rel_path or "").strip()
        if not raw:
            if allow_empty:
                return ()
            raise RemoteCcFileError("invalid_path", "Yol boş olamaz.")
        if "\x00" in raw:
            raise RemoteCcFileError("invalid_path", "Yol NUL baytı içeremez.")
        if raw.startswith("~"):
            raise RemoteCcFileError("invalid_path", "Yol '~' ile başlayamaz.")
        if raw.startswith("/") or PurePosixPath(raw).is_absolute():
            raise RemoteCcFileError("invalid_path", "Yol köke göreli olmalı (mutlak yol kabul edilmez).")

        parts: list[str] = []
        for part in PurePosixPath(raw).parts:
            if part == ".":
                continue
            if part == "..":
                raise RemoteCcFileError("invalid_path", "Yol '..' içeremez.")
            if len(part) > _MAX_COMPONENT_LEN:
                raise RemoteCcFileError("invalid_path", "Yol bileşeni çok uzun (>255).")
            self._check_component(part)
            parts.append(part)

        if not parts and not allow_empty:
            raise RemoteCcFileError("invalid_path", "Yol boş olamaz.")
        return tuple(parts)

    def resolve(
        self,
        root: RemoteCcFileRoot,
        rel_path: str,
        *,
        allow_empty: bool = False,
        for_write: bool = False,
    ) -> Path:
        """Kök içinde güvenli mutlak yolu döndürür.

        Sıra önemli: önce bileşen doğrulaması (`..`, denylist), sonra bileşen
        bazlı symlink reddi, en son `resolve()` + kök hapsi.

        `for_write=True` (RCC-AGENTFILE-1) ek olarak hedef dosya adını
        `_WRITE_DENIED_NAME_PATTERNS`'e karşı kontrol eder — yalnızca yazma
        yolundaki çağıran (`RemoteCcFileService.write`) bunu geçer.
        """
        parts = self.split(rel_path, allow_empty=allow_empty)
        if for_write:
            # Talimat DİZİNLERİ yolun her bileşeninde aranır (`.executor/…`); dosya adı
            # kalıpları yalnızca hedef dosyaya uygulanır.
            for part in parts:
                if part.lower() in _WRITE_DENIED_COMPONENTS:
                    self._check_write_target(part)
            if parts:
                self._check_write_target(parts[-1])

        cursor = root.path
        for part in parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise RemoteCcFileError(
                    "symlink_denied", f"Sembolik link üzerinden erişim yasak: {part!r}",
                )

        resolved = cursor.resolve()
        if resolved != root.path and not resolved.is_relative_to(root.path):
            logger.warning(
                "remote_cc files: kök dışına çıkma girişimi engellendi: root=%s rel=%r → %s",
                root.name, rel_path, resolved,
            )
            raise RemoteCcFileError("path_denied", "Çözümlenen yol kök dizinin dışında.")
        return resolved


@dataclass(frozen=True)
class FileWriteResult:
    root: str
    path: str
    abs_path: str
    mode: str
    bytes_written: int
    total_size: int
    sha256: str


@dataclass(frozen=True)
class FileReadResult:
    root: str
    path: str
    abs_path: str
    offset: int
    bytes_returned: int
    total_size: int
    eof: bool
    data: bytes
    sha256_chunk: str
    sha256_file: str | None
    modified_at: str


class RemoteCcFileService:
    """Kök-güvenli dosya yaz/oku/listele orkestrasyonu (SRP).

    Bloklayan tüm dosya sistemi işleri `asyncio.to_thread` ile event loop'un
    dışında çalışır — 8 MiB'lik bir yazımın webhook/chat trafiğini bekletmemesi
    için.
    """

    def __init__(
        self,
        roots: RemoteCcFileRootRegistry | None = None,
        policy: RemoteCcPathPolicy | None = None,
    ) -> None:
        self._roots = roots or RemoteCcFileRootRegistry()
        self._policy = policy or RemoteCcPathPolicy()

    # ── kökler ────────────────────────────────────────────────────
    def roots_info(self) -> list[dict]:
        return [
            {
                "name": r.name,
                "path": str(r.path),
                "writable": r.writable,
                "exists": r.path.is_dir(),
            }
            for r in self._roots.all()
        ]

    def _ensure_root_dir(self, root: RemoteCcFileRoot) -> None:
        if root.path.is_dir():
            return
        if not root.auto_create:
            raise RemoteCcFileError(
                "root_missing", f"{root.name!r} kökünün dizini yok: {root.path}",
            )
        root.path.mkdir(parents=True, exist_ok=True, mode=0o700)

    # ── yazma ─────────────────────────────────────────────────────
    async def write(self, root_name: str, rel_path: str, data: bytes, mode: str) -> FileWriteResult:
        root = self._roots.require_writable(root_name)
        dest = self._policy.resolve(root, rel_path, for_write=True)
        return await asyncio.to_thread(self._write_sync, root, dest, rel_path, data, mode)

    def _write_sync(
        self, root: RemoteCcFileRoot, dest: Path, rel_path: str, data: bytes, mode: str,
    ) -> FileWriteResult:
        self._ensure_root_dir(root)
        if dest == root.path:
            raise RemoteCcFileError("invalid_path", "Kök dizinin kendisine yazılamaz.")
        if dest.exists() and not dest.is_file():
            raise RemoteCcFileError("not_a_file", "Hedef bir dosya değil (dizin/özel dosya).")
        if mode == "create" and dest.exists():
            raise RemoteCcFileError(
                "file_exists", "Dosya zaten var — üzerine yazmak için mode='overwrite' kullan.",
            )
        if mode == "append" and not dest.exists():
            raise RemoteCcFileError("not_found", "append modu mevcut bir dosya gerektirir.")

        try:
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if mode == "append":
                with open(dest, "ab") as f:
                    f.write(data)
            else:
                # Atomik yazım — yarım dosya asla görünmez.
                tmp = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.part"
                try:
                    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                        f.write(data)
                    os.replace(tmp, dest)
                finally:
                    tmp.unlink(missing_ok=True)
            os.chmod(dest, 0o600)
            total_size = dest.stat().st_size
        except RemoteCcFileError:
            raise
        except OSError as exc:
            logger.warning("remote_cc files: yazma hatası %s: %s", dest, exc)
            raise RemoteCcFileError("io_error", f"Dosya yazılamadı: {exc.strerror or exc}") from exc

        logger.info(
            "remote_cc files: yazıldı root=%s path=%r mode=%s bytes=%d total=%d",
            root.name, rel_path, mode, len(data), total_size,
        )
        return FileWriteResult(
            root=root.name,
            path="/".join(self._policy.split(rel_path)),
            abs_path=str(dest),
            mode=mode,
            bytes_written=len(data),
            total_size=total_size,
            sha256=hashlib.sha256(data).hexdigest(),
        )

    # ── okuma ─────────────────────────────────────────────────────
    async def read(self, root_name: str, rel_path: str, offset: int, max_bytes: int) -> FileReadResult:
        root = self._roots.get(root_name)
        src = self._policy.resolve(root, rel_path)
        return await asyncio.to_thread(self._read_sync, root, src, rel_path, offset, max_bytes)

    def _read_sync(
        self, root: RemoteCcFileRoot, src: Path, rel_path: str, offset: int, max_bytes: int,
    ) -> FileReadResult:
        if not src.exists():
            raise RemoteCcFileError("not_found", f"Dosya bulunamadı: {rel_path}")
        if not src.is_file():
            raise RemoteCcFileError("not_a_file", "Hedef bir dosya değil (dizin/özel dosya).")

        try:
            stat = src.stat()
            total_size = stat.st_size
            if offset > total_size:
                raise RemoteCcFileError(
                    "offset_out_of_range", f"offset ({offset}) dosya boyutundan ({total_size}) büyük.",
                )
            with open(src, "rb") as f:
                f.seek(offset)
                data = f.read(max_bytes)
            # Tam dosya tek çağrıda döndüyse bütünlük için dosya özeti de verilir;
            # parçalı okumada her parçada tüm dosyayı yeniden hash'lemek pahalı olurdu.
            whole_file = offset == 0 and len(data) >= total_size
            sha_file = hashlib.sha256(data).hexdigest() if whole_file else None
        except RemoteCcFileError:
            raise
        except OSError as exc:
            logger.warning("remote_cc files: okuma hatası %s: %s", src, exc)
            raise RemoteCcFileError("io_error", f"Dosya okunamadı: {exc.strerror or exc}") from exc

        logger.info(
            "remote_cc files: okundu root=%s path=%r offset=%d bytes=%d total=%d",
            root.name, rel_path, offset, len(data), total_size,
        )
        return FileReadResult(
            root=root.name,
            path="/".join(self._policy.split(rel_path)),
            abs_path=str(src),
            offset=offset,
            bytes_returned=len(data),
            total_size=total_size,
            eof=offset + len(data) >= total_size,
            data=data,
            sha256_chunk=hashlib.sha256(data).hexdigest(),
            sha256_file=sha_file,
            modified_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        )

    # ── listeleme ─────────────────────────────────────────────────
    async def list_dir(self, root_name: str, rel_path: str, recursive: bool, limit: int) -> dict:
        root = self._roots.get(root_name)
        base = self._policy.resolve(root, rel_path, allow_empty=True)
        return await asyncio.to_thread(self._list_sync, root, base, recursive, limit)

    def _list_sync(self, root: RemoteCcFileRoot, base: Path, recursive: bool, limit: int) -> dict:
        if not base.exists():
            if base == root.path and root.auto_create:
                return {"root": root.name, "path": "", "entries": [], "truncated": False}
            raise RemoteCcFileError("not_found", "Dizin bulunamadı.")
        if not base.is_dir():
            raise RemoteCcFileError("not_a_dir", "Hedef bir dizin değil.")

        try:
            candidates = sorted(base.rglob("*") if recursive else base.iterdir())
        except OSError as exc:
            raise RemoteCcFileError("io_error", f"Dizin listelenemedi: {exc.strerror or exc}") from exc

        entries: list[dict] = []
        truncated = False
        for item in candidates:
            if len(entries) >= limit:
                truncated = True
                break
            if item.is_symlink():
                continue                       # symlink'ler hiç gösterilmez (erişilemiyorlar zaten)
            try:
                rel_parts = item.relative_to(root.path).parts
                self._policy.split("/".join(rel_parts))
            except (RemoteCcFileError, ValueError):
                continue                       # denylist'e takılan girdi listelenmez de
            try:
                stat = item.stat()
            except OSError:
                continue
            entries.append({
                "name": item.name,
                "path": "/".join(rel_parts),
                "type": "dir" if item.is_dir() else "file",
                "size": stat.st_size if item.is_file() else None,
                "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
            })

        return {
            "root": root.name,
            "path": "/".join(base.relative_to(root.path).parts) if base != root.path else "",
            "entries": entries,
            "truncated": truncated,
        }


_service: RemoteCcFileService | None = None


def get_remote_cc_file_service() -> RemoteCcFileService:
    """Singleton erişim — `get_remote_cc_gate_service()` ile aynı desen."""
    global _service
    if _service is None:
        _service = RemoteCcFileService()
    return _service


__all__ = [
    "BUILTIN_ROOT_NAME",
    "FileReadResult",
    "FileWriteResult",
    "RemoteCcFileError",
    "RemoteCcFileRoot",
    "RemoteCcFileRootRegistry",
    "RemoteCcFileService",
    "RemoteCcPathPolicy",
    "get_remote_cc_file_service",
]
