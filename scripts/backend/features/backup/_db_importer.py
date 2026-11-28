"""DbImporter — Python dict'i SQLite veritabanına aktarır.

SRP: Yalnızca veritabanı yazma ve çakışma çözüm sorumluluğu taşır.
     Orchestration → ImportService; binary format → BackupReader.

Tasarım notları:
  - Import öncesi /tmp/pre_import_backup.db snapshot'ı alınır (geri alma imkânı).
  - `totp_lockouts` ve `seen_messages` kasıtlı olarak atlanır (§2.2, §6).
  - `scheduled_tasks` arşivden geri yüklenmez (SEC-SKILL-P16A-034).
  - `user_settings` içindeki güvenlik durumu anahtarları (rcc MCP jeton
    sayaçları, public gate) arşivden yazılmaz, REPLACE'te silinmez
    (SEC-SKILL-P16A-033 — bkz. `_protected_settings.py`).
  - Tüm yazma işlemleri tek bir transaction içinde çalışır (_conn context manager).
  - asyncio.to_thread ile event loop bloke edilmez.
  - SEC-INJ-1: Tablo ve kolon adları `.99rb` dosyasının içeriğinden gelir —
    yani güvenilmez girdidir. SQL'e gömülmeden önce _IdentifierGuard ile
    doğrulanır (tablo: sabit allowlist, kolon: katı identifier deseni).
  - Rapor referansı: §4.7, §6.
"""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
from pathlib import Path
from typing import ClassVar

from ...store._connection import _conn, _resolve_db_path
from ._protected_settings import ProtectedSettings
from ._protocol import ImportMode, ImportResult
from ...security import private_tmp

logger = logging.getLogger(__name__)

_SNAPSHOT_NAME = "pre_import_backup.db"


def _snapshot_path() -> Path:
    """İçe aktarma öncesi DB kopyasının yeri — süreç sahibine özel geçici dizin (S5443)."""
    return private_tmp.get_private_tmp().root / _SNAPSHOT_NAME


class _IdentifierGuard:
    """SQL identifier doğrulaması (SEC-INJ-1).

    SRP: Yalnızca tablo/kolon adı denetiminden sorumludur; SQL üretimi
    DbImporter'da kalır. Yedek dosyası dışarıdan geldiği için tablo ve kolon
    adları güvenilmez girdidir ve parametrelenemez (identifier'lar `?` ile
    bind edilemez) — bu yüzden gömülmeden önce burada doğrulanır.
    """

    # Kolonlar için katı SQL identifier deseni: boşluk, tırnak, parantez,
    # noktalı virgül veya yorum karakteri içeren hiçbir ad geçemez.
    _COLUMN_RE: ClassVar[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

    def __init__(self, allowed_tables: frozenset[str]) -> None:
        self._allowed_tables = allowed_tables

    def is_allowed_table(self, table: object) -> bool:
        """Tablo adı sabit allowlist'te mi?"""
        return isinstance(table, str) and table in self._allowed_tables

    def validate_columns(self, columns: list) -> None:
        """Kolon adlarını doğrular.

        Raises:
            ValueError: Desene uymayan bir kolon adı bulunursa.
        """
        for col in columns:
            if not isinstance(col, str) or not self._COLUMN_RE.match(col):
                raise ValueError(f"geçersiz kolon adı reddedildi: {col!r}")


class DbImporter:
    """Python dict → SQLite import; transaction garantili.

    DataImporter protokolünü uygular — DIP uyumlu.
    Bağımlılık: yalnızca _conn() ve _resolve_db_path() (store._connection).

    ImportMode stratejileri:
      MERGE        — tablo bazlı UPSERT (§6'daki strateji tablosu)
      REPLACE      — tablo temizle + INSERT
      SKIP_EXISTING — INSERT OR IGNORE (tüm tablolar)
    """

    # Tablolar ve MERGE modunda uygulanacak çakışma stratejisi (§6)
    _MERGE_STRATEGIES: ClassVar[dict[str, str]] = {
        "projects": "INSERT OR REPLACE",
        "messages": "INSERT OR IGNORE",
        "session_summaries": "INSERT OR IGNORE",
        "work_plans": "INSERT OR REPLACE",
        "calendar_events": "INSERT OR REPLACE",
        "scheduled_tasks": "INSERT OR REPLACE",
        "user_settings": "INSERT OR REPLACE",
        "bridge_calls": "INSERT OR IGNORE",
        "token_usage": "INSERT OR IGNORE",
    }

    # Import sırasında atlanacak tablolar (§2.2, §6)
    _SKIP_TABLES: ClassVar[frozenset[str]] = frozenset(
        {"totp_lockouts", "seen_messages"}
    )

    # SEC-SKILL-P16A-034: zamanlanmış görevler `run_bridge` ile kalıcı ajan
    # yürütmesine dönüşür (scheduler yeniden yükleme) ve yedekten gelen satır
    # oluşturma doğrulamasından geçmez — arşivle geri yüklenmez.
    _UNTRUSTED_TABLES: ClassVar[frozenset[str]] = frozenset({"scheduled_tasks"})

    # Import edilmesine izin verilen tablolar — DbExporter'ın ürettiği şema
    # (SEC-INJ-1). Bu küme dışındaki her ad reddedilir; böylece yedek dosyası
    # ne keyfi tabloya yazabilir ne de _SKIP_TABLES'ı nitelenmiş/tırnaklı bir
    # adla (ör. `main.totp_lockouts`) atlatabilir.
    _ALLOWED_TABLES: ClassVar[frozenset[str]] = frozenset(
        {
            "projects",
            "messages",
            "session_summaries",
            "work_plans",
            "calendar_events",
            "scheduled_tasks",
            "user_settings",
            "bridge_calls",
            "token_usage",
        }
    )

    def __init__(self, guard: _IdentifierGuard | None = None) -> None:
        """Args:
            guard: Identifier doğrulayıcı (DIP — test için enjekte edilebilir).
        """
        self._guard = guard or _IdentifierGuard(self._ALLOWED_TABLES)

    # ------------------------------------------------------------------
    # DataImporter Protokolü
    # ------------------------------------------------------------------

    async def import_data(self, data: dict, mode: ImportMode) -> ImportResult:
        """Veriyi belirtilen mod ile veritabanına yazar.

        Import öncesi otomatik snapshot alınır: /tmp/pre_import_backup.db

        Args:
            data: DbExporter.export() çıktısı — {tablo_adı: [row_dict, ...]}
            mode: Çakışma çözüm stratejisi (MERGE / REPLACE / SKIP_EXISTING)

        Returns:
            ImportResult (tables_processed, rows_inserted, rows_skipped, errors)
        """
        await asyncio.to_thread(self._take_snapshot)
        return await asyncio.to_thread(self._sync_import, data, mode)

    # ------------------------------------------------------------------
    # Özel yardımcılar
    # ------------------------------------------------------------------

    def _take_snapshot(self) -> None:
        """Import öncesi DB dosyasını süreç sahibine özel geçici dizine kopyalar."""
        src = _resolve_db_path()
        if not src.exists():
            logger.warning("Snapshot alınamadı — DB dosyası bulunamadı: %s", src)
            return
        snapshot = _snapshot_path()
        shutil.copy2(src, snapshot)
        logger.info("Pre-import snapshot alındı: %s → %s", src, snapshot)

    def _sync_import(self, data: dict, mode: ImportMode) -> ImportResult:
        """Tüm tabloları tek transaction'da yazar.

        BUG-DATA-4: Geri yükleme `foreign_keys=OFF` ile çalışır. Yedek dosyasındaki
        tablo sırası garanti değildir (REPLACE modu her tabloyu önce boşaltır),
        bu yüzden ara adımlarda referans bütünlüğü geçici olarak bozulabilir —
        açık bırakılırsa geçerli bir yedek bile import edilemezdi. Import
        bittikten sonra `PRAGMA foreign_key_check` ile sonuç doğrulanır ve
        kalan yetim satırlar `result.errors`'a yazılır.
        """
        result = ImportResult()

        with _conn(foreign_keys=False) as con:
            for table, rows in data.items():
                if table in self._SKIP_TABLES:
                    logger.debug("Tablo atlandı (skip list): %s", table)
                    continue

                # SEC-INJ-1: tablo adı yedek dosyasından gelir — allowlist dışı
                # her ad SQL'e hiç gömülmeden reddedilir.
                if not self._guard.is_allowed_table(table):
                    result.errors.append(f"{table!r}: bilinmeyen tablo — reddedildi")
                    logger.warning(
                        "İzin verilmeyen tablo adı reddedildi (SEC-INJ-1): %r", table
                    )
                    continue

                if table in self._UNTRUSTED_TABLES:
                    count = len(rows) if isinstance(rows, list) else 0
                    result.rows_skipped[table] = count
                    logger.warning(
                        "Tablo arşivden geri yüklenmez (SEC-SKILL-P16A-034): "
                        "%s — %d satır atlandı", table, count,
                    )
                    continue

                if not isinstance(rows, list):
                    result.errors.append(
                        f"{table}: beklenen list, alınan {type(rows).__name__}"
                    )
                    continue

                result.tables_processed.append(table)

                if not rows:
                    result.rows_inserted[table] = 0
                    result.rows_skipped[table] = 0
                    continue

                try:
                    inserted, skipped = self._import_table(con, table, rows, mode)
                    result.rows_inserted[table] = inserted
                    result.rows_skipped[table] = skipped
                    logger.debug(
                        "Tablo import: %s — eklenen=%d atlanan=%d",
                        table, inserted, skipped,
                    )
                except Exception as exc:  # noqa: BLE001
                    result.errors.append(f"{table}: {exc}")
                    logger.error("Tablo import hatası — %s: %s", table, exc)

            # Hiç satır yazılmadıysa (tüm tablolar reddedildi/boş) DB değişmedi —
            # doğrulamaya gerek yok. SEC-INJ-1 testleri bu yolda hiçbir SQL
            # çalışmamasını da şart koşuyor.
            if sum(result.rows_inserted.values()) > 0:
                self._check_integrity(con, result)

        total = sum(result.rows_inserted.values())
        logger.info(
            "DbImporter tamamlandı: mode=%s toplam_eklenen=%d hata=%d",
            mode.value, total, len(result.errors),
        )
        return result

    @staticmethod
    def _check_integrity(con, result: ImportResult) -> None:
        """Import sonrası referans bütünlüğünü doğrular (BUG-DATA-4).

        `foreign_keys=OFF` altında yazıldığı için yedek dosyası tutarsızsa
        yetim satır kalabilir. Import'u geri almayız (kısmi veri hiç veriden
        iyidir, `/tmp/pre_import_backup.db` snapshot'ı zaten mevcut) — bulgu
        `result.errors`'a yazılır ve kullanıcıya raporlanır.
        """
        try:
            violations = con.execute("PRAGMA foreign_key_check").fetchall()
        except Exception as exc:  # noqa: BLE001
            logger.warning("foreign_key_check çalıştırılamadı: %s", exc)
            return
        # Satır satır değil, tablo bazında özetle — ihlal sayısı binlerce olabilir.
        per_table: dict[str, int] = {}
        for row in violations:
            per_table[row[0]] = per_table.get(row[0], 0) + 1
        if not per_table:
            return
        summary = ", ".join(f"{tbl}={cnt}" for tbl, cnt in sorted(per_table.items()))
        result.errors.append(f"referans bütünlüğü uyarısı — yetim satır: {summary}")
        logger.warning("Import sonrası yetim satır tespit edildi: %s", summary)

    def _import_table(
        self,
        con,
        table: str,
        rows: list[dict],
        mode: ImportMode,
    ) -> tuple[int, int]:
        """Tek tabloyu verilen mod ile yazar.

        Returns:
            (inserted, skipped) satır sayıları.

        Raises:
            ValueError: Kolon adı geçerli bir identifier değilse (SEC-INJ-1) —
                hiçbir SQL çalıştırılmadan önce, DELETE dahil.
        """
        columns = list(rows[0].keys())
        self._guard.validate_columns(columns)

        # SEC-SKILL-P16A-033: güvenlik durumu anahtarları arşivden geri yazılmaz.
        dropped = 0
        if table == "user_settings":
            kept = [r for r in rows if not ProtectedSettings.is_protected(r.get("key"))]
            dropped = len(rows) - len(kept)
            rows = kept
            if dropped:
                logger.warning(
                    "Korumalı ayar anahtarı arşivden geri yüklenmedi "
                    "(SEC-SKILL-P16A-033): %d satır atlandı", dropped,
                )

        inserted, skipped = self._write_table(con, table, rows, columns, mode)
        return inserted, skipped + dropped

    def _write_table(
        self,
        con,
        table: str,
        rows: list[dict],
        columns: list[str],
        mode: ImportMode,
    ) -> tuple[int, int]:
        """Süzülmüş satırları moda göre yazar."""
        col_names = ", ".join(columns)
        placeholders = ", ".join("?" * len(columns))

        if mode == ImportMode.REPLACE:
            return self._import_replace(con, table, rows, col_names, placeholders)

        if mode == ImportMode.SKIP_EXISTING:
            return self._import_with_stmt(
                con, table, rows, col_names, placeholders,
                prefix="INSERT OR IGNORE",
            )

        # MERGE — tablo bazlı strateji
        prefix = self._MERGE_STRATEGIES.get(table, "INSERT OR IGNORE")
        return self._import_with_stmt(
            con, table, rows, col_names, placeholders, prefix=prefix
        )

    def _import_replace(
        self,
        con,
        table: str,
        rows: list[dict],
        col_names: str,
        placeholders: str,
    ) -> tuple[int, int]:
        """REPLACE modu: tabloyu temizle + tüm satırları INSERT."""
        delete_stmt = f"DELETE FROM {table}"  # noqa: S608
        if table == "user_settings":
            # Güncel güvenlik durumu (jeton sayacı vb.) arşivle birlikte silinmez.
            delete_stmt += f" WHERE {ProtectedSettings.keep_clause()}"
        con.execute(delete_stmt)
        stmt = (
            f"INSERT INTO {table} ({col_names}) VALUES ({placeholders})"  # noqa: S608
        )
        for row in rows:
            con.execute(stmt, list(row.values()))
        return len(rows), 0

    def _import_with_stmt(
        self,
        con,
        table: str,
        rows: list[dict],
        col_names: str,
        placeholders: str,
        prefix: str,
    ) -> tuple[int, int]:
        """Verilen INSERT prefix'iyle her satırı dener; rowcount ile inserted/skipped sayar."""
        stmt = (
            f"{prefix} INTO {table} ({col_names}) VALUES ({placeholders})"  # noqa: S608
        )
        inserted = 0
        skipped = 0
        for row in rows:
            cursor = con.execute(stmt, list(row.values()))
            if cursor.rowcount > 0:
                inserted += 1
            else:
                skipped += 1
        return inserted, skipped
