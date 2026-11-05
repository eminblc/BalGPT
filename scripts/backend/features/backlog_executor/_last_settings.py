"""EXEC-LAST-SETTINGS-1 — başarıyla başlatılan koşunun ayarları, proje başına kalıcı (SRP).

Tasarım notu: "backlog executor başlatırken ilk başta 'en son ayarlarla başlat' seçeneği olsun."
Bu modül yalnız kaydı tutar; sihirbaz adımı `features/menu_backlog_last.py`, kapılar
`_last_settings_gate.py`'dedir.

Saklanan şey sihirbazın adım sırası değil, karar sonucudur: iç uca giden `params` ve "Tümü"
kararı (`all_files`). Dosya: `data/backlog_last_settings_<proje>.json` (git dışı, atomik yazım,
yeniden başlatmada kalır; koşunun ilerleme dosyasından bağımsız).

`known_fields`, kaydın yazıldığı sürümün bildiği alanlardır. Bir alan `params`'ta yoksa iki
olasılık vardır: sihirbaz o alanı hiç sormamıştır (ör. `engine`) ya da alan kayıttan sonra
eklenmiştir. Yalnız ikincisi `defaulted` sayılır; varsayılanı gövdeye yazılır, özet bunu söyler.
Bu ayrım sayesinde güncel kayıtta gövde, başlatılan gövdeyle bire bir aynı kalır.

Bozuk kayıt yok sayılır ve log'lanır (`load` → None); sihirbazı asla düşürmez.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

logger = logging.getLogger(__name__)


class InvalidLastSettings(ValueError):
    """Kayıt beklenen biçimde değil."""


def _is_text(value: object) -> bool:
    return isinstance(value, str)


def _is_optional_text(value: object) -> bool:
    return value is None or isinstance(value, str)


def _is_flag(value: object) -> bool:
    return isinstance(value, bool)


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_optional_count(value: object) -> bool:
    return value is None or _is_count(value)


#: Alan → (tür denetimi, varsayılan). Varsayılanlar iç ucun (`BacklogExecuteRequest`) varsayılanlarıdır.
_FIELDS: Mapping[str, tuple[Callable[[object], bool], object]] = {
    "prefix": (_is_text, ""),
    "max_items": (_is_count, 0),
    "parallel": (_is_count, 2),
    "dry_run": (_is_flag, False),
    "model": (_is_optional_text, None),
    "effort": (_is_optional_text, None),
    "thinking": (_is_flag, False),
    "backlog_path": (_is_optional_text, None),
    "auto_continue": (_is_optional_count, None),
    "engine": (_is_optional_text, None),
    "force_model": (_is_optional_text, None),
    "force_effort": (_is_optional_text, None),
    "analyze_comments": (_is_flag, False),
}
KNOWN_FIELDS: frozenset[str] = frozenset({"project_id", *_FIELDS})


@dataclass(frozen=True)
class LastRunSettings:
    """Tekrar başlatılabilir karar: gövde + "Tümü" + kayıttan sonra eklenip varsayılan alan alanlar."""

    params: dict
    all_files: bool = False
    saved_at: float = 0.0
    defaulted: tuple[str, ...] = ()

    @property
    def project_id(self) -> str:
        return self.params["project_id"]


def _parse_params(raw: object, project_id: str, known_at_save: frozenset[str]) -> tuple[dict, tuple[str, ...]]:
    if not isinstance(raw, dict) or raw.get("project_id") != project_id:
        raise InvalidLastSettings("params yok ya da başka projeye ait")
    params = {key: value for key, value in raw.items() if key in KNOWN_FIELDS}
    defaulted: list[str] = []
    for name, (is_valid, default) in _FIELDS.items():
        if name in params:
            if not is_valid(params[name]):
                raise InvalidLastSettings(f"{name} alanının türü yanlış")
        elif name not in known_at_save:
            params[name] = default
            defaulted.append(name)
    return params, tuple(defaulted)


def parse_record(record: object, project_id: str) -> LastRunSettings:
    """Kayıt sözlüğü → `LastRunSettings`; biçim yanlışsa `InvalidLastSettings`."""
    if not isinstance(record, dict):
        raise InvalidLastSettings("kayıt sözlük değil")
    saved_at = record.get("saved_at", 0.0)
    all_files = record.get("all_files", False)
    known = record.get("known_fields", [])
    if not _is_count(saved_at) and not isinstance(saved_at, float):
        raise InvalidLastSettings("saved_at sayı değil")
    if not isinstance(all_files, bool) or not isinstance(known, list):
        raise InvalidLastSettings("all_files / known_fields türü yanlış")
    known_at_save = frozenset(name for name in known if isinstance(name, str))
    params, defaulted = _parse_params(record.get("params"), project_id, known_at_save)
    return LastRunSettings(params, all_files, float(saved_at), defaulted)


class LastRunSettingsStore:
    """Proje başına tek JSON dosyası."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def _path(self, project_id: str) -> Path:
        # Kimlik dosya adına girer; ayraçlar kodlanır, dizin dışına çıkılamaz.
        return self._directory / f"backlog_last_settings_{quote(project_id, safe='')}.json"

    def save(self, params: Mapping, *, all_files: bool) -> None:
        record = {
            "saved_at": time.time(),
            "all_files": bool(all_files),
            "known_fields": sorted(KNOWN_FIELDS),
            "params": dict(params),
        }
        self._directory.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._directory, prefix=".backlog_last_settings_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle, ensure_ascii=False)
            os.replace(tmp, self._path(params["project_id"]))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def load(self, project_id: str) -> LastRunSettings | None:
        """Kayıt yoksa ya da bozuksa None (bozuk kayıt log'lanır)."""
        path = self._path(project_id)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("backlog son ayarlar okunamadı (%s): %s", project_id, exc)
            return None
        try:
            return parse_record(json.loads(text), project_id)
        except ValueError as exc:  # JSONDecodeError ve InvalidLastSettings ValueError'dur
            logger.warning("backlog son ayar kaydı bozuk, yok sayıldı (%s): %s", project_id, exc)
            return None


def _data_dir() -> Path:
    from ...config import settings

    return settings.resolved_data_dir


def last_settings_store() -> LastRunSettingsStore:
    return LastRunSettingsStore(_data_dir())


def remember_launch(params: Mapping, *, all_files: bool = False) -> None:
    """Başlatma başarılı oldu: kaydı yaz. Yazılamazsa koşu etkilenmez, yalnız log."""
    try:
        last_settings_store().save(params, all_files=all_files)
    except Exception as exc:  # noqa: BLE001 — yan kayıt, başlatmayı düşürmez
        logger.warning("backlog son ayarlar yazılamadı (%s): %s", params.get("project_id"), exc)
