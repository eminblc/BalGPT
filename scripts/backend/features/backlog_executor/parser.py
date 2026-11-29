"""BacklogParser — BACKLOG.md dosyasından görev item'larını okur ve günceller.

Desteklenen formatlar (otomatik algılanır):
  Checkbox : - [ ] SEC-001 Açıklama  (my-project, eski 99-root)
  Table    : | SCAN-DEPTH-1 | Başlık | Dosya | Not |  (güncel 99-root)

SRP: Yalnızca format algılama + strateji delegasyonu — parse/write mantığı _formats.py'de.
DIP: Somut format sınıflarına doğrudan bağımlılık yok; detect_format() factory kullanılır.
"""
from __future__ import annotations

import logging
from pathlib import Path

from ._formats import (
    BacklogItem,          # re-export — runner.py bu modülden import eder
    CheckboxFormat,
    TableFormat,
    _atomic_write,
    detect_format,
)

__all__ = ["BacklogItem", "BacklogParser"]

logger = logging.getLogger(__name__)


class BacklogParser:
    """BACKLOG.md dosyasından görev item'larını okur ve durum geçişlerini uygular.

    Tek sorumluluk: format algılama + strateji seçimi.
    Parse/write detayları CheckboxFormat ve TableFormat sınıflarında.
    """

    def get_pending_items(
        self, backlog_path: Path, prefix: str = ""
    ) -> list[BacklogItem]:
        """Bekleyen backlog item'larını döndür.

        Args:
            backlog_path: BACKLOG.md dosyasının Path'i.
            prefix:       Opsiyonel prefix filtresi (örn. "SEC"). Boşsa tümü.

        Returns:
            BacklogItem listesi, orijinal dosya sırasıyla.
        """
        return detect_format(backlog_path).get_pending_items(backlog_path, prefix)

    def mark_in_progress(self, backlog_path: Path, item_id: str) -> bool:
        """Item'ı in_progress olarak işaretle.

        Returns:
            Değişiklik yapıldıysa True, item bulunamazsa False.
        """
        result = detect_format(backlog_path).mark_in_progress(backlog_path, item_id)
        if not result:
            logger.warning("BacklogParser.mark_in_progress: %s bulunamadı.", item_id)
        return result

    def mark_done(self, backlog_path: Path, item_id: str) -> bool:
        """Item'ı tamamlandı olarak işaretle.

        Returns:
            Değişiklik yapıldıysa True, item bulunamazsa False.
        """
        result = detect_format(backlog_path).mark_done(backlog_path, item_id)
        if not result:
            logger.warning("BacklogParser.mark_done: %s bulunamadı.", item_id)
        return result

    def mark_failed(self, backlog_path: Path, item_id: str) -> bool:
        """Item'ı başarısız olarak işaretle (yeniden denenebilir hale döner).

        Returns:
            Değişiklik yapıldıysa True, item bulunamazsa False.
        """
        result = detect_format(backlog_path).mark_failed(backlog_path, item_id)
        if not result:
            logger.warning("BacklogParser.mark_failed: %s bulunamadı.", item_id)
        return result

    def revert_to_pending(self, backlog_path: Path, item_id: str) -> bool:
        """AUDIT-004: Item'ı retry sayacına dokunmadan pending'e geri al.

        Altyapı hatalarında (kota, Bridge erişilemez, HTTP 401/5xx) kullanılır —
        `mark_failed`'ten farkı sayacı artırmaması, dolayısıyla item'ı `[!]`
        kilidine yaklaştırmamasıdır.

        Returns:
            Değişiklik yapıldıysa True, item bulunamazsa False.
        """
        result = detect_format(backlog_path).revert_to_pending(backlog_path, item_id)
        if not result:
            logger.warning("BacklogParser.revert_to_pending: %s bulunamadı.", item_id)
        return result

    def unlock_item(self, backlog_path: Path, item_id: str) -> bool:
        """AUDIT-004: Kilitli (`- [!]`) item'ı pending'e döndür, sayacı sıfırla.

        Returns:
            Kilit açıldıysa True; item yoksa veya kilitli değilse False.
        """
        return detect_format(backlog_path).unlock_item(backlog_path, item_id)

    def mark_pending_merge(self, backlog_path: Path, item_id: str, branch: str) -> bool:
        """EXEC-WT-1: Item `[~]` kalır, satıra "⏸ birleştirme bekliyor: <dal>" eklenir.

        Böyle işaretli satırlar ne `reset_stranded_items` ile pending'e döner
        ne de `get_pending_items` listesine girer.
        """
        return detect_format(backlog_path).mark_pending_merge(backlog_path, item_id, branch)

    def mark_merge_failed(self, backlog_path: Path, item_id: str, branch: str) -> bool:
        """EXEC-WT-1: Birleştirme ajanı dalı birleştiremedi — "⚠️ birleştirilemedi: <dal>"."""
        return detect_format(backlog_path).mark_merge_failed(backlog_path, item_id, branch)

    def hand_back(self, backlog_path: Path, item_id: str, note: str) -> bool:
        """EXEC-ORPHAN-1: Sahipsiz dalı kurtarılamayan madde `[~]` → `[ ]` + not.

        Birleştirme işareti silinir (madde yeniden dağıtılır), satıra
        "(önceki deneme <dal> dalında, commit <sha>)" eklenir; sayaç değişmez.
        """
        return detect_format(backlog_path).hand_back(backlog_path, item_id, note)

    def annotate(self, backlog_path: Path, item_id: str, note: str) -> bool:
        """EXEC-QUEUE-COMMIT-FAIL-1: maddenin satırına not ekle (durum değişmez)."""
        return detect_format(backlog_path).annotate(backlog_path, item_id, note)

    def reset_stranded_items(self, backlog_path: Path) -> int:
        """Önceki run'dan kalan in_progress (`- [~]` / 🔄) item'ları pending'e döndürür.

        Worktree birleştirme işareti (⏸ / ⚠️) taşıyan satırlar hariç (EXEC-WT-1).
        run() başlangıcında çağrılır → çökme veya iptal sonrası takılı item'lar
        yeniden işlenebilir hale gelir.

        Returns:
            Geri çevrilen satır sayısı (0 → orphan yok).
        """
        return detect_format(backlog_path).reset_stranded_items(backlog_path)

    def _atomic_write(self, path: Path, lines: list[str]) -> None:
        """Geriye dönük uyumluluk için korundu — _formats._atomic_write'ı delege eder."""
        _atomic_write(path, lines)
