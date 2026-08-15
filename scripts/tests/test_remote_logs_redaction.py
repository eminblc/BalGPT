"""SEC-SURF-2 — `/remote/api/logs` maskeleme regresyon testleri.

Bu uç, seçilebilir dosyalar arasında `root_actions.log` (ham Bash tool
çıktısı) ve `remote_audit.log` (web PTY `pty_stdin` denetimi) olduğu için
maskeleme olmadan doğrudan sır okuma yüzeyiydi. Sızıntı BİÇİMLERİ,
RCC-DIAG-1 öncesi `outputs/logs/` taramasında gerçekten bulunanlarla aynı
(değerler temsili) — bkz. `features/remote_cc/log_access.py` docstring'i.

Testler iki cümleyi savunur:
  1. yanıtın hiçbir alanında (`message` **ve** `raw`) sır kalmaz,
  2. `q` süzgeci maskelenmiş metin üzerinde çalışır — yani `q` bir sır
     kehanetine dönüştürülemez.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from backend.routers.remote import _logs


@pytest.fixture
def log_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """`LOG_DIR`'i geçici dizine yönlendirir — gerçek loglara dokunulmaz."""
    monkeypatch.setattr(_logs, "LOG_DIR", tmp_path)
    return tmp_path


def _write(log_dir: Path, name: str, messages: list[str]) -> None:
    log_dir.joinpath(name).write_text(
        "\n".join(
            json.dumps(
                {
                    "asctime": f"2026-08-15 10:00:{i:02d},000",
                    "levelname": "INFO",
                    "name": "test",
                    "message": m,
                }
            )
            for i, m in enumerate(messages)
        )
        + "\n",
        encoding="utf-8",
    )


def _get(**kwargs) -> dict:
    params = {"file": "root_actions", "tail": 50, "q": "", "level": ""}
    params.update(kwargs)
    return json.loads(asyncio.run(_logs.get_log(**params)).body)


LEAKS = [
    ("github_pat_url", "origin https://owner:github_pat_ABCDEFGHIJKLMNOPQRSTUV@github.com/x", "github_pat_ABCDEFGHIJKLMNOPQRSTUV"),
    ("postgres_password", "POSTGRES_PASSWORD=SuperGizli123456", "SuperGizli123456"),
    ("minio_password", "MINIO_ROOT_PASSWORD=abcdefghijklmnopqrstuvwx", "abcdefghijklmnopqrstuvwx"),
    ("anthropic_key", "export ANTHROPIC_API_KEY=sk-ant-api03-AAAAAAAAAAAAAAAAAAAA", "sk-ant-api03-AAAAAAAAAAAAAAAAAAAA"),
    ("github_token_export", "export GITHUB_ACCESS_TOKEN=ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAA", "ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAA"),
]


@pytest.mark.parametrize("label,line,leak", LEAKS, ids=[c[0] for c in LEAKS])
def test_secret_never_reaches_response(log_dir: Path, label: str, line: str, leak: str) -> None:
    """Sır, yanıtın HİÇBİR alanında görünmemeli (`raw` alanı dahil)."""
    _write(log_dir, "root_actions.log", [line])
    body = _get()
    assert leak not in json.dumps(body), f"{label}: sır yanıta sızdı"
    assert body["redacted"] >= 1


def test_q_filter_cannot_be_used_as_secret_oracle(log_dir: Path) -> None:
    """Maskeleme süzgeçten ÖNCE çalışır: maskelenmiş sırrı aramak eşleşmez."""
    _write(log_dir, "remote_audit.log", ["pty_stdin: export TOKEN=CokGizliDeger123"])
    assert _get(file="remote_audit", q="CokGizliDeger123")["lines"] == []


def test_filters_still_work_after_redaction(log_dir: Path) -> None:
    """Maskeleme, normal seviye/metin filtrelemesini bozmamalı."""
    _write(log_dir, "root_actions.log", ["clone https://owner:ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAA@github.com/x", "ls -la"])
    assert len(_get(q="github.com", level="INFO")["lines"]) == 1
    assert len(_get(q="ls -la")["lines"]) == 1
