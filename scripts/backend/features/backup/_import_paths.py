"""ImportPathPolicy — yedekten geri yazılabilecek dosya yollarının izin listesi.

SRP: Yalnızca "arşivdeki bu göreli yol data/ altına yazılabilir mi?" sorusunu
     yanıtlar. Yazma → LocalFileImporter; okuma → BackupReader.

Güvenlik (SEC-SKILL-P16A-034): Arşiv içeriği güvenilmez girdidir. Dışa aktarma
yalnızca belirli alt dizinleri ve tekil dosyaları paketler; içe aktarma da aynı
kümeyle sınırlanır — böylece arşiv `personal_agent.db`, `scheduler.db`,
`claude_sessions/` gibi çalışan sistemin dosyalarını ezemez.
"""
from __future__ import annotations

from pathlib import PurePosixPath

from ._env_exporter import ENV_FILE_KEY
from ._file_exporter import _SCOPE_TO_SUBDIR, _STANDALONE_FILES


class ImportPathPolicy:
    """data_dir'e göre göreli yolları dışa aktarma izin listesiyle denetler.

    İzin listesi LocalFileExporter / EnvExporter sabitlerinden türetilir; yeni
    bir dışa aktarma dizini eklendiğinde içe aktarma politikası otomatik uyar.
    """

    def __init__(
        self,
        allowed_dirs: frozenset[str] | None = None,
        allowed_files: frozenset[str] | None = None,
    ) -> None:
        """
        Args:
            allowed_dirs:  İçine yazılabilen üst düzey alt dizinler.
            allowed_files: Yazılabilen tekil dosyalar (data_dir kökünde).
        """
        self._dirs = (
            allowed_dirs
            if allowed_dirs is not None
            else frozenset(_SCOPE_TO_SUBDIR.values())
        )
        self._files = (
            allowed_files
            if allowed_files is not None
            else frozenset({*_STANDALONE_FILES, ENV_FILE_KEY})
        )

    def is_allowed(self, rel_path: str) -> bool:
        """Çözümlenmiş (normalize) göreli yol izin listesinde mi?"""
        parts = PurePosixPath(rel_path).parts
        if not parts:
            return False
        if len(parts) == 1:
            return parts[0] in self._files
        return parts[0] in self._dirs
