"""VoiceProjectContext — çoklu proje bağlamı + sesli görev kaydı (RVOICE-10, plan §5.6).

Sesli asistan "X projesini commitle ve pushla" gibi proje-hedefli sözleri
güvenilir biçimde doğru projeye bağlayabilsin diye üç sorumluluğu birleştirir:

  1. **Proje adı çözümleme** (`VoiceProjectResolver`) — sözdeki proje adı
     ipucunu kayıtlı projelere (`project_repo`) fuzzy/fonetik eşler. STT
     söyleniş varyantlarını (büyük/küçük harf, Türkçe karakter, ayrık heceler,
     rakamın yazıyla söylenmesi) tolere etmek için normalize + kayan pencere
     `difflib.SequenceMatcher` skorlaması kullanılır — yeni bir pip bağımlılığı
     eklemeden (proje kök `requirements.txt`'de fuzzy/phonetic kütüphanesi
     yok) stdlib ile yeterli tolerans sağlanır. Tam eşleşme yoksa (skor
     eşiğin altında) proje-özel olmayan genel bir görev olarak kabul edilir;
     birden fazla yakın aday varsa AMBIGUOUS döner (çağıran sesli teyit ister).

  2. **Görev kaydı** (`VoiceTaskRegistry`) — her sesli görevi `(text, proje,
     session_id, durum, ts)` olarak izler. `VoiceConcierge` (`concierge.py`)
     durum cevaplarında işleri proje adıyla anabilsin diye `active_records()`
     kullanılır. Aynı projeye ikinci görev geldiğinde çakışma tespiti
     (`active_for_project`) + basit proje-bazlı FIFO kuyruk (`enqueue`/
     `pop_queued`) burada tutulur — dosya/git çakışması riskini önlemek için
     kullanıcı "kuyruğa mı, paralel mi?" diye teyit ettikten sonra
     `routers/remote/_voice.py` bu kuyruğu kullanır.

  3. **Bekleyen proje-teyidi akışı** (`VoicePendingProjectFlow`) — tek bir
     `/remote/voice/ws` bağlantısı için "hangi proje?" (ambiguous) veya
     "kuyruğa mı, paralel mi?" (conflict) teyidinin bekleyen durumunu taşır.
     `VoiceTaskRouter` (RVOICE-5, `task_router.py`) proje kavramından habersiz
     kalır (SRP) — o yalnızca "meşgul mü / paralel başlatayım mı" teyidini
     bilir; bu sınıf onun ÜZERİNE, proje-özel ikinci bir teyit katmanı ekler.

Açık bağlam enjeksiyonu (plan §5.6 madde 2): Bu modül YALNIZCA proje ÇÖZER —
bridge prompt'una fiili enjeksiyon `guards/runtime_state.py::
voice_task_project_context()` (contextvar, `web_channel_context` ile simetrik)
+ `routers/_bridge_client.py::_forward_to_main_bridge()` tarafında yapılır.
Global `data/active_context.json`'a kasıtlı olarak dokunulmaz — o dosya tek ve
süreç-geneli olduğundan paralel farklı-proje görevlerinde çapraz bağlam
sızmasının kaynağıdır (bkz. ilgili dosyaların docstring'leri).
"""
from __future__ import annotations

import difflib
import re
import time
import unicodedata
from dataclasses import dataclass, field
from enum import Enum

from ...store.repositories import project_repo

# ── Normalize / fuzzy eşleştirme ayarları ────────────────────────────────
_FUZZY_MATCH_THRESHOLD = 0.72  # difflib ratio eşiği — STT varyantlarını tolere eder
_AMBIGUOUS_MARGIN = 0.08       # en iyi iki eşleşme arası fark bunun altındaysa belirsiz say

_TR_FOLD = str.maketrans("ıİşŞğĞüÜöÖçÇ", "iIsSgGuUoOcC")

# "rakamın yazıyla çevrilmesi" toleransı — plan §5.6 madde 1'de açıkça istenen
# STT varyantı. Yalnızca 0-10 arası kapsanır (proje adlarında pratik sınır).
_NUMBER_WORDS = {
    "sifir": "0", "zero": "0",
    "bir": "1", "one": "1",
    "iki": "2", "two": "2",
    "uc": "3", "three": "3",
    "dort": "4", "four": "4",
    "bes": "5", "five": "5",
    "alti": "6", "six": "6",
    "yedi": "7", "seven": "7",
    "sekiz": "8", "eight": "8",
    "dokuz": "9", "nine": "9",
    "on": "10", "ten": "10",
}

_QUEUE_RE = re.compile(r"\b(kuyru[gğ]a|kuyruk|s[ıi]raya|bekle\w*|queue)\b", re.IGNORECASE)
_PARALLEL_RE = re.compile(
    r"\b(paralel|yine\s*de|aynı\s*anda|parallel|go\s+ahead|anyway)\b", re.IGNORECASE
)


# RVOICE-AUDIT-005: bu uzunluk ve altındaki proje adları ("rcc", "api", "ui")
# yalnızca TAM kelime olarak eşleşir — bitişik metinde alt-dizi araması
# "yap-api-yorsun" gibi kelime içi çakışmalarla yanlış pozitif üretiyordu.
_SHORT_NAME_MAX_CHARS = 3


def _tokenize(text: str) -> list[str]:
    """STT söyleniş varyantlarını tolere etmek için metni normalize token'lara böler.

    Türkçe karakterleri ASCII'ye indirger, sayı kelimelerini rakama çevirir,
    noktalamayı atar (bkz. modül docstring'i madde 1).
    """
    text = text.translate(_TR_FOLD)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    tokens = re.findall(r"[a-z0-9]+", text)
    return [_NUMBER_WORDS.get(tok, tok) for tok in tokens]


def _normalize(text: str) -> str:
    """Bitişik normalize metin (boşluk/noktalama farkı yok sayılır)."""
    return "".join(_tokenize(text))


@dataclass(frozen=True)
class ProjectMatch:
    project_id: str
    name: str
    path: str
    score: float


class ProjectResolutionKind(str, Enum):
    NONE = "none"            # sözde tanınabilir proje adı yok — proje-özel olmayan genel görev
    MATCHED = "matched"      # tek güvenli eşleşme
    AMBIGUOUS = "ambiguous"  # birden fazla yakın aday — sesli teyit gerekir


@dataclass
class ProjectResolution:
    kind: ProjectResolutionKind
    match: ProjectMatch | None = None
    candidates: list[ProjectMatch] = field(default_factory=list)


class VoiceProjectResolver:
    """Sözdeki proje adını kayıtlı projelere (`project_repo`) fuzzy/fonetik eşler."""

    async def classify(self, text: str) -> ProjectResolution:
        matches = await self._score_all(text)
        if not matches:
            return ProjectResolution(kind=ProjectResolutionKind.NONE)
        if len(matches) == 1 or (matches[0].score - matches[1].score) >= _AMBIGUOUS_MARGIN:
            return ProjectResolution(kind=ProjectResolutionKind.MATCHED, match=matches[0])
        top = [m for m in matches if matches[0].score - m.score < _AMBIGUOUS_MARGIN]
        return ProjectResolution(kind=ProjectResolutionKind.AMBIGUOUS, candidates=top[:3])

    async def _score_all(self, text: str) -> list[ProjectMatch]:
        """Metindeki proje adı ipucunu tüm kayıtlı projelerle karşılaştırır.

        Skora göre azalan sırada döner (ilk eleman en iyi eşleşme). Boş liste
        = eşik üstünde eşleşme yok.
        """
        projects = await project_repo.project_list()
        if not projects:
            return []
        text_tokens = _tokenize(text)
        if not text_tokens:
            return []
        candidates: list[ProjectMatch] = []
        for p in projects:
            name = p.get("name") or p.get("id") or ""
            score = _score_project_name(text_tokens, _tokenize(name))
            if score >= _FUZZY_MATCH_THRESHOLD:
                candidates.append(ProjectMatch(p["id"], name, p.get("path", ""), score))
        candidates.sort(key=lambda m: m.score, reverse=True)
        return candidates


def _contains_token_sequence(tokens: list[str], needle: list[str]) -> bool:
    n = len(needle)
    return n > 0 and any(tokens[i:i + n] == needle for i in range(len(tokens) - n + 1))


def _score_project_name(text_tokens: list[str], name_tokens: list[str]) -> float:
    """Proje adının söz içindeki en iyi eşleşme skorunu döner (0.0-1.0) — RVOICE-AUDIT-005.

    Önceki sürüm iki bitişik dizgeyi (`"".join(tokens)`) karşılaştırıyor ve
    `needle in haystack` ile KELİME İÇİ alt dizileri de 1.0 sayıyordu: "şu an ne
    yapıyorsun" sözü `api` projesine (yap-**api**-yorsun), "root projesinde" sözü
    `root` dışında `oot`/`otp` gibi adlara bağlanabiliyordu. Artık:

      - **Kısa adlar** (≤ `_SHORT_NAME_MAX_CHARS` karakter — "rcc", "api", "ui"):
        yalnızca tam token (ya da ardışık token dizisi) eşleşmesi kabul edilir;
        fuzzy skor üretilmez.
      - **Uzun adlar:** kayan pencere yalnızca TOKEN BAŞLANGIÇLARINDAN açılır
        (kelime ortasından başlayan pencere yok). Bitişik söyleniş ("demo v5" →
        "demov5") ve STT'nin kelimeleri birleştirmesi (tek uzun token) yine
        yakalanır; STT/Türkçe ek varyantları (`"projeal"` ↔ `"proje alfa"`) için
        `SequenceMatcher.ratio()` toleransı korunur.
    """
    compact_name = "".join(name_tokens)
    if not compact_name or not text_tokens:
        return 0.0

    if len(compact_name) <= _SHORT_NAME_MAX_CHARS:
        if compact_name in text_tokens or _contains_token_sequence(text_tokens, name_tokens):
            return 1.0
        return 0.0

    if _contains_token_sequence(text_tokens, name_tokens):
        return 1.0

    compact_text = ""
    starts: list[int] = []
    for tok in text_tokens:
        starts.append(len(compact_text))
        compact_text += tok

    n = len(compact_name)
    best = 0.0
    for i in starts:
        window = compact_text[i:i + n]
        if not window:
            break
        if window == compact_name:
            return 1.0
        ratio = difflib.SequenceMatcher(None, window, compact_name).ratio()
        if ratio > best:
            best = ratio
    return best


# ── Görev kaydı — (text, proje, session_id, durum, ts) ───────────────────

class VoiceTaskStatus(str, Enum):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class VoiceTaskRecord:
    session_id: str
    text: str
    project_id: str | None
    project_name: str | None
    status: VoiceTaskStatus
    started_at: float
    finished_at: float | None = None


@dataclass
class QueuedVoiceTask:
    """Aynı projede iş sürerken "kuyruğa al" denince bekletilen görev (plan §5.6)."""
    text: str
    sender: str
    session: dict | None
    lang: str
    match: ProjectMatch


class VoiceTaskRegistry:
    """Sesli görevleri izler + aynı-proje çakışma tespiti/kuyruğu tutar (plan §5.6 madde 3).

    Süreç-yerel tek örnek (bağlantı-yerel değil) — tek kullanıcılı sistemde
    birden fazla `voice_ws` bağlantısı arasında da tutarlı proje çakışma
    tespiti gerekir (örn. bağlantı yenilenirse eski görev kaybı yaşanmasın).
    """

    _MAX_HISTORY = 20  # tamamlanmış kayıtlardan en fazla bu kadarı tutulur (bellek sızıntısı önleme)

    def __init__(self) -> None:
        self._records: dict[str, VoiceTaskRecord] = {}
        self._queues: dict[str, list[QueuedVoiceTask]] = {}

    def register(self, session_id: str, text: str, match: ProjectMatch | None) -> VoiceTaskRecord:
        record = VoiceTaskRecord(
            session_id=session_id,
            text=text,
            project_id=match.project_id if match else None,
            project_name=match.name if match else None,
            status=VoiceTaskStatus.RUNNING,
            started_at=time.time(),
        )
        self._records[session_id] = record
        self._trim_history()
        return record

    def finish(self, session_id: str, status: VoiceTaskStatus) -> None:
        record = self._records.get(session_id)
        if record is not None:
            record.status = status
            record.finished_at = time.time()

    def active_for_project(self, project_id: str) -> VoiceTaskRecord | None:
        for record in self._records.values():
            if record.project_id == project_id and record.status == VoiceTaskStatus.RUNNING:
                return record
        return None

    def active_records(self) -> list[VoiceTaskRecord]:
        return [r for r in self._records.values() if r.status == VoiceTaskStatus.RUNNING]

    def enqueue(self, project_id: str, task: QueuedVoiceTask) -> None:
        self._queues.setdefault(project_id, []).append(task)

    def pop_queued(self, project_id: str) -> QueuedVoiceTask | None:
        queue = self._queues.get(project_id)
        if not queue:
            return None
        return queue.pop(0)

    def clear_queue(self, project_id: str) -> int:
        """Projenin kuyruğunu boşaltır; düşürülen görev sayısını döner (RVOICE-AUDIT-001).

        Kullanıcı "dur" dediğinde aktif görev iptal edilir — aynı projede
        kuyrukta bekleyen görevin bunun ardından OTOMATİK başlaması kullanıcının
        niyetine aykırıdır (önceden `_run`'ın `finally`'si kuyruğu iptalde de
        tüketiyordu).
        """
        return len(self._queues.pop(project_id, []))

    def _trim_history(self) -> None:
        done = sorted(
            (r for r in self._records.values() if r.status != VoiceTaskStatus.RUNNING),
            key=lambda r: r.finished_at or 0,
        )
        excess = len(done) - self._MAX_HISTORY
        for r in done[:max(0, excess)]:
            self._records.pop(r.session_id, None)


# ── Bekleyen proje-teyidi akışı (bağlantı-yerel) ──────────────────────────

class VoicePendingProjectFlow:
    """Tek bir `voice_ws` bağlantısı için bekleyen proje-çözümleme teyidini taşır.

    İki tür bekleyen teyit vardır (plan §5.6 madde 1/"Aynı proje çakışma
    koruması"):
      - **ambiguous:** sözde birden fazla yakın proje adı adayı var — "hangi
        proje?" sorulur, cevap adaylardan birine eşlenir.
      - **conflict:** hedef projede zaten aktif bir görev var — "kuyruğa mı
        alayım, yine de paralel mi?" sorulur.

    `busy_confirm_match`: `VoiceTaskRouter`'ın KENDİ "meşgul — paralel
    başlatayım mı?" teyidi projeden habersiz olduğundan (RVOICE-5, SRP), bu
    alan o teyit onaylandığında hangi projeye bağlanacağını hatırlamak için
    kullanılır (`routers/remote/_voice.py::_resolve_pending_confirmation`).
    """

    def __init__(self) -> None:
        self._kind: str | None = None
        self._text: str = ""
        self._candidates: list[ProjectMatch] = []
        self._match: ProjectMatch | None = None
        self.busy_confirm_match: ProjectMatch | None = None

    def has_pending(self) -> bool:
        return self._kind is not None

    def set_ambiguous(self, text: str, candidates: list[ProjectMatch]) -> None:
        self._kind, self._text, self._candidates, self._match = "ambiguous", text, candidates, None

    def set_conflict(self, text: str, match: ProjectMatch) -> None:
        self._kind, self._text, self._candidates, self._match = "conflict", text, [], match

    def pop(self) -> tuple[str, str, list[ProjectMatch], ProjectMatch | None]:
        """(kind, text, candidates, match) döner ve bekleyen durumu temizler."""
        kind, text, candidates, match = self._kind, self._text, self._candidates, self._match
        self._kind, self._text, self._candidates, self._match = None, "", [], None
        return kind or "", text, candidates, match

    @staticmethod
    def match_candidate_by_reply(reply_text: str, candidates: list[ProjectMatch]) -> ProjectMatch | None:
        """"Hangi proje?" teyidine verilen cevabı adaylardan biriyle eşler."""
        reply_tokens = _tokenize(reply_text)
        if not reply_tokens:
            return None
        best: ProjectMatch | None = None
        best_score = 0.0
        for cand in candidates:
            score = _score_project_name(reply_tokens, _tokenize(cand.name))
            if score > best_score:
                best_score, best = score, cand
        return best if best_score >= _FUZZY_MATCH_THRESHOLD else None

    @staticmethod
    def classify_queue_or_parallel(text: str) -> str | None:
        """"Kuyruğa al" / "paralel" teyidini yorumlar. Belirsizse None (çağıran güvenli
        varsayılana — kuyruğa alma — düşer; dosya/git çakışması riskini önceliklendirir)."""
        if _PARALLEL_RE.search(text):
            return "parallel"
        if _QUEUE_RE.search(text):
            return "queue"
        return None


_registry_instance: VoiceTaskRegistry | None = None
_resolver_instance: VoiceProjectResolver | None = None


def get_voice_task_registry() -> VoiceTaskRegistry:
    """Süreç boyunca tek örnek (diğer `get_*_service()` fabrikalarıyla simetrik)."""
    global _registry_instance
    if _registry_instance is None:
        _registry_instance = VoiceTaskRegistry()
    return _registry_instance


def get_voice_project_resolver() -> VoiceProjectResolver:
    global _resolver_instance
    if _resolver_instance is None:
        _resolver_instance = VoiceProjectResolver()
    return _resolver_instance
