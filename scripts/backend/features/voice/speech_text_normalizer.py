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
   12. Boşluk/satır sonu sıkıştırma       -> tek satır, tek boşluklu metin

`split_sentences`/cache/senteze hiç dokunmaz (`tts_service.py`) — yalnızca
sentezden önce çağıranın verdiği metni dönüştürür.
"""
from __future__ import annotations

import re

_URL_WORD = {"tr": "bağlantı", "en": "link"}

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_CODE_FENCE_RE = re.compile(r"```[^\n]*\n?(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`]*)`")
_HEADER_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_BOLD_DOUBLE_STAR_RE = re.compile(r"\*\*(.+?)\*\*")
_BOLD_DOUBLE_UNDERSCORE_RE = re.compile(r"__(.+?)__")
_ITALIC_STAR_RE = re.compile(r"\*(.+?)\*")
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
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
_DASH_RE = re.compile(r"\s*[—–]\s*")
_URL_RE = re.compile(r"https?://\S+|www\.\S+")
_ID_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+\b")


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
    return _DASH_RE.sub(", ", text)


def _replace_urls(text: str, lang: str) -> str:
    word = _URL_WORD.get(lang, _URL_WORD["tr"])
    return _URL_RE.sub(word, text)


def _simplify_ids(text: str) -> str:
    return _ID_RE.sub(lambda m: m.group(0).replace("-", " "), text)


def _collapse_whitespace(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    text = re.sub(r"\s*\n\s*", ". ", text)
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
    result = _collapse_whitespace(result)
    return result
