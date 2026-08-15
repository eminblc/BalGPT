"""`/remote/api/logs*` — yapılandırılmış log görüntüleme REST API (RWEB-PAR-3).

`/root-log` komutunun (`guards/commands/root_log_cmd.py`) WhatsApp'taki sabit
5-satır özetinden daha detaylı bir web görünümü: dosya seçimi + tail sayısı +
seviye filtresi + serbest metin arama. İnce REST katmanı — iş mantığı yok,
`logging_config.LOG_DIR` altındaki JSON Lines dosyalarını okuyup parse eder.

Güvenlik: `file` parametresi yalnızca `LOG_DIR` içinde doğrudan bulunan ve
`^[A-Za-z0-9_]+\\.log$` kalıbına uyan (rotasyon yedekleri — `app.log.1` vb. —
hariç) dosyalarla eşleşebilir; path traversal mümkün değildir (whitelist,
kullanıcı girdisi doğrudan path'e eklenmez).

SEC-SURF-2 — maskeleme: seçilebilir dosyalar arasında `root_actions.log`
(ham Bash tool çıktısı) ve `remote_audit.log` (web PTY `pty_stdin` denetimi)
de var; bu iki dosyada diskte AÇIK METİN sır bulunduğu ölçüldü (GitHub PAT,
`POSTGRES_PASSWORD`, `MINIO_ROOT_PASSWORD` — ayrıntı ve tarama sonucu:
`features/remote_cc/log_access.py` modül docstring'i). RCC diagnostik ucu
(`/remote-cc/tools/logs`) bu satırları `LogRedactor` ile maskelerken bu uç
maskesiz döndürüyordu. Artık aynı redaktör burada da uygulanır — tek
maskeleme noktası (DRY): kural eklendiğinde iki uç birden korunur.

**Sıra kritik:** satır önce maskelenir, SONRA `q`/`level` süzgecinden geçer.
Tersi olsaydı `q` bir sır kehanetine dönüşürdü (istemci `q=github_pat_ab…`
deneyip eşleşme olup olmadığından maskelenmiş sırrı karakter karakter
kurtarabilirdi) — bkz. `RemoteCcLogService._collect`, aynı gerekçe.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from ...features.remote_cc.log_access import LogRedactor
from ...logging_config import LOG_DIR
from ._shared import _API_GUARDS

router = APIRouter(prefix="/remote")

# Durumsuz (yalnızca derlenmiş regex'ler) — istek başına yeniden kurmaya gerek yok.
_REDACTOR = LogRedactor()

_LOG_NAME_RE = re.compile(r"^[A-Za-z0-9_]+\.log$")
_TAIL_READ_CEILING = 2_000_000  # büyük dosyalarda (root_actions.log ~50MB) tüm dosyayı okumamak için üst sınır
_CHUNK_SIZE = 65_536


def _list_log_files() -> list[Path]:
    if not LOG_DIR.is_dir():
        return []
    return sorted(
        (p for p in LOG_DIR.iterdir() if p.is_file() and _LOG_NAME_RE.match(p.name)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def _resolve_log_file(name: str) -> Path:
    filename = f"{name}.log"
    if not _LOG_NAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="Geçersiz dosya adı")
    candidate = LOG_DIR / filename
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="Log dosyası bulunamadı")
    return candidate


def _tail_lines(path: Path, n: int) -> list[str]:
    """Dosyanın sonundan itibaren en fazla `_TAIL_READ_CEILING` bayt okuyarak
    son `n` satırı döndürür — `root_actions.log` gibi çok büyük dosyalarda
    tamamını belleğe almaktan kaçınır."""
    with path.open("rb") as f:
        f.seek(0, 2)
        pos = f.tell()
        read_total = 0
        data = b""
        lines: list[bytes] = []
        while pos > 0 and len(lines) <= n and read_total < _TAIL_READ_CEILING:
            read_amount = min(_CHUNK_SIZE, pos)
            pos -= read_amount
            f.seek(pos)
            data = f.read(read_amount) + data
            read_total += read_amount
            lines = data.split(b"\n")
    text = data.decode("utf-8", errors="replace")
    result = [l for l in text.splitlines() if l.strip()]
    return result[-n:]


def _parse_line(raw: str) -> dict:
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return {"ts": None, "level": None, "logger": None, "message": raw, "func": None, "lineno": None, "raw": raw}
    return {
        "ts": obj.get("asctime"),
        "level": obj.get("levelname"),
        "logger": obj.get("name"),
        "message": obj.get("message", ""),
        "func": obj.get("funcName"),
        "lineno": obj.get("lineno"),
        "raw": raw,
    }


@router.get("/api/logs/files", dependencies=_API_GUARDS)
async def list_files() -> JSONResponse:
    """Seçilebilir log dosyalarını (ad/boyut/son değişiklik) listeler."""
    files = [
        {"name": p.stem, "size": p.stat().st_size, "mtime": p.stat().st_mtime}
        for p in _list_log_files()
    ]
    return JSONResponse({"files": files})


@router.get("/api/logs", dependencies=_API_GUARDS)
async def get_log(
    file: str = Query(..., min_length=1, max_length=64),
    tail: int = Query(200, ge=1, le=1000),
    q: str = Query("", max_length=200),
    level: str = Query("", max_length=20),
) -> JSONResponse:
    """Seçilen log dosyasının son `tail` satırını, sırları maskelenmiş ve
    opsiyonel seviye/metin filtresi uygulanmış şekilde döndürür.

    Maskeleme kapatılamaz (parametresi yoktur) ve süzgeçlerden ÖNCE uygulanır
    — gerekçe modül docstring'inde (SEC-SURF-2)."""
    path = _resolve_log_file(file)

    redacted_count = 0
    lines = []
    for raw in _tail_lines(path, tail):
        clean, hits = _REDACTOR.redact(raw)
        redacted_count += hits
        lines.append(_parse_line(clean))

    level_norm = level.strip().upper()
    if level_norm:
        lines = [l for l in lines if (l["level"] or "").upper() == level_norm]

    q_norm = q.strip().lower()
    if q_norm:
        lines = [l for l in lines if q_norm in (l["message"] or "").lower() or q_norm in l["raw"].lower()]

    return JSONResponse({"file": file, "lines": lines, "redacted": redacted_count})
