"""TTS öncesi konuşma metni normalizasyonu — RVOICE-TTSQ-1 (kök neden).

Analiz: `reports/done/voice_tts_kelime_yutma_analizi_2026-07-13.md`.
Bridge'in markdown süslü cevabı (backtick, `**bold**`, emoji, tablo çizgisi)
hiç temizlenmeden XTTS'e gidiyordu. XTTS'in BPE sözlüğünde backtick ve
emojiler **[UNK] token'ına** düşüyor; otoregresif decoder bilinmeyen token
gördüğünde hece tekrarına ("da da da") ve komşu kelimeyi yutmaya
(babbling) yatkınlaşıyor (Coqui XTTS v2'nin belgeli artefaktı).

Bu modül SRP: yalnızca TTS'e verilecek metni temizler/sadeleştirir — ekrana/
transcript'e giden metni DEĞİŞTİRMEZ. `VoiceMessenger.send_text()` /
`speak_full_detail()` ve `VoiceAnnouncer._push()` sentezden HEMEN ÖNCE bu
fonksiyonu çağırır (OCP — bu modül değişmeden yeni çağıranlar eklenebilir).

Uygulanan dönüşümler (sırayla):
    1. Markdown link  `[metin](url)`      -> yalnızca "metin"
    2. Kod bloğu      ` ```...``` `       -> iç metin (çitler atılır)
    3. Satır içi kod  `` `kod` ``         -> iç metin (backtick atılır)
    4. Başlıklar      `# Başlık`          -> "Başlık" (# işaretleri atılır)
    5. Kalın/italik   `**x**` `*x*` `__x__` -> "x" (işaretler atılır)
    6. Tablo satırları `| a | b |`        -> "a, b." (ayraç satırları atılır)
    7. Madde imleri   `- x` `* x` `• x`   -> "x." (cümleye çevrilir)
    8. Emoji          ✅ ⚠️ 🔴 vb.         -> atılır
    9. Em/en dash     `—` `–`             -> ", "
   10. URL            `https://...`       -> "bağlantı" / "link" (lang'e göre)
   11. Büyük-harf ID  `EXEC-EFFORT-FABLE-1` -> "EXEC EFFORT FABLE 1" (tire kaldırılır)
   12. Terim sözlüğü  `Repository pattern`  -> "ripozitori petırn", `vb.` -> "ve benzeri"
                      (RVOICE-AUDIT-006; `speech_terms_tr.json` + `data/voice_speech_terms.json`)
   13. Yüzde / saat   `%50`, `14:05`        -> "yüzde 50", "14 05" (yalnızca `lang="tr"`)
   14. Sayı okunuşu   `2026`               -> "iki bin yirmi altı" (yalnızca `lang="tr"`)
   15. Boşluk/satır sonu sıkıştırma       -> tek satır, tek boşluklu metin

RVOICE-TTSQ-5: cümle sonundaki `SAYI.` deseni (örn. "...2026.") coqui'nin
Türkçe cleaner'ındaki rakam+nokta ordinal regex'ine düşüp "ikibinyirmialtıncı"
gibi yanlış bir kelimeye dönüşüyordu; bitişik yazılmış "ikibinyirmialtı" da
XTTS'in BPE sözlüğünde dağılım-dışı parçalara bölünüp gevelemeye yol açıyordu.
12. adım (yalnızca Türkçe) 2+ haneli, başında sıfır olmayan, ondalık/versiyon
içermeyen bağımsız sayıları TTS'e gitmeden ÖNCE boşluklu Türkçe kelime
okunuşuna çevirir; böylece coqui cleaner'ın karşısına hiç rakam çıkmaz.
Tek haneli sayılar (`EXEC-EFFORT-FABLE-1` gibi ID'lerin son parçası dahil)
kasıtlı olarak dokunulmadan bırakılır.

`split_sentences`/cache/senteze hiç dokunmaz (`tts_service.py`) — yalnızca
sentezden önce çağıranın verdiği metni dönüştürür.
"""
from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

_URL_WORD = {"tr": "bağlantı", "en": "link"}

# RVOICE-AUDIT-006: terim → Türkçe okunuş sözlüğü. Paket içi varsayılan
# (`speech_terms_tr.json`) + isteğe bağlı kullanıcı eki `data/voice_speech_terms.json`
# (99-root köküne göre; aynı yapı, aynı anahtar varsa kullanıcı değeri kazanır).
# XTTS'in Türkçe modeli "Repository pattern", "use-case", "vb." gibi İngilizce
# teknik terim/kısaltmaları harf harf ya da yanlış vurguyla okuyordu.
_PACKAGE_TERMS_FILE = Path(__file__).with_name("speech_terms_tr.json")
_USER_TERMS_FILE = Path(__file__).resolve().parents[4] / "data" / "voice_speech_terms.json"
# `(?<!\d)`: sayı rakam dizisinin ortasından başlamaz — en soldaki eşleşme zaten dizinin başı (S8786).
_PERCENT_RE = re.compile(r"%\s*(\d+(?:[.,]\d+)?)|(?<!\d)(\d+(?:[.,]\d+)?)\s*%")
_TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
# Bilgi dizesi ters tırnak içermez (CommonMark) ve geri izlemez (`*+`) — gövdeyle örtüşmez (S8786).
_CODE_FENCE_RE = re.compile(r"```[^\n`]*+\n?(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`]*)`")
_HEADER_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_BOLD_DOUBLE_STAR_RE = re.compile(r"\*\*(.+?)\*\*")
_BOLD_DOUBLE_UNDERSCORE_RE = re.compile(r"__(.+?)__")
_ITALIC_STAR_RE = re.compile(r"\*(.+?)\*")
# Aynı dil: yalnız boşluk / `:` / `|` / `-` (en az bir). Eski `^\s*\|?[\s:|-]+\|?\s*$` dört
# örtüşen parça taşıyordu — 5 bin boşlukta 100 sn (S8786).
_TABLE_SEP_RE = re.compile(r"^[\s:|-]+$")
_BULLET_RE = re.compile(r"^\s*[-*•]\s+")
_EMOJI_RE = re.compile(
    "["
    "\U0001F1E6-\U0001F1FF"  # regional indicator (bayraklar)
    "\U0001F300-\U0001FAFF"  # emoji/semboller/piktogramlar
    "\U00002600-\U000027BF"  # misc symbols + dingbats (⚠️ ✅ ❌ vb.)
    "\U00002190-\U000021FF"  # oklar
    "\uFE0F"                  # variation selector-16
    "\u200D"                  # zero-width joiner
    "]+"
)
_DASH_RE = re.compile(r"[—–]")
_URL_RE = re.compile(r"https?://\S+|www\.\S+")
_WHITESPACE_RUN_RE = re.compile(r"\s+")
_ID_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+\b")

# RVOICE-TTSQ-5: yalnızca "gerçek" bağımsız sayıları hedefler — tek haneliler
# (ID'lerin son parçası, "3 elma" gibi zaten güvenli okunan sayılar) ve
# ondalık/versiyon/IP gibi noktayla ayrılmış rakam dizileri (`3.14`, `1.2.3`)
# kasıtlı olarak dışarıda bırakılır (leading-zero'lu `007` gibi kod parçaları
# da atlanır — bunlar gerçek sayı değil, seri/ID parçasıdır).
_NUMBER_RE = re.compile(r"(?<![\d.])\b([1-9]\d+)\b(?!\.\d)")

_ONES_TR = ["", "bir", "iki", "üç", "dört", "beş", "altı", "yedi", "sekiz", "dokuz"]
_TENS_TR = ["", "on", "yirmi", "otuz", "kırk", "elli", "altmış", "yetmiş", "seksen", "doksan"]
_SCALES_TR = ["", "bin", "milyon", "milyar", "trilyon", "katrilyon"]


def _three_digits_to_words_tr(n: int) -> list[str]:
    words: list[str] = []
    hundreds, remainder = divmod(n, 100)
    tens, ones = divmod(remainder, 10)
    if hundreds:
        if hundreds > 1:
            words.append(_ONES_TR[hundreds])
        words.append("yüz")
    if tens:
        words.append(_TENS_TR[tens])
    if ones:
        words.append(_ONES_TR[ones])
    return words


def _number_to_words_tr(n: int) -> str:
    """Tam sayıyı Türkçe boşluklu okunuşa çevirir (örn. 2026 -> "iki bin yirmi altı").

    Desteklenmeyen çok büyük değerlerde (>= 10**18) orijinal rakam dizisini
    olduğu gibi döndürür — coqui cleaner zaten bu ölçekte bir sayıyla
    karşılaşmaz, güvenli geri düşüş yeterlidir.
    """
    if n == 0:
        return "sıfır"
    if n >= 10 ** (3 * len(_SCALES_TR)):
        return str(n)
    groups: list[int] = []
    remaining = n
    while remaining > 0:
        remaining, group = divmod(remaining, 1000)
        groups.append(group)
    words: list[str] = []
    for index in range(len(groups) - 1, -1, -1):
        group_value = groups[index]
        if group_value == 0:
            continue
        scale = _SCALES_TR[index]
        if scale == "bin" and group_value == 1:
            words.append("bin")
            continue
        words.extend(_three_digits_to_words_tr(group_value))
        if scale:
            words.append(scale)
    return " ".join(words)


def _expand_numbers_tr(text: str) -> str:
    return _NUMBER_RE.sub(lambda m: _number_to_words_tr(int(m.group(1))), text)


def _strip_markdown_links(text: str) -> str:
    return _MD_LINK_RE.sub(lambda m: m.group(1), text)


def _strip_code_fences(text: str) -> str:
    return _CODE_FENCE_RE.sub(lambda m: m.group(1).strip(), text)


def _strip_inline_code(text: str) -> str:
    return _INLINE_CODE_RE.sub(lambda m: m.group(1), text)


def _strip_headers(text: str) -> str:
    return _HEADER_RE.sub("", text)


def _strip_emphasis(text: str) -> str:
    text = _BOLD_DOUBLE_STAR_RE.sub(lambda m: m.group(1), text)
    text = _BOLD_DOUBLE_UNDERSCORE_RE.sub(lambda m: m.group(1), text)
    text = _ITALIC_STAR_RE.sub(lambda m: m.group(1), text)
    return text


def _convert_tables(text: str) -> str:
    out: list[str] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped.startswith("|"):
            out.append(line)
            continue
        if _TABLE_SEP_RE.match(stripped):
            continue  # `|---|---|` ayraç satırı — hiç seslendirilmez
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        cells = [c for c in cells if c]
        if cells:
            out.append(", ".join(cells) + ".")
    return "\n".join(out)


def _convert_bullets(text: str) -> str:
    out: list[str] = []
    for line in text.split("\n"):
        m = _BULLET_RE.match(line)
        if not m:
            out.append(line)
            continue
        content = line[m.end():].strip()
        if content and not content.endswith((".", "!", "?")):
            content += "."
        out.append(content)
    return "\n".join(out)


def _strip_emojis(text: str) -> str:
    return _EMOJI_RE.sub("", text)


def _replace_dashes(text: str) -> str:
    """Uzun/orta tire, çevresindeki boşlukla birlikte ", " olur — `\\s*[—–]\\s*` eşleniği,
    doğrusal (S8786: baştaki `\\s*` uzun boşlukta her konumdan yeniden deneniyordu)."""
    parts = _DASH_RE.split(text)
    if len(parts) == 1:
        return text
    inner = [p.strip() for p in parts[1:-1]]
    return ", ".join([parts[0].rstrip(), *inner, parts[-1].lstrip()])


def _replace_urls(text: str, lang: str) -> str:
    word = _URL_WORD.get(lang, _URL_WORD["tr"])
    return _URL_RE.sub(word, text)


def _simplify_ids(text: str) -> str:
    return _ID_RE.sub(lambda m: m.group(0).replace("-", " "), text)


def _read_terms_file(path: Path) -> dict[str, dict[str, str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:  # bozuk JSON kullanıcıyı sessiz bırakmasın ama TTS'i de kırmasın
        logger.warning("Konuşma terim sözlüğü okunamadı (%s): %s", path, exc)
        return {}
    out: dict[str, dict[str, str]] = {}
    for section in ("abbreviations", "terms"):
        raw = data.get(section) or {}
        out[section] = {str(k): str(v) for k, v in raw.items() if str(k).strip()}
    return out


@lru_cache(maxsize=4)
def _compiled_terms(lang: str) -> list[tuple[re.Pattern[str], str]]:
    """(desen, okunuş) listesi — uzun anahtar önce, tam kelime, harf duyarsız."""
    if lang != "tr":
        return []
    merged: dict[str, str] = {}
    for path in (_PACKAGE_TERMS_FILE, _USER_TERMS_FILE):
        for section in ("abbreviations", "terms"):
            merged.update(_read_terms_file(path).get(section, {}))
    compiled: list[tuple[re.Pattern[str], str]] = []
    for key in sorted(merged, key=len, reverse=True):
        # "vb." gibi nokta ile biten anahtarlarda sondaki `\b` çalışmaz — kelime
        # sınırı yerine "önünde/arkasında harf-rakam-tire yok" koşulu kullanılır
        # (tire de sınır sayılmaz: `claude-fable-5` gibi model/paket kimlikleri
        # parça parça çevrilmez, olduğu gibi kalır).
        pattern = re.compile(r"(?<![\w-])" + re.escape(key) + r"(?![\w-])", re.IGNORECASE)
        compiled.append((pattern, merged[key]))
    return compiled


def reload_speech_terms() -> None:
    """Sözlük dosyaları değiştiyse önbelleği boşaltır (servis restart'ı gerekmez)."""
    _compiled_terms.cache_clear()


def _apply_term_dictionary(text: str, lang: str) -> str:
    for pattern, spoken in _compiled_terms(lang):
        text = pattern.sub(spoken, text)
    return text


def _expand_percent_tr(text: str) -> str:
    return _PERCENT_RE.sub(lambda m: f"yüzde {m.group(1) or m.group(2)}", text)


def _expand_clock_tr(text: str) -> str:
    """"14:05" → "14 sıfır 5", "14:30" → "14 30", "14:00" → "14" — iki nokta sayı
    okunuşunu bölüyordu; başında sıfır olan dakika `_NUMBER_RE` tarafından
    atlandığından burada açıkça "sıfır" ile okunur."""
    def _fmt(m: "re.Match[str]") -> str:
        hour, minute = int(m.group(1)), int(m.group(2))
        if minute == 0:
            return str(hour)
        if minute < 10:
            return f"{hour} sıfır {minute}"
        return f"{hour} {minute}"
    return _TIME_RE.sub(_fmt, text)


def _collapse_whitespace(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    # İçinde satır sonu olan her boşluk dizisi ". " olur (`\\s*\\n\\s*` eşleniği, doğrusal — S8786).
    text = _WHITESPACE_RUN_RE.sub(lambda m: ". " if "\n" in m.group() else m.group(), text)
    text = re.sub(r"\.{2,}", ".", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def normalize_for_speech(text: str, lang: str = "tr") -> str:
    """TTS'e verilecek metni sadeleştirir (bkz. modül docstring'i — 12 adım).

    Ekrana/transcript'e giden orijinal metni DEĞİŞTİRMEZ; çağıran bu
    fonksiyonun döndürdüğü sonucu yalnızca senteze (`synthesize_sentence(s)`)
    verir.
    """
    if not text or not text.strip():
        return ""
    result = text
    result = _strip_markdown_links(result)
    result = _strip_code_fences(result)
    result = _strip_inline_code(result)
    result = _strip_headers(result)
    result = _strip_emphasis(result)
    result = _convert_tables(result)
    result = _convert_bullets(result)
    result = _strip_emojis(result)
    result = _replace_dashes(result)
    result = _replace_urls(result, lang)
    result = _simplify_ids(result)
    if lang == "tr":
        # RVOICE-AUDIT-006: terim sözlüğü + yüzde/saat → sayı okunuşundan ÖNCE
        # ("%50" → "yüzde 50" → "yüzde elli"; "dk"/"sn" kısaltmaları açılır).
        result = _apply_term_dictionary(result, lang)
        result = _expand_percent_tr(result)
        result = _expand_clock_tr(result)
        result = _expand_numbers_tr(result)
    result = _collapse_whitespace(result)
    return result
