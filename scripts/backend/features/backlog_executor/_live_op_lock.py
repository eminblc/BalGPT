"""OPS-EXEC-LIVE-LOCK-002 — koşu başında hedef projenin canlı işlem kilidini oku.

Hedef projenin canlıya dokunan betikleri (deploy, canlı DB yeniden kurulumu) koşu boyunca bir kilit
dosyası yazar ve biterken siler. Olay: canlı yeniden kurulum sürerken executor başladı; aynı çalışma
ağacından iki göç canlıya girdi, kurulum RAM'i executor'la paylaştı. Yazan taraf "executor koşuyorsa
başlama" diyordu ama ters yön açıktı. Bu modül okuyan taraftır: kilit geçerliyse koşu başlamaz.

Açma — proje metadata'sı (kilit yolu proje yapılandırmasından gelir; runner proje adı bilmez):
    "executor_live_op_lock": "~/.<proje>-live-op.lock"
    "executor_live_op_lock": {"path": "~/.<proje>-live-op.lock", "stale_after_hours": 6}

Dosya biçimi (yazan betiklerin sözleşmesi): `anahtar=değer` satırları, `#` yorum, bilinmeyen anahtar
yok sayılır — `op`, `state` (running | interrupted), `pid`, `host`, `user`, `started_at`,
`started_epoch`, `stale_after_hours`, `commit`, `detail`.

Bayatlık kuralı (yazanla aynı):
  * `started_epoch`'tan bu yana > `stale_after_hours` saat → bayat (uyarıyla yok sayılır);
  * `started_epoch` okunamıyor ya da dosya okunamıyor → bayat (bozuk dosya kimseyi süresiz durdurmaz);
  * `state=running` + aynı makine + pid ölü/okunamıyor → bayat (betik kilidi bırakmadan ölmüş);
  * `state=interrupted` pid ölü olsa da yaş sınırına dek geçerlidir (canlı kurulum yarıda, sürdürülecek);
  * başka makinedeki sahibin pid'i denetlenemez → geçerli.

SRP: yapılandırma (`LiveOpLockConfig`), dosya okuma (`LiveOpLockRecord`) ve karar
(`LiveOpLockInspector`) ayrı; kaydı / bildirimi runner yapar. Saat, makine adı ve pid denetimi
kurucudan verilir (testte sahteleri).
"""
from __future__ import annotations

import json
import logging
import os
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

logger = logging.getLogger(__name__)

METADATA_KEY = "executor_live_op_lock"
DEFAULT_STALE_HOURS = 6.0
_STATE_RUNNING = "running"


class LiveOpLockBusyError(RuntimeError):
    """Hedef projede canlı işlem sürüyor — koşu başlatılmadı (maddelere dokunulmadı)."""


@dataclass(frozen=True)
class LiveOpLockConfig:
    path: Path
    stale_after_hours: float = DEFAULT_STALE_HOURS

    @classmethod
    def from_project(cls, project: dict) -> "LiveOpLockConfig | None":
        """Proje metadata'sından kilit ayarı; yoksa ya da bozuksa None (denetim yok)."""
        try:
            meta = json.loads(project.get("metadata") or "{}")
        except (TypeError, ValueError):
            return None
        raw = meta.get(METADATA_KEY) if isinstance(meta, dict) else None
        if isinstance(raw, str):
            raw = {"path": raw}
        if not isinstance(raw, dict) or not isinstance(raw.get("path"), str) or not raw["path"].strip():
            return None
        hours = _positive_float(raw.get("stale_after_hours"))
        return cls(
            path=Path(raw["path"]).expanduser(),
            stale_after_hours=hours if hours is not None else DEFAULT_STALE_HOURS,
        )


@dataclass(frozen=True)
class LiveOpLockRecord:
    fields: dict[str, str]

    @classmethod
    def parse(cls, text: str) -> "LiveOpLockRecord":
        fields: dict[str, str] = {}
        for line in text.splitlines():
            if not line or line.lstrip().startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            fields[key.strip()] = value.strip()   # yinelenen anahtarda sonuncusu (yazanla aynı)
        return cls(fields)

    def get(self, key: str) -> str:
        return self.fields.get(key, "")

    @property
    def started_epoch(self) -> int | None:
        value = self.get("started_epoch")
        return int(value) if value.isdigit() else None

    @property
    def pid(self) -> int | None:
        value = self.get("pid")
        return int(value) if value.isdigit() else None

    def describe(self, now: float) -> str:
        """Tek satır insan özeti: `deploy-prod (running) — user@host pid 1, <başlangıç> başladı (4 dk önce)`."""
        started = self.started_epoch
        minutes = str(int((now - started) // 60)) if started is not None else "?"
        text = (
            f"{self.get('op') or '?'} ({self.get('state') or '?'}) — {self.get('user') or '?'}@"
            f"{self.get('host') or '?'} pid {self.get('pid') or '?'}, {self.get('started_at') or '?'} "
            f"başladı ({minutes} dk önce)"
        )
        detail = self.get("detail")
        return f"{text} · {detail}" if detail else text


class LockVerdict(str, Enum):
    FREE = "free"
    HELD = "held"
    STALE = "stale"


@dataclass(frozen=True)
class LiveOpLockStatus:
    verdict: LockVerdict
    reason: str = ""

    @property
    def blocks(self) -> bool:
        return self.verdict is LockVerdict.HELD


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:   # süreç var, başka kullanıcının
        return True
    except OSError:
        return False
    return True


class LiveOpLockInspector:
    """Kilit dosyasını okur, bayatlık kuralını uygular."""

    def __init__(
        self,
        *,
        now: Callable[[], float] = time.time,
        hostname: Callable[[], str] = socket.gethostname,
        pid_alive: Callable[[int], bool] = pid_alive,
    ) -> None:
        self._now = now
        self._hostname = hostname
        self._pid_alive = pid_alive

    def inspect(self, cfg: LiveOpLockConfig) -> LiveOpLockStatus:
        try:
            text = cfg.path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return LiveOpLockStatus(LockVerdict.FREE)
        except OSError as exc:
            return self._stale(cfg, f"kilit okunamadı ({exc})")
        record = LiveOpLockRecord.parse(text)
        now = self._now()
        stale = self._stale_reason(record, cfg, now)
        if stale:
            return self._stale(cfg, f"{stale}: {record.describe(now)}")
        return LiveOpLockStatus(
            LockVerdict.HELD, f"canlı işlem sürüyor: {record.describe(now)} (kilit: {cfg.path})",
        )

    def _stale_reason(self, record: LiveOpLockRecord, cfg: LiveOpLockConfig, now: float) -> str:
        started = record.started_epoch
        if started is None:
            return "başlangıç zamanı okunamadı (bozuk kilit)"
        hours = _positive_float(record.get("stale_after_hours")) or cfg.stale_after_hours
        if now - started > hours * 3600:
            return f"{hours:g} saatten eski ({int((now - started) // 60)} dk)"
        if record.get("state") == _STATE_RUNNING and record.get("host") == self._hostname():
            pid = record.pid
            if pid is None:
                return "sahip süreç numarası okunamadı"
            if not self._pid_alive(pid):
                return f"sahip süreç {pid} artık yok (kilit bırakılmadan ölmüş)"
        return ""

    @staticmethod
    def _stale(cfg: LiveOpLockConfig, reason: str) -> LiveOpLockStatus:
        logger.warning("OPS-EXEC-LIVE-LOCK: bayat canlı işlem kilidi yok sayıldı (%s) — %s", cfg.path, reason)
        return LiveOpLockStatus(LockVerdict.STALE, reason)


def _positive_float(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def default_live_op_lock_inspector() -> LiveOpLockInspector:
    return LiveOpLockInspector()
