#!/usr/bin/env python3
"""EXEC-ENGINE-CODEX-1 — projelerin varsayılan executor motorunu göster / değiştir (tek komut).

Executor'ın motor önceliği: koşu parametresi `engine` > proje ayarı `metadata.executor_engine` >
`claude-code`. Bu araç yalnız proje ayarını yazar (`data/personal_agent.db`, `projects.metadata`;
öteki metadata anahtarlarına dokunmaz). Ayar her koşunun başında okunur: servis yeniden
başlatılmaz. Koşu sürerken değiştirmek o koşuyu etkilemez (motor koşu başında seçilir).

    python3 scripts/ops/executor_engine.py show                       # bütün projeler
    python3 scripts/ops/executor_engine.py set codex --all            # geçiş günü: hepsi Codex
    python3 scripts/ops/executor_engine.py set codex <proje-id> …     # yalnız verilenler
    python3 scripts/ops/executor_engine.py set codex --all --model gpt6luna --fallback claude-code
    python3 scripts/ops/executor_engine.py clear --all                # geri dönüş: Claude (varsayılan)

`--db` verilmezse depo kökündeki `data/personal_agent.db`. Motor kimliği executor kataloğundan
doğrulanır (`claude-code`, `codex`, …); bilinmeyen kimlik yazılmaz.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DB = _ROOT / "data" / "personal_agent.db"
METADATA_KEY = "executor_engine"
DEFAULT_ENGINE_ID = "claude-code"


def known_engine_ids() -> tuple[str, ...]:
    """Executor kataloğundaki motor kimlikleri (tek kaynak); katalog yüklenemezse çağıran durur."""
    sys.path.insert(0, str(_ROOT / "scripts"))
    from backend.features.backlog_executor.engines import get_engine_catalog

    return get_engine_catalog().ids()


@dataclass(frozen=True)
class ProjectEngineRow:
    project_id: str
    name: str
    engine: str          # "" → ayar yok (varsayılan claude-code)
    model: str
    fallback: str

    def describe(self) -> str:
        engine = self.engine or f"{DEFAULT_ENGINE_ID} (varsayılan)"
        extra = "".join(f" · {k} {v}" for k, v in (("model", self.model), ("yedek", self.fallback)) if v)
        return f"{self.project_id:<24} {self.name:<28} {engine}{extra}"


def _load_meta(raw: object) -> dict:
    try:
        meta = json.loads(raw) if isinstance(raw, str) and raw else {}
    except ValueError:
        return {}
    return meta if isinstance(meta, dict) else {}


class ProjectEngineSettings:
    """`projects.metadata.executor_engine` okuyup yazan dar depo (yalnız bu anahtar)."""

    def __init__(self, db_path: Path) -> None:
        self._db = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        if not self._db.is_file():
            raise FileNotFoundError(f"veritabanı yok: {self._db}")
        return sqlite3.connect(self._db, timeout=10)

    def rows(self) -> list[ProjectEngineRow]:
        with self._connect() as con:
            result = []
            for pid, name, raw in con.execute("SELECT id, name, metadata FROM projects ORDER BY id"):
                cfg = _load_meta(raw).get(METADATA_KEY)
                cfg = cfg if isinstance(cfg, dict) else {}
                result.append(ProjectEngineRow(
                    str(pid), str(name or ""), str(cfg.get("engine") or ""), str(cfg.get("model") or ""),
                    str(cfg.get("fallbackEngine") or ""),
                ))
            return result

    def _update(self, project_ids: list[str], change) -> list[str]:
        changed: list[str] = []
        with self._connect() as con:
            for pid in project_ids:
                row = con.execute("SELECT metadata FROM projects WHERE id=?", (pid,)).fetchone()
                if row is None:
                    raise KeyError(f"proje kaydı yok: {pid}")
                meta = _load_meta(row[0])
                change(meta)
                con.execute(
                    "UPDATE projects SET metadata=?, updated_at=? WHERE id=?",
                    (json.dumps(meta, ensure_ascii=False), time.time(), pid),
                )
                changed.append(pid)
        return changed

    def set(self, project_ids: list[str], engine: str, model: str = "", fallback: str = "") -> list[str]:
        def change(meta: dict) -> None:
            cfg: dict = {"engine": engine}
            if model:
                cfg["model"] = model
            if fallback:
                cfg["fallbackEngine"] = fallback
            meta[METADATA_KEY] = cfg

        return self._update(project_ids, change)

    def clear(self, project_ids: list[str]) -> list[str]:
        return self._update(project_ids, lambda meta: meta.pop(METADATA_KEY, None))


def _targets(store: ProjectEngineSettings, args: argparse.Namespace) -> list[str]:
    if args.all:
        return [row.project_id for row in store.rows()]
    if not args.projects:
        raise SystemExit("✗ proje kimliği ya da --all gerekli")
    return list(args.projects)


def main(argv: list[str] | None = None, engine_ids=known_engine_ids) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=str(_DEFAULT_DB))
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show")
    p_set = sub.add_parser("set")
    p_set.add_argument("engine")
    p_set.add_argument("projects", nargs="*")
    p_set.add_argument("--all", action="store_true")
    p_set.add_argument("--model", default="")
    p_set.add_argument("--fallback", default="", help="yedek motor (kota/kimlik hatasında bir kez geçilir)")
    p_clear = sub.add_parser("clear")
    p_clear.add_argument("projects", nargs="*")
    p_clear.add_argument("--all", action="store_true")
    args = parser.parse_args(argv)

    store = ProjectEngineSettings(Path(args.db))
    if args.cmd == "set":
        valid = engine_ids()
        for name in filter(None, (args.engine, args.fallback)):
            if name not in valid:
                print(f"✗ bilinmeyen motor: {name} (geçerli: {', '.join(valid)})")
                return 2
        if args.fallback and args.fallback == args.engine:
            print("✗ yedek motor ana motorla aynı olamaz")
            return 2
        changed = store.set(_targets(store, args), args.engine, args.model, args.fallback)
        print(f"✓ {len(changed)} proje → {args.engine}: {', '.join(changed)}")
    elif args.cmd == "clear":
        changed = store.clear(_targets(store, args))
        print(f"✓ {len(changed)} projede motor ayarı silindi (varsayılan {DEFAULT_ENGINE_ID}): {', '.join(changed)}")
    for row in store.rows():
        print(row.describe())
    return 0


if __name__ == "__main__":
    sys.exit(main())
