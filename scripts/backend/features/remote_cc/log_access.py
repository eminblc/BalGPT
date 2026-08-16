"""RCC-DIAG-1 — `/remote-cc/*` uzaktan log okuma iş mantığı (allowlist + maskeleme).

Uzak makinedeki Claude Code'un "99-root'ta bir şey çöktü mü, neden?" sorusunu
kendi başına cevaplayabilmesi için gereken log okuma mantığı burada yaşar.
HTTP/JSON/scope/audit katmanı `routers/remote_cc/_tools_diagnostics.py`
içindedir (bağımlılık yönü: Router → Features; bu modül router katmanından
hiçbir şey import etmez, kendi `RemoteCcLogError`'ını fırlatır).

`file_transfer.py`'nin **adlandırılmış kök** modeliyle aynı gerekçe, daha da
dar bir biçimi: istemci yol GÖNDEREMEZ, yalnızca bilinen bir log dosyasının
**adını** seçer (`LogFileRegistry`). `../`, mutlak yol, symlink diye bir kavram
bu yüzeyde hiç yok — ad allowlist'te yoksa istek reddedilir.

──────────────────────────────────────────────────────────────────────
GÜVENLİK — neden maskeleme ZORUNLU (ölçülmüş, varsayılmamış)
──────────────────────────────────────────────────────────────────────
2026-08-13'te bu özellik yazılmadan önce mevcut `outputs/logs/` içeriği
gerçek sır kalıplarına karşı tarandı. `logging_config.py::SensitiveHeaderFilter`
YALNIZCA üç şeyi maskeliyor: `x-api-key` / `authorization` header değerleri ve
URL'ye gömülü Telegram bot token'ları. Onun ağının DIŞINDA kalan, diskte
**açık metin** duran gerçek sırlar bulundu:

  * `root_actions.log` — `git remote -v` çıktısında
    `https://<kullanıcı>:github_pat_<gerçek>@github.com/...` (Bash tool çıktısı
    ham olarak yazılıyor)
  * `root_actions.log` — `docker exec ... env | grep POSTGRES` çıktısında
    `POSTGRES_PASSWORD=<gerçek>`
  * `remote_audit.log` — `pty_stdin` denetimi web PTY terminaline yazılan HER
    satırı kaydediyor; içinde `MINIO_ROOT_PASSWORD=<46 karakter gerçek sır>` ve
    `export GITHUB_ACCESS_TOKEN=<gerçek>` satırları var

Yani "log okuma yetkisi" maskeleme olmadan **doğrudan sır okuma yetkisine**
dönüşürdü. `LogRedactor` bu yüzden opsiyonel bir konfor değil, bu tool'un
varlık şartıdır ve kapatılamaz (parametresi yoktur).

İYİ HABER (aynı tarama): TOTP kodları loglanmıyor — `totp` yakınındaki 6
haneli eşleşmelerin hepsi `sender=<telefon>` alanının rakamlarıydı, kodun
kendisi hiçbir yerde yazılmıyor.

**Sıra kritik:** satır önce maskelenir, SONRA `grep`/`level` süzgecinden
geçer. Tersi olsaydı `grep` bir **sır kehanetine** dönüşürdü — istemci
`grep="sk-ant-abc"` gönderip eşleşme olup olmadığına bakarak maskelenmiş bir
sırrı karakter karakter kurtarabilirdi. Maskelenmiş metin üzerinde arama
yapıldığı için bu kanal kapalıdır (bkz. `RemoteCcLogService._collect`).

Maskeleme yanlış-pozitif verebilir (ör. `"secret_feature_enabled": false` →
değer maskelenir). Bu bilinçli bir denge: okunabilirlik kaybı geri
alınabilir, sızan sır geri alınamaz. `$VAR` / `${VAR}` biçimindeki env
referansları ve `true/false/null/-` gibi anlamsız değerler maskelenmez —
gerçek sır olamayacakları için (bkz. `_SAFE_VALUES`).
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ...logging_config import LOG_DIR

logger = logging.getLogger(__name__)

# Geriye doğru taramada okunacak azami bayt — 59 MB'lık root_actions.log'un
# tamamı asla belleğe alınmaz. Süzgece uyan satır bulunamazsa tarama burada
# durur ve sonuç `scan_truncated: true` ile işaretlenir (sessiz kesme yok).
_MAX_SCAN_BYTES = 16 * 1024 * 1024
_READ_CHUNK = 256 * 1024

# Satır başına ve yanıt başına üst sınır — root_actions.log satırları tek
# başına megabaytlarca olabiliyor (tam Bash çıktısı gömülü).
MAX_LINE_CHARS = 4000
MAX_TOTAL_CHARS = 400_000

# Tool katmanının param şemasıyla paylaşılan `lines` üst sınırı.
MAX_LINES_LIMIT = 2000


class RemoteCcLogError(Exception):
    """Beklenen (istemci kaynaklı) log okuma hatası.

    `code` makine tarafından okunabilir kısa tanımlayıcı (`unknown_log`,
    `log_missing`, …); `message` istemciye gösterilmesi güvenli metin.
    Tool katmanı bunu `RemoteCcToolError`'a birebir çevirir.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ══════════════════════════════════════════════════════════════════
# LogRedactor — sır maskeleme (SRP: yalnızca metin temizleme)
# ══════════════════════════════════════════════════════════════════


# `LogRedactor` 2026-08-16'da `backend/security/secret_redactor.py`'ye TAŞINDI.
#
# Sebep: aynı desen artık YAZMA yolunda da uygulanıyor (`store/message_logger.py`
# ve Bridge'in `_redact.js`'i). Desen burada kalsaydı Store katmanı Features
# katmanından import etmek zorunda kalırdı — bağımlılık yönü kuralının
# (`Router → Guards → Features → Store`) tersi. Ayrıntılı gerekçe o modülün
# docstring'inde.
#
# İsim burada YENİDEN DIŞA VERİLİR: `routers/remote/_logs.py`, `health.py` ve
# testler `from .log_access import LogRedactor` yazıyor; taşınma onların
# hiçbirini kırmamalı.
from ...security.secret_redactor import LogRedactor  # noqa: F401  (yeniden dışa verim)


# ══════════════════════════════════════════════════════════════════
# LogFileRegistry — ad ↦ dosya allowlist'i (SRP: yalnızca çözümleme)
# ══════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class LogFileInfo:
    name: str
    path: Path
    exists: bool
    size_bytes: int
    modified_at: str | None
    sensitive: bool
    description: str


class LogFileRegistry:
    """Okunabilir log dosyalarının sabit allowlist'i.

    `logging_config.py`'nin handler tablosu + logging altyapısı dışında yazılan
    iki dosya (`root_actions.log`, `reviewer_parse_errors.log`). İstemci bu
    adların dışına çıkamaz; yol birleştirme `LOG_DIR / f"{name}.log"` ile
    ad üzerinden yapılır, istemci dizesi yola HİÇ girmez.

    `sensitive=True` olanlar ham komut/stdin içeriği taşır — maskeleme her
    dosyada aynı şekilde uygulanır, bayrak yalnızca istemciye "burada sır
    yoğunluğu yüksek" sinyali verir.
    """

    # ad → (açıklama, hassas mı)
    _FILES: dict[str, tuple[str, bool]] = {
        "app":                   ("Genel uygulama logu (INFO+)", False),
        "error":                 ("Yalnızca ERROR+ — çökme teşhisinin ilk durağı", False),
        "webhook":               ("WhatsApp/Telegram webhook gelen-giden (DEBUG+)", False),
        "bridge":                ("Claude Code Bridge çağrıları (DEBUG+)", False),
        "media":                 ("Medya indirme/yükleme (DEBUG+)", False),
        "history":               ("Oturum açılış/kapanış ve özetler (INFO+)", False),
        "security":              ("Güvenlik olayları: TOTP hataları, kilitler (WARNING+)", False),
        "desktop":               ("Desktop/terminal endpoint çağrıları (DEBUG+)", True),
        "remote_audit":          ("Remote web oturum + PTY stdin denetimi", True),
        "remote_cc":             ("/remote-cc/* isteklerinin tamamı (RCC-6)", False),
        "root_actions":          ("Bridge tool çağrıları — ham komut ve çıktı", True),
        "reviewer_parse_errors": ("Kod inceleyici ayrıştırma hataları", False),
    }

    # Rotasyon: app.log.1 … app.log.10 (logging_config backupCount=10)
    MAX_ROTATION = 10

    def names(self) -> list[str]:
        return sorted(self._FILES)

    def resolve(self, name: str, rotation: int = 0) -> Path:
        """Ad + rotasyon indeksi → mutlak yol. Ad allowlist'te değilse hata."""
        if name not in self._FILES:
            raise RemoteCcLogError(
                "unknown_log",
                f"Bilinmeyen log adı: {name!r}. Geçerli adlar: {', '.join(self.names())}",
            )
        if not 0 <= rotation <= self.MAX_ROTATION:
            raise RemoteCcLogError(
                "invalid_rotation", f"rotation 0..{self.MAX_ROTATION} aralığında olmalı.",
            )
        suffix = ".log" if rotation == 0 else f".log.{rotation}"
        return LOG_DIR / f"{name}{suffix}"

    def is_sensitive(self, name: str) -> bool:
        return self._FILES.get(name, ("", False))[1]

    def info(self, name: str, rotation: int = 0) -> LogFileInfo:
        path = self.resolve(name, rotation)
        description, sensitive = self._FILES[name]
        try:
            stat = path.stat()
            return LogFileInfo(
                name=name, path=path, exists=True, size_bytes=stat.st_size,
                modified_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                sensitive=sensitive, description=description,
            )
        except OSError:
            return LogFileInfo(
                name=name, path=path, exists=False, size_bytes=0, modified_at=None,
                sensitive=sensitive, description=description,
            )

    def catalog(self) -> list[dict]:
        """Tüm allowlist girdilerinin durumu — istemcinin keşif çağrısı için."""
        out = []
        for name in self.names():
            i = self.info(name)
            out.append({
                "name": i.name,
                "description": i.description,
                "sensitive": i.sensitive,
                "exists": i.exists,
                "size_bytes": i.size_bytes,
                "modified_at": i.modified_at,
            })
        return out


# ══════════════════════════════════════════════════════════════════
# LogLineFilter — seviye / metin / zaman süzgeci (SRP: yalnızca seçim)
# ══════════════════════════════════════════════════════════════════


_LEVEL_ORDER: dict[str, int] = {
    "DEBUG": 10, "INFO": 20, "WARNING": 30, "WARN": 30, "ERROR": 40, "CRITICAL": 50,
}

_LEVELNAME_RE = re.compile(r'"levelname"\s*:\s*"([A-Z]+)"')
# Python logging JSON formatter: "asctime": "2026-08-13 02:04:39,957" (yerel saat)
_ASCTIME_RE = re.compile(r'"asctime"\s*:\s*"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})')
# root_actions.log: {"ts":"2026-08-12T23:59:33.869Z"} (UTC)
_TS_RE = re.compile(r'"ts"\s*:\s*"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})')


class LogLineFilter:
    """Bir log satırının istenen süzgeçlere uyup uymadığına karar verir.

    `level` **asgari seviye** olarak yorumlanır: `WARNING` → WARNING, ERROR ve
    CRITICAL geçer. Seviye taşımayan satırlar (ör. `root_actions.log`) `level`
    verildiğinde elenir — seviyesi bilinmeyen bir satırı "yeterince önemli"
    saymak, ERROR araması yapan istemciyi yanıltırdı.
    """

    def __init__(self, level: str | None = None, grep: str | None = None,
                 since_minutes: int | None = None) -> None:
        self._min_level = _LEVEL_ORDER.get((level or "").strip().upper()) if level else None
        if level and self._min_level is None:
            raise RemoteCcLogError(
                "invalid_level",
                f"Geçersiz seviye: {level!r}. Kabul edilenler: DEBUG, INFO, WARNING, ERROR, CRITICAL",
            )
        # Düz metin — BİLEREK regex değil (ReDoS yok, istemci tarafında sürpriz yok).
        self._grep = (grep or "").strip().lower() or None
        self._cutoff = (
            datetime.now(timezone.utc) - timedelta(minutes=since_minutes)
            if since_minutes else None
        )

    @property
    def cutoff(self) -> datetime | None:
        return self._cutoff

    def matches(self, line: str) -> bool:
        if self._min_level is not None:
            found = _LEVELNAME_RE.search(line)
            if found is None or _LEVEL_ORDER.get(found.group(1), -1) < self._min_level:
                return False
        if self._grep is not None and self._grep not in line.lower():
            return False
        if self._cutoff is not None:
            ts = self.parse_timestamp(line)
            if ts is None or ts < self._cutoff:
                return False
        return True

    @staticmethod
    def parse_timestamp(line: str) -> datetime | None:
        """Satırdaki zaman damgasını UTC'ye çevirir; okunamazsa None.

        İki biçim: logging'in yerel saatli `asctime`'ı ve `root_actions.log`'un
        UTC `ts`'i. `asctime` tz taşımadığı için sistemin yerel saati varsayılır
        (logging'i yazan süreçle aynı makine — bu doğru varsayım).
        """
        found = _ASCTIME_RE.search(line)
        if found:
            try:
                naive = datetime.strptime(found.group(1).replace("T", " "), "%Y-%m-%d %H:%M:%S")
                return naive.astimezone()
            except ValueError:
                return None
        found = _TS_RE.search(line)
        if found:
            try:
                return datetime.strptime(found.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            except ValueError:
                return None
        return None


# ══════════════════════════════════════════════════════════════════
# LogTailReader — sondan başa akış (SRP: yalnızca dosya G/Ç)
# ══════════════════════════════════════════════════════════════════


class LogTailReader:
    """Dosyayı sondan başa doğru satır satır okur, tamamını belleğe almadan.

    59 MB'lık `root_actions.log`'dan "son 100 ERROR satırı" istemek, dosyanın
    tamamını okumayı gerektirmemeli. Geriye doğru 256 KB'lık parçalar okunur;
    çağıran yeterli eşleşmeyi bulunca döngüyü bırakır (generator).
    """

    def iter_reverse(self, path: Path, max_scan_bytes: int = _MAX_SCAN_BYTES):
        """Satırları en yeniden en eskiye doğru üretir; (satır, tarama_tamamlandı_mı)."""
        try:
            with open(path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                pos = handle.tell()
                scanned = 0
                remainder = b""

                while pos > 0:
                    if scanned >= max_scan_bytes:
                        return                       # bütçe bitti — kalan satırlar okunmadı
                    size = min(_READ_CHUNK, pos)
                    pos -= size
                    handle.seek(pos)
                    chunk = handle.read(size)
                    scanned += size

                    parts = (chunk + remainder).split(b"\n")
                    remainder = parts.pop(0)         # eksik olabilir — bir sonraki parçada tamamlanır
                    for raw in reversed(parts):
                        if raw:
                            yield raw.decode("utf-8", errors="replace")

                if remainder:
                    yield remainder.decode("utf-8", errors="replace")
        except OSError as exc:
            raise RemoteCcLogError("io_error", f"Log okunamadı: {exc.strerror or exc}") from exc


# ══════════════════════════════════════════════════════════════════
# RemoteCcLogService — orkestrasyon
# ══════════════════════════════════════════════════════════════════


class RemoteCcLogService:
    """Ad → allowlist → sondan tarama → maskeleme → süzgeç → sonuç (SRP: orkestrasyon).

    Bloklayan dosya G/Ç `asyncio.to_thread` ile event loop dışında çalışır —
    `file_transfer.py::RemoteCcFileService` ile aynı gerekçe.
    """

    def __init__(
        self,
        registry: LogFileRegistry | None = None,
        redactor: LogRedactor | None = None,
        reader: LogTailReader | None = None,
    ) -> None:
        self._registry = registry or LogFileRegistry()
        self._redactor = redactor or LogRedactor()
        self._reader = reader or LogTailReader()

    @property
    def registry(self) -> LogFileRegistry:
        return self._registry

    async def read(
        self, name: str, *, lines: int = 100, level: str | None = None,
        grep: str | None = None, since_minutes: int | None = None, rotation: int = 0,
    ) -> dict:
        import asyncio

        path = self._registry.resolve(name, rotation)
        line_filter = LogLineFilter(level=level, grep=grep, since_minutes=since_minutes)
        return await asyncio.to_thread(self._collect, name, path, rotation, lines, line_filter)

    def _collect(
        self, name: str, path: Path, rotation: int, limit: int, line_filter: LogLineFilter,
    ) -> dict:
        if not path.exists():
            raise RemoteCcLogError(
                "log_missing",
                f"Log dosyası yok: {name}{'' if rotation == 0 else f'.{rotation}'} "
                "(henüz hiç yazılmamış olabilir).",
            )

        collected: list[str] = []
        redacted_count = 0
        truncated_lines = 0
        total_chars = 0
        scan_truncated = True                # aksi kanıtlanana kadar: tarama erken bitmiş olabilir
        reached_cutoff = False

        for raw_line in self._reader.iter_reverse(path):
            # ── SIRA KRİTİK: önce maskele, sonra süz (bkz. modül docstring'i) ──
            line, hits = self._redactor.redact(raw_line)
            redacted_count += hits

            # `since` verilmişse ve satır penceresinin öncesine düştüyse dur:
            # loglar kronolojik, daha eskisi de uymayacak (erken çıkış = hız).
            if line_filter.cutoff is not None:
                ts = line_filter.parse_timestamp(line)
                if ts is not None and ts < line_filter.cutoff:
                    reached_cutoff = True
                    scan_truncated = False
                    break

            if not line_filter.matches(line):
                continue

            if len(line) > MAX_LINE_CHARS:
                line = line[:MAX_LINE_CHARS] + " …[satır kısaltıldı]"
                truncated_lines += 1

            collected.append(line)
            total_chars += len(line)

            if len(collected) >= limit or total_chars >= MAX_TOTAL_CHARS:
                scan_truncated = False       # istenen kadarı bulundu, tarama yetti
                break
        else:
            scan_truncated = False           # dosya baştan sona okundu

        collected.reverse()                  # kronolojik sıraya çevir (eskiden yeniye)
        info = self._registry.info(name, rotation)
        return {
            "log":            name,
            "rotation":       rotation,
            "path":           str(path),
            "sensitive":      info.sensitive,
            "size_bytes":     info.size_bytes,
            "returned":       len(collected),
            "requested":      limit,
            "redacted":       redacted_count,
            "truncated_lines": truncated_lines,
            "scan_truncated": scan_truncated,
            "reached_cutoff": reached_cutoff,
            "lines":          collected,
        }

    def catalog(self) -> dict:
        return {
            "logs":           self._registry.catalog(),
            "max_lines":      MAX_LINES_LIMIT,
            "max_rotation":   self._registry.MAX_ROTATION,
            "redaction":      "always-on",
        }

    def summarize_errors(self, name: str = "error", *, windows_minutes: tuple[int, ...] = (60, 1440),
                         top: int = 3) -> dict:
        """Hata sayımı + imzaya göre gruplanmış ilk N — `health` tool'unun kullandığı özet.

        Log okuma mantığının tamamı burada olduğu için `health.py` dosya
        biçimini/maskelemeyi yeniden bilmek zorunda kalmaz (DRY + tek maskeleme
        noktası).
        """
        path = self._registry.resolve(name)
        if not path.exists():
            return {"available": False, "counts": {}, "top": []}

        longest = max(windows_minutes)
        cutoffs = {w: datetime.now(timezone.utc) - timedelta(minutes=w) for w in windows_minutes}
        oldest_cutoff = datetime.now(timezone.utc) - timedelta(minutes=longest)

        counts = {w: 0 for w in windows_minutes}
        signatures: dict[str, dict] = {}

        # Sağlık çağrısı senkron ve hızlı olmalı — 4 MB'lık tarama bütçesi
        # birkaç günlük error.log'u fazlasıyla kapsar.
        for raw_line in self._reader.iter_reverse(path, max_scan_bytes=4 * 1024 * 1024):
            ts = LogLineFilter.parse_timestamp(raw_line)
            if ts is None:
                continue
            if ts < oldest_cutoff:
                break
            for window, cutoff in cutoffs.items():
                if ts >= cutoff:
                    counts[window] += 1
            signature = self._signature(raw_line)
            entry = signatures.setdefault(signature, {"signature": signature, "count": 0, "last_seen": None})
            entry["count"] += 1
            if entry["last_seen"] is None:
                entry["last_seen"] = ts.isoformat()   # ters tarama: ilk görülen = en yenisi

        ranked = sorted(signatures.values(), key=lambda e: e["count"], reverse=True)[:top]
        return {
            "available": True,
            "counts": {f"last_{w}m": counts[w] for w in windows_minutes},
            "top": ranked,
        }

    def _signature(self, line: str) -> str:
        """Bir hata satırını gruplanabilir kısa imzaya indirger (maskelenmiş)."""
        try:
            record = json.loads(line)
            module = record.get("name", "?")
            message = str(record.get("message", ""))
        except (json.JSONDecodeError, TypeError, AttributeError):
            module, message = "?", line

        # Değişken kısımları (id, sayı, yol) sabitleyerek aynı hatayı tek grupta topla.
        message = re.sub(r"\b[0-9a-f]{8}-[0-9a-f-]{27}\b", "<uuid>", message)
        message = re.sub(r"\b\d+\b", "<n>", message)
        message = re.sub(r"\s+", " ", message).strip()
        redacted, _ = self._redactor.redact(f"{module}: {message}")
        return redacted[:160]


_service: RemoteCcLogService | None = None


def get_remote_cc_log_service() -> RemoteCcLogService:
    """Singleton erişim — `get_remote_cc_file_service()` ile aynı desen."""
    global _service
    if _service is None:
        _service = RemoteCcLogService()
    return _service


__all__ = [
    "MAX_LINES_LIMIT",
    "LogFileInfo",
    "LogFileRegistry",
    "LogLineFilter",
    "LogRedactor",
    "LogTailReader",
    "RemoteCcLogError",
    "RemoteCcLogService",
    "get_remote_cc_log_service",
]
