"""BacklogFormat stratejileri — checkbox ve table format için parse/update implementasyonları.

Desteklenen formatlar
---------------------
CheckboxFormat  : - [ ] ITEM-001 Açıklama   (my-project ve legacy 99-root)
TableFormat     : | ITEM-001 | Başlık | ...  (99-root güncel formatı)

OCP: Yeni format → yeni Strategy sınıfı; mevcut sınıflar değişmez.
SRP: Format algılama, parse, write — her biri ayrı sorumlulukta.
DIP: BacklogParser somut sınıflara değil, bu modülün factory'sine bağımlıdır.
"""
from __future__ import annotations

import re
import logging
from pathlib import Path
from typing import NotRequired, TypedDict

from ._after_tag import split_after_tag
from ._model_tag import split_model_tag

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Ortak tipler
# ---------------------------------------------------------------------------

class BacklogItem(TypedDict):
    item_id: str    # "SEC-001", "SCAN-DEPTH-1", "BUG-BE-007" gibi
    text: str       # tam satır metni
    line_no: int    # 0-based satır numarası
    prefix: str     # "SEC", "SCAN", "BUG" vb. (ilk segment)
    # EXEC-ITEM-MODEL-1: kimliğin ardındaki `[@<model>/<effort>]` etiketi (yalnız varsa;
    # ham, doğrulanmamış). Etiket varsa `text`'ten ayıklanmıştır. Çözülmüş model/effort ve
    # kaynağı (force/tag/rule/run) `routing.ItemModelRouter`'ın `ItemRoute`'undadır.
    model_tag: NotRequired[str]
    effort_tag: NotRequired[str]
    # EXEC-ITEM-DEPS-1: kimliğin ardındaki `[after:A-1,B-2]` etiketi (yalnız varsa; `text`'ten
    # ayıklanmıştır). `after_invalid`: etiketteki biçimi tutmayan parçalar (madde engelli kalır).
    after: NotRequired[list[str]]
    after_invalid: NotRequired[list[str]]


# ---------------------------------------------------------------------------
# Regex sabitleri
# ---------------------------------------------------------------------------

# Multi-segment ID: en az iki tire-ayrılmış parça; en az bir rakam içermeli.
# Eşleşenler: SEC-001, SCAN-DEPTH-1, BUG-BE-007, LOG-B001, UIGAP-001, VAL-MEDIA-1
_ITEM_ID_RE = re.compile(r"\b([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+)\b")

# Checkbox format satırları: - [ ] / - [~] / - [x] / - [!]
# [!] = max retry'a ulaşıp kilitlenmiş (artık denemenez)
_CHECKBOX_RE = re.compile(r"^- \[[ x~!]\]", re.MULTILINE)

# Retry limit — bu kadar denemeden sonra item [!] ile kilitlenir.
MAX_RETRIES = 3

# Retry sayacı satır sonuna eklenir: " (1/3 başarısız)"
# Öndeki boşluk desende değil `_remove_with_leading_space`'te elenir (S8786: baştaki `\s*`
# uzun boşluk dizisinde her konumdan yeniden deneniyordu).
_RETRY_RE = re.compile(r"\((\d+)/\d+\s*başarısız\)")

# EXEC-WT-1: worktree modunda birleştirme durumu satır sonuna yazılır. Bu
# işaretli satırlar `[~]` kalır; `reset_stranded_items` onları `[ ]`'e ÇEVİRMEZ
# ve `get_pending_items` pending listesine ALMAZ — iş sessizce yeniden yapılmaz.
PENDING_MERGE_MARK = "⏸ birleştirme bekliyor:"
MERGE_FAILED_MARK = "⚠️ birleştirilemedi:"
_MERGE_MARKER_PARTS_RE = re.compile(
    r"(?:⏸|⚠️?)\s*(birleştirme bekliyor|birleştirilemedi):\s*(\S+)"
)
_MERGE_MARKER_RE = _MERGE_MARKER_PARTS_RE  # öndeki boşluk `_remove_with_leading_space`'te

# EXEC-ORPHAN-1: önceki bir koşunun sahipsiz dalı kurtarılamadıysa madde `[ ]`'e
# döner ve satıra önceki denemenin yeri yazılır. Bu not `_MERGE_MARKER_RE` ile
# EŞLEŞMEZ — madde yeniden dağıtılır, ajan eski commit'i satırdan görür; dal silinmez.
_PREVIOUS_ATTEMPT_RE = re.compile(
    r"\(önceki deneme (exec/\S+) dalında, commit [0-9a-f]+\)"
)

# Table format satırları: | [🔄]ID | ...
# re.MULTILINE: ^ her satır başına eşleşir; search() ile çok satırlı içerikte de çalışır.
_IN_PROGRESS_MARKER = "🔄"
_TABLE_ROW_RE = re.compile(
    r"^\|\s*(" + re.escape(_IN_PROGRESS_MARKER) + r")?([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+)\s*\|",
    re.MULTILINE,
)

# Tamamlandı / ertelenmiş bölüm başlıkları — bu satırdan sonra item aramayı durdur.
#
# AUDIT-011: Eski desen (`^##\s+.*(?:…)`) durdurucu kelimeyi başlığın HERHANGİ
# bir yerinde arıyordu; `## 🟠 Kullanıcı hikâyeleri` ya da
# `## 🟠 Yüksek — Deferred sonrası temizlik` gibi masum başlıklar dosyanın
# kalanındaki tüm aktif item'ları sessizce gizliyordu. Yeni kural:
#   1. `##` sonrası yalnızca dekoratif önek (emoji, tire, boşluk) atlanır,
#   2. durdurucu kelime başlığın BAŞINDA ve kelime sınırlı olmalıdır,
#   3. `Kullanıcı` tek başına yetmez — ardından bir aksiyon kelimesi gelmelidir
#      ("Kullanıcı Eylemi Gereken" durdurur, "Kullanıcı hikâyeleri" durdurmaz).
_SECTION_DECOR_RE = r"[^\w✅]*"   # emoji / işaret / boşluk öneki

_STOP_HEADINGS_RE = (
    r"✅"
    r"|Tamamlan\w*"
    r"|Ertelen\w*"
    r"|Deferred\b"
    r"|Kullan[ıi]c[ıi]\s+(?:Eylem|Aksiyon|Onay|Müdahale|Karar|Girdi|Doğrulama)\w*"
)

_COMPLETED_SECTION_RE = re.compile(
    r"^##\s+" + _SECTION_DECOR_RE + r"(?:" + _STOP_HEADINGS_RE + r")",
    re.IGNORECASE,
)

# EXEC-ITEM-DEPS-1: yalnız "bitmiş" bölümler (tablo formatında orada duran satır tamamlanmıştır).
_COMPLETED_HEADING_RE = re.compile(
    r"^##\s+" + _SECTION_DECOR_RE + r"(?:✅|Tamamlan\w*)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Yardımcı fonksiyonlar
# ---------------------------------------------------------------------------

def _has_digit(s: str) -> bool:
    """ID'nin en az bir rakam içerdiğini doğrula (false-positive'leri filtreler)."""
    return any(c.isdigit() for c in s)


def _find_id(line: str) -> str | None:
    """Satırdan ilk geçerli item ID'sini döndür; bulunamazsa None."""
    for m in _ITEM_ID_RE.finditer(line):
        candidate = m.group(1)
        if _has_digit(candidate):
            return candidate
    return None


def _line_has_id(line: str, item_id: str) -> bool:
    """Satırda item_id token-sınırlı olarak geçiyor mu?

    Naive ``item_id in line`` substring eşleşmesi yanlış pozitif yaratıyor:
    örn. ``PAY-009`` IDsi başka bir item'ın açıklamasında "PAY-009"
    olarak geçtiğinde mark_done/mark_failed yanlış satırı işaretliyordu.

    Burada ID'nin iki yanı da alfanumerik/tire OLMAYAN sınırlarla
    çerçeveleniyor: ``EXTRAPAY-009``, ``PAY-0091``, ``PAY-009-FIX``
    gibi prefix/suffix uzantıları artık eşleşmiyor.
    """
    pattern = re.compile(
        r"(?<![A-Z0-9\-])" + re.escape(item_id) + r"(?![A-Z0-9\-])"
    )
    return bool(pattern.search(line))


def _item_line_indices(lines: list[str], item_id: str) -> list[int]:
    """item_id'nin işaretlenebileceği satır indeksleri — ID'si KENDİSİ olan satırlar.

    `_line_has_id` ID'yi satırın herhangi bir yerinde bulur; başka bir maddenin
    açıklamasında anılan ID (ör. `⛔ PAY-009 BİTMEDEN BAŞLAMA`) madde satırından
    ÖNCE geliyorsa işaretleme yanlış satıra gidiyordu (EXEC-WT-1 ⛔ sözdizimiyle
    sık hale geldi). Satırın ilk geçerli ID'si item_id olan satırlar varsa
    YALNIZ onlar döner — başka maddenin satırına asla dokunulmaz; hiç yoksa
    eski davranış (ID'yi anan satırlar) sürer.
    """
    own: list[int] = []
    mentions: list[int] = []
    for i, line in enumerate(lines):
        if not _line_has_id(line, item_id):
            continue
        (own if _find_id(line) == item_id else mentions).append(i)
    return own or mentions


def has_merge_marker(line: str) -> bool:
    """Satır worktree birleştirme işareti (⏸ / ⚠️) taşıyor mu?"""
    return bool(_MERGE_MARKER_RE.search(line))


def _remove_with_leading_space(pattern: re.Pattern[str], line: str) -> str:
    """`re.sub(r"\\s*" + desen, "", line)` eşleniği, doğrusal: her eşleşme hemen önündeki
    boşlukla birlikte silinir (S8786 — öndeki `\\s*` desene konmaz)."""
    parts: list[str] = []
    pos = 0
    for m in pattern.finditer(line):
        parts.append(line[pos:m.start()].rstrip())
        pos = m.end()
    parts.append(line[pos:])
    return "".join(parts)


def _strip_merge_marker(line: str) -> str:
    """Satırdan birleştirme işaretini (varsa) kaldır; newline korunur."""
    return _remove_with_leading_space(_MERGE_MARKER_RE, line)


def merge_marker(line: str) -> tuple[str, str] | None:
    """Satırdaki birleştirme işareti: ("pending_merge" | "merge_failed", dal) ya da None."""
    m = _MERGE_MARKER_PARTS_RE.search(line)
    if not m:
        return None
    kind = "pending_merge" if m.group(1) == "birleştirme bekliyor" else "merge_failed"
    return kind, m.group(2)


def previous_attempt_note(branch: str, sha: str) -> str:
    """EXEC-ORPHAN-1: `[ ]`'e geri verilen maddenin satırına yazılan not."""
    return f"(önceki deneme {branch} dalında, commit {sha[:12]})"


def previous_attempt_branch(line: str) -> str | None:
    """Satırda "önceki deneme <dal> dalında" notu varsa o dal."""
    m = _PREVIOUS_ATTEMPT_RE.search(line)
    return m.group(1) if m else None


def _hand_back_line(line: str, marker: str, note: str) -> str:
    """İşaret + eski not silinir, `marker` → `- [ ]`/boş, `note` sona eklenir."""
    clean = _remove_with_leading_space(_PREVIOUS_ATTEMPT_RE, _strip_merge_marker(line))
    return _append_suffix(clean.replace(marker, "- [ ]" if marker == "- [~]" else "", 1), note)


def _append_suffix(line: str, suffix: str) -> str:
    """Satır sonuna (newline'dan önce) ek yaz."""
    has_newline = line.endswith("\n")
    body = line.rstrip("\n").rstrip()
    return f"{body} {suffix}" + ("\n" if has_newline else "")


def _atomic_write(path: Path, lines: list[str]) -> None:
    """Dosyayı .tmp aracılığıyla atomik yaz; yarım yazma riski yok."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(lines), encoding="utf-8")
    tmp.replace(path)


def _make_item(item_id: str, line: str, line_no: int, prefix: str) -> BacklogItem:
    """BacklogItem kur; model (EXEC-ITEM-MODEL-1) ve bağımlılık (EXEC-ITEM-DEPS-1) etiketleri metinden ayıklanır."""
    text, after = split_after_tag(line.rstrip("\n"), item_id)
    text, tag = split_model_tag(text, item_id)
    item = BacklogItem(item_id=item_id, text=text, line_no=line_no, prefix=prefix)
    if after is not None:
        item["after"] = list(after.ids)
        if after.invalid:
            item["after_invalid"] = list(after.invalid)
    if tag is not None:
        item["model_tag"] = tag.model
        item["effort_tag"] = tag.effort
    return item


def retry_count(line: str) -> int:
    """Satırdaki ` (N/3 başarısız)` sayacı; yoksa 0 (EXEC-ITEM-MODEL-1 yükseltmesi okur)."""
    return _extract_retry_count(line)


def _extract_retry_count(line: str) -> int:
    """Satırdaki retry sayacını döndür; yoksa 0."""
    m = _RETRY_RE.search(line)
    return int(m.group(1)) if m else 0


def _strip_retry_marker(line: str) -> str:
    """Satırdan retry sayacı işaretini (varsa) kaldır."""
    return _remove_with_leading_space(_RETRY_RE, line)


def _append_retry_marker(line: str, count: int) -> str:
    """Satırın sonuna retry sayacını ekle; varsa önce mevcut işareti kaldırır.

    Newline'ı korur: ``"- [ ] X\n"`` → ``"- [ ] X (1/3 başarısız)\n"``.
    """
    stripped = _strip_retry_marker(line)
    has_newline = stripped.endswith("\n")
    body = stripped.rstrip("\n").rstrip()
    return f"{body} ({count}/{MAX_RETRIES} başarısız)" + ("\n" if has_newline else "")


# ---------------------------------------------------------------------------
# Format algılama (factory)
# ---------------------------------------------------------------------------

def detect_format(path: Path) -> "CheckboxFormat | TableFormat":
    """BACKLOG.md formatını algıla; uygun strateji nesnesini döndür.

    Öncelik:
      1. Checkbox satırı varsa → CheckboxFormat (my-project + eski 99-root)
      2. Tablo satırı varsa   → TableFormat (güncel 99-root)
      3. Varsayılan           → CheckboxFormat
    """
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return CheckboxFormat()

    if _CHECKBOX_RE.search(content):
        return CheckboxFormat()
    if _TABLE_ROW_RE.search(content):
        return TableFormat()
    return CheckboxFormat()


# ---------------------------------------------------------------------------
# CheckboxFormat strateji
# ---------------------------------------------------------------------------

class CheckboxFormat:
    """Checkbox tabanlı BACKLOG.md formatını işler.

    Desteklenen satırlar:
      - [ ] ITEM-001 Açıklama   → pending
      - [~] ITEM-001 Açıklama   → in_progress
      - [x] ITEM-001 Açıklama   → done

    Legacy formatındaki köşeli parantez ID'leri de desteklenir:
      - [ ] [UIGAP-001] **Başlık** — açıklama
    """

    def get_pending_items(self, path: Path, prefix: str = "") -> list[BacklogItem]:
        """Bekleyen (- [ ]) item'ları döndür.

        Tamamlandı / Ertelenmiş / Deferred / Kullanıcı bölümlerine girilince
        item aramaya devam edilmez — bu bölümlerdeki `- [ ]` satırları
        executor tarafından çalıştırılmamalıdır.
        """
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        items: list[BacklogItem] = []
        in_completed = False

        for line_no, line in enumerate(lines):
            if _COMPLETED_SECTION_RE.match(line):
                in_completed = True
                continue
            if in_completed:
                continue
            # AUDIT-011: girintili alt-liste satırları (`  - [ ] …`) bağımsız
            # item değildir — checkbox item'ı satır BAŞINDA olmalı
            # (`detect_format`'taki `_CHECKBOX_RE` ile aynı kural).
            if not line.startswith("- [ ]"):
                continue
            # EXEC-WT-1: birleştirme işaretli satır elle `[ ]`'e çevrilse bile
            # işaret kaldırılmadan yeniden denenmez (dal hâlâ duruyor olabilir).
            if has_merge_marker(line):
                continue
            item_id = _find_id(line)
            if not item_id:
                continue
            item_prefix = item_id.split("-")[0]
            if prefix and item_prefix != prefix.upper():
                continue
            items.append(_make_item(item_id, line, line_no, item_prefix))
        return items

    def mark_in_progress(self, path: Path, item_id: str) -> bool:
        """- [ ] → - [~]."""
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i in _item_line_indices(lines, item_id):
            line = lines[i]
            if "- [ ]" in line:
                lines[i] = line.replace("- [ ]", "- [~]", 1)
                _atomic_write(path, lines)
                logger.debug("CheckboxFormat.mark_in_progress: %s işaretlendi.", item_id)
                return True
        logger.warning("CheckboxFormat.mark_in_progress: %s bulunamadı.", item_id)
        return False

    def mark_done(self, path: Path, item_id: str) -> bool:
        """- [ ] / - [~] / - [!] → - [x]; varsa retry sayacını ve birleştirme işaretini temizler."""
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i in _item_line_indices(lines, item_id):
            line = lines[i]
            for marker in ("- [ ]", "- [~]", "- [!]"):
                if marker in line:
                    clean = _strip_merge_marker(_strip_retry_marker(line))
                    lines[i] = clean.replace(marker, "- [x]", 1)
                    _atomic_write(path, lines)
                    logger.debug("CheckboxFormat.mark_done: %s tamamlandı.", item_id)
                    return True
        logger.warning("CheckboxFormat.mark_done: %s bulunamadı.", item_id)
        return False

    def mark_failed(self, path: Path, item_id: str) -> bool:
        """- [~] → - [ ] (sayaç+1) veya - [!] (MAX_RETRIES'a ulaşıldıysa kilitle).

        Mevcut sayaç ``" (N/3 başarısız)"`` formatında satır sonuna eklenir.
        Sayaç >= MAX_RETRIES olursa item ``- [!]`` ile kilitlenir; ``get_pending_items``
        bu satırları artık döndürmez, yani tekrar denenmez.
        """
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i in _item_line_indices(lines, item_id):
            line = lines[i]
            if "- [~]" not in line:
                continue
            new_count = _extract_retry_count(line) + 1
            clean = _strip_retry_marker(line)
            new_marker = "- [!]" if new_count >= MAX_RETRIES else "- [ ]"
            clean = clean.replace("- [~]", new_marker, 1)
            lines[i] = _append_retry_marker(clean, new_count)
            _atomic_write(path, lines)
            logger.info(
                "CheckboxFormat.mark_failed: %s sayaç=%d/%d %s",
                item_id, new_count, MAX_RETRIES,
                "(kilitlendi)" if new_count >= MAX_RETRIES else "(yeniden denenebilir)",
            )
            return True
        logger.warning("CheckboxFormat.mark_failed: %s [~] durumunda bulunamadı.", item_id)
        return False

    def revert_to_pending(self, path: Path, item_id: str) -> bool:
        """AUDIT-004: `- [~]` → `- [ ]`, retry sayacına DOKUNMADAN.

        Altyapı hatası (kota/Bridge/401/5xx) item'ın suçu değildir; item sadece
        bir sonraki koşuda yeniden denenebilir hale getirilir. Mevcut sayaç
        (varsa) olduğu gibi korunur — ne artar ne sıfırlanır.
        """
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i in _item_line_indices(lines, item_id):
            line = lines[i]
            if "- [~]" not in line:
                continue
            lines[i] = line.replace("- [~]", "- [ ]", 1)
            _atomic_write(path, lines)
            logger.info(
                "CheckboxFormat.revert_to_pending: %s sayaç artırılmadan pending'e döndü.",
                item_id,
            )
            return True
        logger.warning("CheckboxFormat.revert_to_pending: %s [~] durumunda bulunamadı.", item_id)
        return False

    def unlock_item(self, path: Path, item_id: str) -> bool:
        """AUDIT-004: `- [!]` → `- [ ]` ve retry sayacını temizle.

        `/backlog unlock <proje> <ID>` alt komutu tarafından çağrılır; kilitli
        (MAX_RETRIES'a ulaşmış) bir item'ı elle yeniden denenebilir yapar.
        """
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i in _item_line_indices(lines, item_id):
            line = lines[i]
            if "- [!]" not in line:
                continue
            lines[i] = _strip_retry_marker(line).replace("- [!]", "- [ ]", 1)
            _atomic_write(path, lines)
            logger.info("CheckboxFormat.unlock_item: %s kilidi açıldı.", item_id)
            return True
        return False

    def mark_pending_merge(self, path: Path, item_id: str, branch: str) -> bool:
        """EXEC-WT-1: `- [~]` kalır, satır sonuna ` ⏸ birleştirme bekliyor: <dal>` eklenir."""
        return self._set_merge_marker(path, item_id, f"{PENDING_MERGE_MARK} {branch}")

    def mark_merge_failed(self, path: Path, item_id: str, branch: str) -> bool:
        """EXEC-WT-1: işaret ` ⚠️ birleştirilemedi: <dal>` olur; satır `- [~]` kalır."""
        return self._set_merge_marker(path, item_id, f"{MERGE_FAILED_MARK} {branch}")

    def _set_merge_marker(self, path: Path, item_id: str, suffix: str) -> bool:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i in _item_line_indices(lines, item_id):
            line = lines[i]
            if "- [~]" not in line:
                continue
            lines[i] = _append_suffix(_strip_merge_marker(line), suffix)
            _atomic_write(path, lines)
            logger.info("CheckboxFormat: %s → %s", item_id, suffix)
            return True
        logger.warning("CheckboxFormat._set_merge_marker: %s [~] durumunda bulunamadı.", item_id)
        return False

    def hand_back(self, path: Path, item_id: str, note: str) -> bool:
        """EXEC-ORPHAN-1: `- [~]` → `- [ ]`, birleştirme işareti silinir, satıra `note` eklenir.

        Retry sayacına dokunulmaz — birleştirilemeyen dal maddenin suçu değildir.
        """
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i in _item_line_indices(lines, item_id):
            if "- [~]" not in lines[i]:
                continue
            lines[i] = _hand_back_line(lines[i], "- [~]", note)
            _atomic_write(path, lines)
            logger.info("CheckboxFormat.hand_back: %s → [ ] %s", item_id, note)
            return True
        logger.warning("CheckboxFormat.hand_back: %s [~] durumunda bulunamadı.", item_id)
        return False

    def annotate(self, path: Path, item_id: str, note: str) -> bool:
        """EXEC-QUEUE-COMMIT-FAIL-1: maddenin satırına (durumu ne olursa olsun) not ekle."""
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i in _item_line_indices(lines, item_id):
            if not lines[i].lstrip().startswith("- ["):
                continue
            lines[i] = _append_suffix(lines[i], note)
            _atomic_write(path, lines)
            return True
        logger.warning("CheckboxFormat.annotate: %s bulunamadı.", item_id)
        return False

    def reset_stranded_items(self, path: Path) -> int:
        """`- [~]` (in_progress) takılı kalan satırları `- [ ]`'a geri çevirir.

        Önceki çalıştırma çökme/iptal sonucu yarıda kestiyse, item'lar `- [~]`
        durumunda kalır ve `get_pending_items` onları görmez (sadece `- [ ]`
        döndürür). Bu metot yeni run() başlangıcında çağrılır → orphan'lar
        yeniden pending listesine girer.

        Returns:
            Geri çevrilen satır sayısı.
        """
        try:
            lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        except OSError:
            return 0
        changed = 0
        for i, line in enumerate(lines):
            # EXEC-WT-1: "birleştirme bekliyor / birleştirilemedi" satırları
            # takılı değil, bilinçli olarak bekletiliyor — dokunma.
            if "- [~]" in line and not has_merge_marker(line):
                lines[i] = line.replace("- [~]", "- [ ]", 1)
                changed += 1
        if changed:
            _atomic_write(path, lines)
            logger.info(
                "CheckboxFormat.reset_stranded_items: %d orphan item geri çevrildi (%s).",
                changed, path.name,
            )
        return changed


# ---------------------------------------------------------------------------
# TableFormat strateji
# ---------------------------------------------------------------------------

class TableFormat:
    """Markdown tablo tabanlı BACKLOG.md formatını işler (99-root güncel formatı).

    Satır formatı:
      | ITEM-001 | Başlık | Dosya | Not |

    Durum işaretleme:
      pending     : | ITEM-001 | ...
      in_progress : | 🔄ITEM-001 | ...    (🔄 prefiksi eklenir)
      done        : satır tamamen kaldırılır
      failed      : 🔄 prefiksi geri alınır → pending'e döner
    """

    def get_pending_items(self, path: Path, prefix: str = "") -> list[BacklogItem]:
        """Tablo satırlarından bekleyen item'ları döndür.

        in_progress (🔄 prefiksli) ve completed bölümlerdeki satırlar atlanır.
        """
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        items: list[BacklogItem] = []
        in_completed = False

        for line_no, line in enumerate(lines):
            # Tamamlandı bölümüne girildi mi?
            if _COMPLETED_SECTION_RE.match(line):
                in_completed = True
                continue
            if in_completed:
                continue

            m = _TABLE_ROW_RE.match(line)
            if not m:
                continue

            in_progress_flag = m.group(1)   # "🔄" veya None
            item_id = m.group(2)

            if not _has_digit(item_id):
                continue
            if in_progress_flag or has_merge_marker(line):
                # Zaten işleniyor / birleştirme bekliyor — atla
                continue

            item_prefix = item_id.split("-")[0]
            if prefix and item_prefix != prefix.upper():
                continue

            items.append(_make_item(item_id, line, line_no, item_prefix))
        return items

    def mark_in_progress(self, path: Path, item_id: str) -> bool:
        """ID hücresine 🔄 prefiksi ekle: | ITEM-001 | → | 🔄ITEM-001 |.

        Marker, regex eşleşmesindeki ID başlangıç ofsetine eklenir —
        `str.replace` ile "| ITEM" kalıbı aramak `|ITEM` / `|  ITEM` gibi
        boşluk varyasyonlarında sessiz no-op yapıp sahte True döndürüyordu.
        """
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i, line in enumerate(lines):
            m = _TABLE_ROW_RE.match(line)
            if not m or m.group(2) != item_id or m.group(1):
                # Yanlış satır, farklı ID, veya zaten in_progress
                continue
            lines[i] = line[: m.start(2)] + _IN_PROGRESS_MARKER + line[m.start(2):]
            _atomic_write(path, lines)
            logger.debug("TableFormat.mark_in_progress: %s işaretlendi.", item_id)
            return True
        logger.warning("TableFormat.mark_in_progress: %s bulunamadı.", item_id)
        return False

    def mark_done(self, path: Path, item_id: str) -> bool:
        """Satırı tablodan kaldır (done = artık pending listesinde değil)."""
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i, line in enumerate(lines):
            m = _TABLE_ROW_RE.match(line)
            if not m or m.group(2) != item_id:
                continue
            lines.pop(i)
            _atomic_write(path, lines)
            logger.debug("TableFormat.mark_done: %s satırı kaldırıldı.", item_id)
            return True
        logger.warning("TableFormat.mark_done: %s bulunamadı.", item_id)
        return False

    def mark_failed(self, path: Path, item_id: str) -> bool:
        """🔄 prefiksini kaldır → satır tekrar pending görünür.

        Marker, regex eşleşme ofsetleri üzerinden silinir (boşluk varyasyonlarına
        dayanıklı — mark_in_progress ile simetrik).
        """
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i, line in enumerate(lines):
            m = _TABLE_ROW_RE.match(line)
            if not m or m.group(2) != item_id or not m.group(1):
                # Yanlış satır, farklı ID, veya in_progress değil
                continue
            lines[i] = line[: m.start(1)] + line[m.end(1):]
            _atomic_write(path, lines)
            logger.debug("TableFormat.mark_failed: %s pending'e döndü.", item_id)
            return True
        logger.warning("TableFormat.mark_failed: %s [in_progress] bulunamadı.", item_id)
        return False

    def revert_to_pending(self, path: Path, item_id: str) -> bool:
        """AUDIT-004: 🔄 prefiksini kaldır → satır pending'e döner.

        TableFormat'ta retry sayacı yoktur (mark_failed zaten sayaç yazmaz),
        bu yüzden davranış mark_failed ile birebir aynıdır. LSP gereği aynı
        imza ile ayrıca tanımlanır: çağıran taraf iki formatı ayırt etmez.
        """
        return self.mark_failed(path, item_id)

    def unlock_item(self, path: Path, item_id: str) -> bool:
        """AUDIT-004: TableFormat'ta `[!]` kilidi kavramı yoktur — daima False.

        Tablo satırları sayaç tutmadığından kilitlenmez; açılacak bir kilit de
        yoktur. Çağıran taraf False'u "bu dosyada kilitli item bulunamadı"
        olarak yorumlar.
        """
        logger.debug("TableFormat.unlock_item: %s — tablo formatında kilit yok.", item_id)
        return False

    def mark_pending_merge(self, path: Path, item_id: str, branch: str) -> bool:
        """EXEC-WT-1: 🔄 kalır, satır sonuna birleştirme işareti eklenir."""
        return self._set_merge_marker(path, item_id, f"{PENDING_MERGE_MARK} {branch}")

    def mark_merge_failed(self, path: Path, item_id: str, branch: str) -> bool:
        """EXEC-WT-1: işaret "birleştirilemedi" olur; 🔄 kalır."""
        return self._set_merge_marker(path, item_id, f"{MERGE_FAILED_MARK} {branch}")

    def _set_merge_marker(self, path: Path, item_id: str, suffix: str) -> bool:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i, line in enumerate(lines):
            m = _TABLE_ROW_RE.match(line)
            if not m or m.group(2) != item_id or not m.group(1):
                continue
            lines[i] = _append_suffix(_strip_merge_marker(line), suffix)
            _atomic_write(path, lines)
            logger.info("TableFormat: %s → %s", item_id, suffix)
            return True
        logger.warning("TableFormat._set_merge_marker: %s [in_progress] bulunamadı.", item_id)
        return False

    def hand_back(self, path: Path, item_id: str, note: str) -> bool:
        """EXEC-ORPHAN-1: 🔄 kalkar, birleştirme işareti silinir, satıra `note` eklenir."""
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i, line in enumerate(lines):
            m = _TABLE_ROW_RE.match(line)
            if not m or m.group(2) != item_id or not m.group(1):
                continue
            lines[i] = _hand_back_line(line, _IN_PROGRESS_MARKER, note)
            _atomic_write(path, lines)
            logger.info("TableFormat.hand_back: %s → pending %s", item_id, note)
            return True
        logger.warning("TableFormat.hand_back: %s [in_progress] bulunamadı.", item_id)
        return False

    def annotate(self, path: Path, item_id: str, note: str) -> bool:
        """EXEC-QUEUE-COMMIT-FAIL-1: satıra not ekle (biten satır tablodan kalktıysa False)."""
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for i, line in enumerate(lines):
            m = _TABLE_ROW_RE.match(line)
            if not m or m.group(2) != item_id:
                continue
            lines[i] = _append_suffix(line, note.replace("|", "/"))
            _atomic_write(path, lines)
            return True
        logger.warning("TableFormat.annotate: %s satırı yok.", item_id)
        return False

    def reset_stranded_items(self, path: Path) -> int:
        """🔄 prefix ile takılı kalan satırları pending'e döndürür.

        Önceki çalıştırma çökme/iptal sonucu yarıda kestiyse, item'lar 🔄
        prefix'i ile kalır ve `get_pending_items` onları atlar. Yeni run()
        başlangıcında çağrılır → orphan'lar yeniden pending'e girer.

        Returns:
            Geri çevrilen satır sayısı.
        """
        try:
            lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        except OSError:
            return 0
        changed = 0
        for i, line in enumerate(lines):
            m = _TABLE_ROW_RE.match(line)
            if not m or not m.group(1) or has_merge_marker(line):
                continue
            lines[i] = line[: m.start(1)] + line[m.end(1):]
            changed += 1
        if changed:
            _atomic_write(path, lines)
            logger.info(
                "TableFormat.reset_stranded_items: %d orphan item geri çevrildi (%s).",
                changed, path.name,
            )
        return changed
