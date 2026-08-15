"""SEC-INJ-4 — BackupReader decompression bomb koruması birim testleri.

Test kapsamı:
    - v1 (şifresiz) bomba dosyası → ValueError (sınır aşımı)
    - v2 (şifreli) bomba dosyası → ValueError (şifre çözme sonrası da sınırlı)
    - Sınırın altındaki normal yedek → sorunsuz okunur (regresyon yok)
    - Kesik/bozuk zlib akışı → zlib.error (zlib.decompress ile aynı hata ailesi)
"""
from __future__ import annotations

import hashlib
import struct
import tempfile
import zlib
from pathlib import Path

import pytest

from backend.features.backup._cipher import BackupCipher
from backend.features.backup._manifest import BackupManifest
from backend.features.backup._reader import BackupReader
from backend.features.backup._serializer import MsgpackSerializer
from backend.features.backup._writer import (
    FORMAT_VERSION_V1,
    FORMAT_VERSION_V2,
    MAGIC,
    BackupWriter,
)

# Testler hızlı kalsın diye küçük sınır / küçük bomba kullanılır.
_TEST_LIMIT = 256 * 1024          # 256 KB
_BOMB_RAW_SIZE = 4 * 1024 * 1024  # 4 MB sıfır → birkaç KB sıkıştırılmış


# ---------------------------------------------------------------------------
# Fixtures / yardımcılar
# ---------------------------------------------------------------------------


@pytest.fixture()
def serializer() -> MsgpackSerializer:
    return MsgpackSerializer()


@pytest.fixture()
def cipher() -> BackupCipher:
    return BackupCipher("test-secret-key")


def _write_raw_backup(path: Path, version: int, body: bytes) -> None:
    """Elle .99rb dosyası üretir — checksum body üzerinden hesaplanır."""
    checksum = hashlib.sha256(body).hexdigest()
    path.write_bytes(
        MAGIC + struct.pack(">H", version) + checksum.encode("ascii") + body
    )


# ---------------------------------------------------------------------------
# Bomba testleri
# ---------------------------------------------------------------------------


class TestDecompressionBomb:
    def test_v1_bomb_raises_value_error(self, serializer: MsgpackSerializer) -> None:
        """Küçük ama aşırı sıkıştırılmış v1 dosyası sınırı aşınca iptal edilmeli."""
        compressed = zlib.compress(b"\x00" * _BOMB_RAW_SIZE, 9)
        assert len(compressed) < _TEST_LIMIT   # dosya sınırdan küçük — bomba senaryosu

        reader = BackupReader(serializer, max_decompressed_bytes=_TEST_LIMIT)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "bomb.99rb"
            _write_raw_backup(path, FORMAT_VERSION_V1, compressed)
            with pytest.raises(ValueError, match="decompression bomb"):
                reader.read(path)

    def test_v2_bomb_raises_value_error(
        self,
        serializer: MsgpackSerializer,
        cipher: BackupCipher,
    ) -> None:
        """Şifre çözme sonrası açılan veri de sınıra tabi olmalı."""
        compressed = zlib.compress(b"\x00" * _BOMB_RAW_SIZE, 9)
        nonce, ciphertext = cipher.encrypt(compressed)

        reader = BackupReader(
            serializer, cipher=cipher, max_decompressed_bytes=_TEST_LIMIT
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "bomb_v2.99rb"
            _write_raw_backup(path, FORMAT_VERSION_V2, nonce + ciphertext)
            with pytest.raises(ValueError, match="decompression bomb"):
                reader.read(path)

    def test_truncated_stream_raises_zlib_error(
        self, serializer: MsgpackSerializer
    ) -> None:
        """Kesik zlib akışı sessizce yarım veri döndürmemeli."""
        good = zlib.compress(b"x" * 4096, 9)
        truncated = good[: len(good) // 2]

        reader = BackupReader(serializer)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "truncated.99rb"
            _write_raw_backup(path, FORMAT_VERSION_V1, truncated)
            with pytest.raises(zlib.error):
                reader.read(path)


# ---------------------------------------------------------------------------
# Regresyon — sınırın altındaki yedekler etkilenmemeli
# ---------------------------------------------------------------------------


class TestNoRegressionUnderLimit:
    def test_normal_backup_still_readable(self, serializer: MsgpackSerializer) -> None:
        """Sınırın altındaki gerçek yedek dosyası aynen okunabilmeli."""
        manifest = BackupManifest.create(
            scope_flags={"db": True, "files": True},
            table_row_counts={"messages": 2},
            file_count=1,
        )
        db_data = {"messages": [{"id": 1, "text": "hello"}, {"id": 2, "text": "world"}]}
        file_data = {"conv_history/a.json": b"{}" * 1024}

        writer = BackupWriter(serializer)
        reader = BackupReader(serializer, max_decompressed_bytes=_TEST_LIMIT)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "normal.99rb"
            writer.write(path, manifest, db_data, file_data)
            _, read_db, read_files = reader.read(path)

        assert read_db == db_data
        assert read_files == file_data

    def test_payload_just_under_limit_is_read_fully(
        self, serializer: MsgpackSerializer
    ) -> None:
        """Sınıra yakın (ama altında) payload parça parça çözülüp eksiksiz dönmeli."""
        blob = b"A" * (_TEST_LIMIT // 2)
        payload = {"manifest": {}, "db": {}, "files": {"big.bin": blob}}
        compressed = zlib.compress(serializer.serialize(payload), 9)

        reader = BackupReader(serializer, max_decompressed_bytes=_TEST_LIMIT)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "near_limit.99rb"
            _write_raw_backup(path, FORMAT_VERSION_V1, compressed)
            _, _, file_data = reader.read(path)

        assert file_data["big.bin"] == blob
