"""VoiceConcierge — bloklanmayan durum cevaplayıcı (RVOICE-4, plan §5.5).

"Ne durumdasın" gibi durum sorularını ana Bridge oturumunu (Claude Code CLI
turn'ünü) beklemeden, mevcut sistem sinyallerinden derlenmiş kompakt bir
bağlamla `VOICE_CONCIERGE_MODEL` (vars. haiku) üzerinden 1-2 cümlelik
konuşma-dili cevaplar üretir.

İki aşamalı intent kapısı (`VoiceIntentClassifier`, kural → LLM):
  1. Kural tabanlı hızlı regex — "durum/ne yapıyorsun/bitti mi" gibi kalıplar
     doğrudan `VoiceIntent.STATUS`'a, "dur/iptal" gibi kalıplar
     `VoiceIntent.CANCEL`'a eşlenir (deterministik, LLM çağrısı yok).
  2. Belirsiz kalan (ipucu kelime içeren ama kurala uymayan) sözler için aynı
     ucuz modelle tek kelimelik LLM sınıflandırması yapılır — `routers/
     _intent_classifier.py` ile simetrik desen (hint-word ön filtresi +
     kısa system prompt + max_tokens az). LLM çağrısı başarısız olursa
     (ağ/kota) varsayılan OTHER'dır (RVOICE-AUDIT-004 kararı): söz Bridge'e
     normal sohbet olarak gider ve orada zaten cevaplanır; STATUS'a düşürmek
     ise gerçek bir görevi sessizce yutabilirdi.

`VoiceIntent.CANCEL` burada yalnızca SINIFLANDIRILIR; fiili `/cancel`
eşlemesi ve aktif işe müdahale `features/voice/task_router.py::VoiceTaskRouter`
(RVOICE-5, plan §5.6) sorumluluğundadır — `classify_intent()` tek çağrıda
STATUS/CANCEL/OTHER döner, çağıran (`routers/remote/_voice.py`) STATUS için
`answer_status()`'a, CANCEL/OTHER için `VoiceTaskRouter`'a yönlendirir.

Durum toplayıcı (`VoiceStatusCollector`) dört sinyali birleştirir:
  - Aktif agent run'lar (`agent_run_repo.agent_run_list_active`) — scanner/
    reviewer/backlog_executor gibi arka plan işleri.
  - Aktif Bridge sorguları (`guards.runtime_state.get_active_bridge_queries`,
    RVOICE-15) — plan §5.5'te sayılan gerçek "aktif bridge sorguları"
    registry'si: WhatsApp/Telegram/web chat üzerinden gelen HER genel sohbet
    turn'ü, `routers/_bridge_client.py::forward()` tarafından Bridge `/query`
    çağrısı başında kaydedilir, bitince (başarı/hata farketmeksizin) silinir.
    Sesli görevler de aynı yoldan geçtiğinden (`task_router.py` →
    `web_channel_context` → `forward()`), bu sorgular zaten `_format_voice_tasks`
    listesinde göründüğü için burada session_id ile dışlanır (çift satır
    önlenir) — bkz. RVOICE-4 EXECUTORS_COMMENTS.md notu, artık kapatıldı.
  - Son bildirimler (`notification_store.get_notification_store`) — RWEB-
    NOTIF-1 aynası. RVOICE-7/announcer.py'nin "ara ilerleme" ring buffer'ı
    henüz yok olduğundan en güncel N bildirim proxy olarak kullanılıyor.
  - Geçmiş süreler: aynı `agent_type` için tamamlanmış son run'ların
    `duration_ms` ortalaması (ETA dürüstlük kuralı için somut sinyal).

ETA dürüstlük kuralı sistem promptuna gömülüdür (`_ANSWER_SYSTEM_TEMPLATE`):
yalnızca bağlamdaki somut sinyalin desteklediği iddia üretilir; sinyal yoksa
"birkaç dakika içinde" gibi korunumlu ifade kullanılır, uydurma kesinlik
yasaktır.
"""
from __future__ import annotations

import logging
import re
import time
from enum import Enum

from ...adapters.llm.llm_factory import get_scan_llm
from ...adapters.llm.result import CompletionResult
from ...adapters.messenger.notification_store import get_notification_store
from ...config import settings
from ...guards.runtime_state import get_active_bridge_queries
from ...i18n import t
from ...store.repositories import agent_run_repo, token_stat_repo
from .project_context import get_voice_task_registry

logger = logging.getLogger(__name__)


class VoiceIntent(str, Enum):
    STATUS = "status"
    CANCEL = "cancel"
    OTHER = "other"


# ── Kural tabanlı hızlı filtre (tr + en) ───────────────────────────

_STATUS_RE = re.compile(
    r"(ne\s+durumdas[ıi]n|ne\s+haldesin|durumu?\s+n[ei]dir|hangi\s+durumda|"
    r"ne\s+yap[ıi]yorsun|nerede\s+kald[ıi]|iş(in)?\s+bitti\s*mi|bitti\s*mi|"
    r"tamamland[ıi]\s*m[ıi]|haz[ıi]r\s*m[ıi]|ilerleme\s+nas[ıi]l|ne\s+durumda|"
    r"what.?s\s+(the\s+)?status|how.?s\s+it\s+going|are\s+you\s+done|"
    r"is\s+it\s+done|is\s+it\s+ready|any\s+progress|what.?s\s+going\s+on)",
    re.IGNORECASE,
)

_CANCEL_RE = re.compile(
    r"\b(dur|iptal(\s+et)?|vazge[cç]|durdur|stop|cancel|abort)\b",
    re.IGNORECASE,
)

# Kural regex'i kaçırdığında LLM'e düşülmesi için ön filtre — çoğu görev/
# sohbet sözü bu kelimeleri içermez, gereksiz LLM çağrısı önlenir.
_AMBIGUOUS_HINT_WORDS = frozenset({
    "durum", "ilerleme", "bitti", "hazır", "tamamland", "nerede", "iş",
    "status", "progress", "done", "finished", "ready", "job", "task",
})

_INTENT_WORDS: dict[str, VoiceIntent] = {
    "status": VoiceIntent.STATUS,
    "cancel": VoiceIntent.CANCEL,
    "other": VoiceIntent.OTHER,
}

_INTENT_SYSTEM = (
    "Kullanıcı sesli asistana bir söz söyledi. Bu söz üç kategoriden hangisine girer?\n"
    "  - status: aktif işin durumunu/ilerlemesini soruyor (\"ne durumdasın\", \"bitti mi\" gibi)\n"
    "  - cancel: sürmekte olan işi durdurmak/iptal etmek istiyor\n"
    "  - other: yeni bir görev veriyor veya sıradan sohbet ediyor\n"
    "Yalnızca tek kelimeyle yanıt ver: status, cancel veya other."
)

_ANSWER_SYSTEM_TEMPLATE = (
    "Sen 99-root sesli asistanının durum modülüsün. Kullanıcı aktif işlerin "
    "durumunu soruyor. Yalnızca aşağıdaki DURUM BAĞLAMI'ndaki bilgiyi kullan, "
    "bağlamda olmayan hiçbir şeyi uydurma.\n\n"
    "Kurallar:\n"
    "- Bağlamda somut bir sinyal (geçmiş ortalama süre, geçen süre, aktif iş) "
    "varsa ona dayanarak kısa bir tahmin/özet ver.\n"
    "- Somut sinyal yoksa kesin süre/rakam uydurma; 'birkaç dakika içinde' "
    "gibi temkinli bir ifade kullan ya da net bilgin olmadığını söyle.\n"
    "- 1-2 cümle, konuşma dili, kısa yanıt ver — sesli okunacak, liste/madde "
    "işareti kullanma.\n"
    "- Yanıt dili: {lang_name}.\n\n"
    "DURUM BAĞLAMI:\n{context}"
)

_LANG_NAMES = {"tr": "Türkçe", "en": "English"}


async def _log_token_usage(completion: CompletionResult, *, context: str) -> None:
    """Concierge LLM çağrılarının token kullanımını kaydet (non-blocking, best-effort)."""
    try:
        await token_stat_repo.add_usage(
            completion.model_id, completion.model_name, completion.backend,
            completion.input_tokens, completion.output_tokens,
            context=context,
        )
    except Exception:
        pass


class VoiceIntentClassifier:
    """Ses sözünü STATUS / CANCEL / OTHER olarak sınıflandırır (kural → LLM)."""

    async def classify(self, text: str) -> VoiceIntent:
        stripped = text.strip()
        if not stripped:
            return VoiceIntent.OTHER
        if _STATUS_RE.search(stripped):
            return VoiceIntent.STATUS
        if _CANCEL_RE.search(stripped):
            return VoiceIntent.CANCEL
        if not any(hw in stripped.lower() for hw in _AMBIGUOUS_HINT_WORDS):
            return VoiceIntent.OTHER
        return await self._classify_llm(stripped) or VoiceIntent.OTHER

    async def _classify_llm(self, text: str) -> VoiceIntent | None:
        try:
            llm = get_scan_llm(model=settings.voice_concierge_model)
            completion = await llm.complete(
                messages=[
                    {"role": "system", "content": _INTENT_SYSTEM},
                    {"role": "user", "content": text},
                ],
                model=None,
                max_tokens=8,
            )
        except Exception as exc:
            logger.warning("VoiceConcierge: intent sınıflandırma hatası, atlanıyor: %s", exc)
            return None
        await _log_token_usage(completion, context="voice_concierge_intent")
        stripped = completion.text.strip().lower()
        if not stripped:
            return None
        return _INTENT_WORDS.get(stripped.split()[0])


class VoiceStatusCollector:
    """Sistem sinyallerinden kompakt (~1-2K token) bir durum bağlamı metni derler."""

    _MAX_ACTIVE_RUNS = 5
    _MAX_NOTIFICATIONS = 5
    _HISTORY_SAMPLE = 30

    async def collect(self) -> str:
        active_runs = await agent_run_repo.agent_run_list_active()
        lines = await self._format_active_runs(active_runs[: self._MAX_ACTIVE_RUNS])
        voice_records = get_voice_task_registry().active_records()
        lines.extend(self._format_voice_tasks(voice_records))
        voice_session_ids = {r.session_id for r in voice_records}
        lines.extend(self._format_bridge_queries(exclude_session_ids=voice_session_ids))
        lines.extend(self._format_notifications())
        return "\n".join(lines)

    def _format_voice_tasks(self, records: list) -> list[str]:
        """Sesli asistan üzerinden başlatılan aktif görevleri PROJE ADIYLA listeler
        (RVOICE-10, plan §5.6 madde 3 — "concierge işleri proje adıyla anar")."""
        if not records:
            return []
        now = time.time()
        out = ["Sesli asistan üzerinden başlatılan aktif görevler:"]
        for r in records:
            elapsed_s = int(now - r.started_at)
            proje = r.project_name or "genel (projeye özel değil)"
            text = r.text if len(r.text) <= 80 else r.text[:80] + "…"
            out.append(
                f"- ({proje}) \"{text}\" — {elapsed_s // 60} dk {elapsed_s % 60} sn'dir sürüyor"
            )
        return out

    def _format_bridge_queries(self, *, exclude_session_ids: set) -> list[str]:
        """Genel sohbet (WhatsApp/Telegram/web chat) için aktif Bridge sorgularını listeler
        (RVOICE-15) — sesli görevler zaten `_format_voice_tasks`'te göründüğünden burada
        aynı session_id'ler tekrar sayılmasın diye dışlanır."""
        queries = [
            q for q in get_active_bridge_queries()
            if q.get("session_id") not in exclude_session_ids
        ]
        if not queries:
            return []
        now = time.time()
        out = ["Genel sohbet üzerinden devam eden aktif Bridge sorguları:"]
        for q in queries[: self._MAX_ACTIVE_RUNS]:
            started_at = q.get("started_at")
            elapsed_s = int(now - started_at) if started_at else None
            text = (q.get("text") or "").strip()
            text = text if len(text) <= 80 else text[:80] + "…"
            piece = f"- \"{text}\""
            if q.get("project_id"):
                piece += f" (proje: {q['project_id']})"
            if elapsed_s is not None:
                piece += f" — {elapsed_s // 60} dk {elapsed_s % 60} sn'dir sürüyor"
            out.append(piece)
        return out

    async def _format_active_runs(self, runs: list[dict]) -> list[str]:
        if not runs:
            return ["Aktif arka plan işi yok."]
        now = time.time()
        # RVOICE-AUDIT-004: geçmiş ortalamalar TEK sorguyla toplanıp agent_type'a
        # göre gruplanır — önceden her aktif run için aynı `agent_run_list`
        # sorgusu tekrar çalışıyordu (N+1).
        avg_by_type = await self._historical_avg_durations_ms()
        out = ["Aktif işler:"]
        for run in runs:
            started = run.get("started_at") or run.get("created_at")
            elapsed_s = int(now - started) if started else None
            avg_ms = avg_by_type.get(run.get("agent_type") or "")
            piece = f"- {run.get('agent_type', '?')} (proje: {run.get('project_id') or '-'})"
            if elapsed_s is not None:
                piece += f", {elapsed_s // 60} dk {elapsed_s % 60} sn'dir sürüyor"
            if avg_ms:
                avg_text = f"~{avg_ms // 60000} dk" if avg_ms >= 60000 else f"~{avg_ms // 1000} sn"
                piece += f", benzer işler geçmişte ortalama {avg_text} sürmüş"
                if elapsed_s is not None and elapsed_s * 1000 > avg_ms:
                    # ETA dürüstlüğü: ortalama aşıldıysa LLM "birazdan biter" dememeli.
                    piece += " (ortalama süre zaten aşıldı — bitiş tahmini güvenilmez)"
            out.append(piece)
        return out

    def _format_notifications(self) -> list[str]:
        items = get_notification_store().list_recent()[-self._MAX_NOTIFICATIONS:]
        if not items:
            return []
        out = ["Son bildirimler:"]
        for item in items:
            text = (item.get("text") or "").strip().replace("\n", " ")
            if len(text) > 140:
                text = text[:140] + "…"
            out.append(f"- {text}")
        return out

    async def _historical_avg_durations_ms(self) -> dict[str, int]:
        """Son tamamlanmış run'lardan agent_type → ortalama süre (ms) sözlüğü (tek sorgu)."""
        try:
            completed = await agent_run_repo.agent_run_list(status="completed", limit=self._HISTORY_SAMPLE)
        except Exception as exc:
            logger.warning("VoiceConcierge: geçmiş run süreleri okunamadı (atlanıyor): %s", exc)
            return {}
        buckets: dict[str, list[int]] = {}
        for r in completed:
            agent_type, duration = r.get("agent_type"), r.get("duration_ms")
            if agent_type and duration:
                buckets.setdefault(agent_type, []).append(int(duration))
        return {k: sum(v) // len(v) for k, v in buckets.items()}

    async def _historical_avg_duration_ms(self, agent_type: str | None) -> int | None:
        """Geriye dönük uyumluluk — tek tip için ortalama (bkz. `_historical_avg_durations_ms`)."""
        if not agent_type:
            return None
        return (await self._historical_avg_durations_ms()).get(agent_type)


class VoiceConcierge:
    """STATUS niyetli sesli sözleri, ana Bridge turn'ünü beklemeden cevaplar.

    Bağımlılıklar constructor üzerinden enjekte edilir (DIP) — varsayılanları
    süreç boyunca yeniden kullanılabilir, testte mock'lanabilir.
    """

    def __init__(
        self,
        classifier: VoiceIntentClassifier | None = None,
        collector: VoiceStatusCollector | None = None,
    ) -> None:
        self._classifier = classifier or VoiceIntentClassifier()
        self._collector = collector or VoiceStatusCollector()

    async def classify_intent(self, text: str) -> VoiceIntent:
        """Sesli sözü STATUS/CANCEL/OTHER olarak sınıflandırır.

        Çağıran (`routers/remote/_voice.py::_handle_utterance`) tek bir
        sınıflandırma çağrısıyla üç dalı da yönetir: STATUS → `answer_status()`,
        CANCEL/OTHER → `task_router.py::VoiceTaskRouter` (RVOICE-5, plan §5.6).
        """
        return await self._classifier.classify(text)

    async def answer_status(self, question: str, lang: str) -> str:
        """STATUS niyetli bir söz için 1-2 cümlelik durum cevabı üretir."""
        try:
            context = await self._collector.collect()
        except Exception as exc:
            # RVOICE-AUDIT-004: DB/bildirim deposu hatası WS receive loop'una
            # sızıp bağlantıyı düşürüyordu — kalıp cevaba düş.
            logger.warning("VoiceConcierge: durum bağlamı toplanamadı: %s", exc)
            return t("voice.concierge_error", lang)
        lang_name = _LANG_NAMES.get(lang, _LANG_NAMES["tr"])
        system_prompt = _ANSWER_SYSTEM_TEMPLATE.format(lang_name=lang_name, context=context)
        try:
            llm = get_scan_llm(model=settings.voice_concierge_model)
            completion = await llm.complete(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question},
                ],
                model=None,
                max_tokens=180,
            )
        except Exception as exc:
            logger.warning("VoiceConcierge: durum cevabı üretilemedi: %s", exc)
            return t("voice.concierge_error", lang)
        await _log_token_usage(completion, context="voice_concierge_answer")
        answer = completion.text.strip()
        return answer or t("voice.concierge_no_signal", lang)


_concierge_instance: VoiceConcierge | None = None


def get_voice_concierge() -> VoiceConcierge:
    """Süreç boyunca tek örnek (diğer `get_*_service()` fabrikalarıyla simetrik)."""
    global _concierge_instance
    if _concierge_instance is None:
        _concierge_instance = VoiceConcierge()
    return _concierge_instance
