"""TTS (Text-to-Speech) servisi — motor-agnostik orkestrasyon + LRU önbellek (RVOICE-2, RVOICE-XTTS-1).

`TTSService` motora özel hiçbir şey bilmez; yalnızca cache/token/idle-unload
orkestrasyonu yapar ve gerçek sentezi `TTSProvider` protokolünü uygulayan bir
motora devreder (DIP). İki motor var: `PiperTTSProvider` — CPU-hafif bir
onnxruntime modeli, ayrı bir worker sürecine ihtiyaç duymaz (bkz.
`research/voice_asistan_plani_2026-07-12.md` §5.2), model process içinde
lazy-load edilir, boşta kalınca bellekten atılır; ve `XTTSProvider` (varsayılan,
RVOICE-XTTS-7) — çok-dilli/ses-klonlamalı nöral motor, torch/coqui-tts'in
kendi izole venv'inde ayrı bir OS sürecinde çalışır (bkz. `xtts_provider.py`
docstring'i). `VOICE_TTS_BACKEND=piper` ile Piper'a her zaman geri dönülebilir; XTTS
seçiliyken `VOICE_TTS_FALLBACK_BACKEND=piper` (varsayılan) worker yüklenemez/
çökerse `FallbackTTSProvider` üzerinden Piper'a otomatik düşer (RVOICE-AUDIT-003).
Yeni bir motor eklemek için bu dosyadaki mevcut sınıflar değiştirilmeden yeni
bir `TTSProvider` implementasyonu + `get_tts_provider()` içine bir dal
eklemek yeterlidir (OCP).

Özellikler:
    - Lazy-load: model yalnızca ilk `synthesize_sentence()` çağrısında yüklenir.
    - Idle unload: `VOICE_TTS_IDLE_UNLOAD_S` saniye boşta kalınca model
      bellekten atılır.
    - LRU disk önbelleği: aynı (ses, metin) çiftinin wav'ı diskte tutulur —
      sık tekrarlanan kalıp cümleler ("planlıyorum", "iş tamamlandı" vb.)
      bir kez sentezlenir. `VOICE_TTS_CACHE_MAX_FILES` aşılınca en eski
      (mtime) dosyalar silinir.
    - Kısa ömürlü teslim token'ları: her sentezlenen cümle için bellek-içi
      TTL'li bir token üretilir; `routers/remote/_voice.py` bu token'ı
      `GET /remote/api/voice/tts/{token}` üzerinden wav byte'larına çevirir.
      Ham ses hiçbir zaman URL'de/istemciye doğrudan yol olarak açılmaz.

`piper-tts` paketi kurulu değilse ilk sentezleme denemesinde `TTSError`
döndürür; modül import'u başarısız olmaz (opsiyonel bağımlılık — kurulum
senkronu RVOICE-9'da ele alınır). Sunucu tarafı hata verirse/erişilemezse
frontend `speechSynthesis`'e (macOS Yelda) otomatik döner — bu fallback web
tarafında uygulanır, bu modülün sorumluluğu değildir.

Public API:
    get_tts_service() -> TTSService   (process-wide singleton)
    get_tts_provider() -> TTSProvider (ayarlara göre motor seçen factory)
    TTSService.synthesize_sentence(text) -> bytes (wav)
    TTSService.synthesize_sentences(text) -> list[str] (teslim token'ları, sıralı)
    TTSService.resolve_token(token) -> bytes | None
"""
from __future__ import annotations

import asyncio
import contextlib
import gc
import hashlib
import io
import logging
import re
import threading
import time
import uuid
import wave
from pathlib import Path
from typing import Any, Protocol

from ...config import get_settings
from .speech_text_normalizer import normalize_for_speech

logger = logging.getLogger(__name__)

_IDLE_CHECK_POLL_S = 5.0
_VOICE_ROOT = Path(__file__).resolve().parents[4]  # 99-root/

# RVOICE-AUDIT-003: bellek-içi teslim token'ları için üst sınır — TTL'i dolmayan
# ama hiç çekilmeyen (istemci koptu) wav'ların birikmesine karşı ikinci fren.
_MAX_LIVE_TOKENS = 500

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+")

# XTTS'in tr karakter limiti 226 — noktalamasız markdown liste/tablo satırları
# gibi uzun tek segmentler bu limiti aşınca ses kırpılıyordu (RVOICE-TTSQ-4).
# 200 karakter payı bırakılarak alt-bölme tetiklenir.
_MAX_TTS_SEGMENT_CHARS = 200

# Alt-bölmede virgül/noktalı virgül/iki nokta sonrası aday kesim noktası.
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[,;:])\s+")


class TTSError(Exception):
    """TTS model/sentez hatası."""


def _resolve_dir(path_str: str) -> Path:
    """Göreceli yol ise 99-root'a göre çözer, mutlaksa olduğu gibi döner."""
    p = Path(path_str)
    return p if p.is_absolute() else _VOICE_ROOT / p


def _split_by_words(text: str, max_len: int) -> list[str]:
    """Virgülsüz/noktalamasız uzun metni kelime sınırından `max_len`'i aşmayacak
    parçalara böler — kelime/kısaltma asla ortadan bölünmez ("vb.", "Dr." vb.
    tek parça olarak kalır, yalnızca boşluklardan kesilir)."""
    words = text.split(" ")
    chunks: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip() if current else word
        if not current or len(candidate) <= max_len:
            current = candidate
        else:
            chunks.append(current)
            current = word
    if current:
        chunks.append(current)
    return chunks


def _split_long_segment(text: str, max_len: int = _MAX_TTS_SEGMENT_CHARS) -> list[str]:
    """`max_len` karakteri aşan tek bir segmenti (ör. noktalamasız markdown
    liste/tablo satırı) virgül/kelime sınırından böler — XTTS'in tr karakter
    limitini (226) aşarak ses kırpılmasını önler (RVOICE-TTSQ-4). Önce virgül/
    noktalı virgül/iki nokta sınırlarından greedy paketleme dener; tek bir
    öbek hâlâ limiti aşıyorsa (virgülsüz uzun metin) kelime sınırına düşer.
    Kelime/kısaltma asla ortadan bölünmez.
    """
    if len(text) <= max_len:
        return [text]

    clauses = [c for c in _CLAUSE_SPLIT_RE.split(text) if c]
    if len(clauses) <= 1:
        return _split_by_words(text, max_len)

    chunks: list[str] = []
    current = ""
    for clause in clauses:
        candidate = f"{current} {clause}".strip() if current else clause
        if not current or len(candidate) <= max_len:
            current = candidate
        else:
            chunks.append(current)
            current = clause
    if current:
        chunks.append(current)

    result: list[str] = []
    for chunk in chunks:
        result.extend(_split_by_words(chunk, max_len) if len(chunk) > max_len else [chunk])
    return result


def split_sentences(text: str) -> list[str]:
    """Metni cümle bazlı parçalara böler (boş parçalar elenir).

    Basit noktalama-tabanlı bölme; kısaltmalarda mükemmel değildir ama
    cümle-bazlı sıralı TTS oynatımı için yeterlidir (ilk cümle hızlı gelir).
    Ardından her cümle `_MAX_TTS_SEGMENT_CHARS`'ı aşıyorsa (ör. noktalamasız
    markdown liste/tablo satırı) `_split_long_segment()` ile ayrıca bölünür
    (RVOICE-TTSQ-4).
    """
    stripped = text.strip()
    if not stripped:
        return []
    parts = _SENTENCE_SPLIT_RE.split(stripped)
    sentences = [p.strip() for p in parts if p.strip()]
    result: list[str] = []
    for sentence in sentences:
        result.extend(_split_long_segment(sentence))
    return result


class TTSProvider(Protocol):
    """TTS motoru soyutlaması (DIP) — Piper, XTTS vb. farklı motorlar bu protokolü uygular.

    `TTSService` yalnızca bu protokol üzerinden çalışır; motora özel model
    yükleme/sentezleme detaylarını bilmez. Yeni bir motor eklemek için bu
    protokolü uygulayan yeni bir sınıf + `get_tts_provider()` içine bir dal
    yeterlidir — `TTSService` değişmez (OCP).
    """

    @property
    def voice_name(self) -> str:
        """Önbellek anahtarında kullanılan ses/model kimliği."""
        ...

    def is_loaded(self) -> bool:
        """Model şu anda bellekte yüklü mü?"""
        ...

    def ensure_loaded(self) -> None:
        """Model yüklü değilse yükler. Kurulum/model eksikse `TTSError` fırlatır."""
        ...

    def synthesize(self, text: str) -> bytes:
        """Yüklü modeli kullanarak metni wav byte'larına çevirir (`ensure_loaded()` sonrası çağrılır)."""
        ...

    def unload(self) -> None:
        """Modeli bellekten atar (idle-unload / kill-switch)."""
        ...


class PiperTTSProvider:
    """Piper TTS motoru — onnxruntime tabanlı, CPU-hafif model (RVOICE-2).

    `TTSProvider` protokolünün somut implementasyonu; model yükleme/sentez
    detayları burada izole edilmiştir, `TTSService` bunlardan habersizdir.
    """

    def __init__(self, voice_name: str, model_dir: Path) -> None:
        self._voice_name = voice_name
        self._model_dir = model_dir
        self._voice: Any = None

    @property
    def voice_name(self) -> str:
        return self._voice_name

    def is_loaded(self) -> bool:
        return self._voice is not None

    def ensure_loaded(self) -> None:
        if self._voice is not None:
            return

        try:
            from piper import PiperVoice
        except ImportError as exc:
            raise TTSError(
                f"piper-tts paketi kurulu değil: {exc}. Kurulum: pip install piper-tts"
            ) from exc

        model_path = self._model_dir / f"{self._voice_name}.onnx"
        config_path = self._model_dir / f"{self._voice_name}.onnx.json"
        if not model_path.is_file():
            raise TTSError(
                f"Piper ses modeli bulunamadı: {model_path}. "
                f"VOICE_TTS_MODEL_DIR altına {self._voice_name}.onnx (+ .onnx.json) indirin."
            )

        try:
            self._voice = PiperVoice.load(
                str(model_path),
                config_path=str(config_path) if config_path.is_file() else None,
            )
        except Exception as exc:
            raise TTSError(f"Piper ses modeli yüklenemedi: {exc}") from exc

    def synthesize(self, text: str) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav_file:
            self._voice.synthesize_wav(text, wav_file)
        return buf.getvalue()

    def unload(self) -> None:
        self._voice = None
        gc.collect()


class FallbackTTSProvider:
    """Birincil motor başarısız olursa yedek motora düşen bileşik `TTSProvider` (RVOICE-AUDIT-003).

    Tipik kullanım: `XTTSProvider` (izole venv, ağır) birincil, `PiperTTSProvider`
    yedek. `ensure_loaded()` birincili dener; `TTSError` alırsa uyarı loglayıp
    yedeği yükler. `synthesize()` birincil motorun sentez anındaki hatasında
    (worker çöktü) da yedeğe geçer. Yedek aktifken `retry_after_s` sn sonra
    `is_loaded()` bilinçli olarak False döner → `TTSService` bir sonraki
    sentezde `ensure_loaded()` çağırır ve birincil yeniden denenir.

    `voice_name` AKTİF motorun adını döner — `TTSService` önbellek anahtarını
    bundan türettiği için Piper çıktısı XTTS anahtarı altında kalıcılaşmaz.
    """

    def __init__(self, primary: TTSProvider, fallback: TTSProvider, retry_after_s: int = 300) -> None:
        self._primary = primary
        self._fallback = fallback
        self._retry_after_s = retry_after_s
        self._active: TTSProvider | None = None
        self._primary_failed_at: float | None = None

    @property
    def voice_name(self) -> str:
        return (self._active or self._primary).voice_name

    @property
    def active(self) -> TTSProvider | None:
        return self._active

    def is_loaded(self) -> bool:
        if self._active is None or not self._active.is_loaded():
            return False
        if self._active is self._fallback and self._primary_retry_due():
            return False  # birincili yeniden denemek için yükleme yoluna zorla
        return True

    def _primary_retry_due(self) -> bool:
        return (
            self._primary_failed_at is not None
            and (time.monotonic() - self._primary_failed_at) >= self._retry_after_s
        )

    def ensure_loaded(self) -> None:
        if self._active is self._fallback and self._fallback.is_loaded() and not self._primary_retry_due():
            return
        try:
            self._primary.ensure_loaded()
        except TTSError as exc:
            self._primary_failed_at = time.monotonic()
            logger.warning(
                "TTS birincil motor (%s) yüklenemedi, yedeğe (%s) düşülüyor: %s",
                self._primary.voice_name, self._fallback.voice_name, exc,
            )
            self._fallback.ensure_loaded()
            self._active = self._fallback
            return
        if self._active is self._fallback:
            logger.info("TTS birincil motor (%s) yeniden yüklendi, yedek bırakılıyor", self._primary.voice_name)
            with contextlib.suppress(Exception):
                self._fallback.unload()
        self._primary_failed_at = None
        self._active = self._primary

    def synthesize(self, text: str) -> bytes:
        if self._active is None:
            raise TTSError("TTS motoru hazır değil (ensure_loaded() önce çağrılmalı)")
        if self._active is self._fallback:
            return self._fallback.synthesize(text)
        try:
            return self._primary.synthesize(text)
        except TTSError as exc:
            self._primary_failed_at = time.monotonic()
            logger.warning(
                "TTS birincil motor sentezde başarısız, bu cümle yedekle üretiliyor: %s", exc,
            )
            self._fallback.ensure_loaded()
            self._active = self._fallback
            return self._fallback.synthesize(text)

    def unload(self) -> None:
        for provider in (self._primary, self._fallback):
            with contextlib.suppress(Exception):
                provider.unload()
        self._active = None


class TTSService:
    """TTS orkestrasyonu — lazy-load + idle-unload + LRU disk önbellek + teslim token'ları.

    Gerçek sentezi bir `TTSProvider`'a devreder (constructor injection, DIP);
    hangi motorun kullanılacağını bilmez. Kullanım: `get_tts_service()`
    üzerinden process-wide singleton olarak alınır.
    """

    def __init__(self, provider: TTSProvider) -> None:
        settings = get_settings()
        self._provider = provider
        self._cache_dir = _resolve_dir(settings.voice_tts_cache_dir)
        self._cache_max_files = settings.voice_tts_cache_max_files
        self._idle_unload_s = settings.voice_tts_idle_unload_s
        self._token_ttl_s = settings.voice_tts_token_ttl_s

        self._cache_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.Lock()
        self._last_used = time.monotonic()
        self._unload_thread: threading.Thread | None = None
        self._stopping = False

        self._tokens: dict[str, tuple[bytes, float]] = {}
        self._tokens_lock = threading.Lock()

    def _ensure_provider_loaded(self) -> None:
        with self._lock:
            self._ensure_provider_loaded_locked()

    def _ensure_provider_loaded_locked(self) -> None:
        """Çağıran `self._lock`'u tutmalıdır (RVOICE-AUDIT-003 — sentezle aynı kilit)."""
        self._last_used = time.monotonic()
        if self._provider.is_loaded():
            return

        self._provider.ensure_loaded()

        logger.info("TTS modeli yüklendi: %s", self._provider.voice_name)
        self._last_used = time.monotonic()
        self._ensure_maintenance_thread()

    def _ensure_maintenance_thread(self) -> None:
        if self._unload_thread is None:
            self._unload_thread = threading.Thread(
                target=self._idle_unload_loop, daemon=True, name="tts-idle-unload"
            )
            self._unload_thread.start()

    def _idle_unload_loop(self) -> None:
        """Model boşta kaldığında (`VOICE_TTS_IDLE_UNLOAD_S`) bellekten atar; süresi
        dolan teslim token'larını periyodik süpürür (RVOICE-AUDIT-003 — önceden
        süpürme yalnızca yeni sentez/çekme anında yapılıyordu, sessiz oturumda
        süresi dolmuş wav'lar TTL sonrası da bellekte kalıyordu)."""
        while not self._stopping:
            time.sleep(_IDLE_CHECK_POLL_S)
            if self._stopping:
                break
            with self._tokens_lock:
                self._sweep_tokens_locked()
            with self._lock:
                if self._provider.is_loaded() and (time.monotonic() - self._last_used) > self._idle_unload_s:
                    logger.info(
                        "TTS modeli boşta kaldı (%ds) — bellekten atılıyor", self._idle_unload_s
                    )
                    self._provider.unload()

    def _cache_path(self, text: str) -> Path:
        """Önbellek dosya yolunu döner. `text` çağıran tarafından zaten
        normalize edilmiş olmalı (bkz. `_synthesize_sync`) — aksi halde aynı
        cümlenin ham/temiz varyantları farklı anahtarlara düşer ve bozuk
        render'lar diskte kalıcılaşır (RVOICE-TTSQ-2)."""
        key = hashlib.sha256(f"{self._provider.voice_name}:{text}".encode("utf-8")).hexdigest()
        return self._cache_dir / f"{key}.wav"

    def _evict_cache_if_needed(self) -> None:
        files = sorted(self._cache_dir.glob("*.wav"), key=lambda p: p.stat().st_mtime)
        excess = len(files) - self._cache_max_files
        for p in files[:excess]:
            with contextlib.suppress(OSError):
                p.unlink()

    def _synthesize_sync(self, text: str) -> bytes:
        # Anahtar VE sentez girdisi aynı normalize edilmiş metinden türetilir
        # (RVOICE-TTSQ-2 — kök neden: ham metinden anahtar üretmek, çağıran
        # normalize etmeyi unutursa bozuk render'ı "temiz" bir anahtar altında
        # kalıcılaştırıyordu). Zaten normalize edilmiş metin için bu işlem
        # idempotenttir.
        normalized = normalize_for_speech(text) or text
        cache_path = self._cache_path(normalized)
        if cache_path.is_file():
            with contextlib.suppress(OSError):
                cache_path.touch()  # LRU: mtime güncellenir
            return cache_path.read_bytes()

        # RVOICE-AUDIT-003: yükleme + sentez aynı kilit altında — (1) idle-unload
        # thread'i uzun bir XTTS sentezinin ortasında modeli boşaltamaz (önceden
        # `_last_used` yalnızca sentez SONUNDA güncelleniyordu), (2) eşzamanlı
        # synthesize_sentence() çağrıları tek motora sırayla iner (Piper'ın onnx
        # oturumu/XTTS pipe protokolü paylaşımlı kaynaktır).
        with self._lock:
            self._ensure_provider_loaded_locked()
            # Yedek motora düşülmüşse (FallbackTTSProvider) voice_name değişmiş
            # olabilir — anahtar aktif motora göre yeniden hesaplanır.
            active_cache_path = self._cache_path(normalized)
            if active_cache_path != cache_path and active_cache_path.is_file():
                with contextlib.suppress(OSError):
                    active_cache_path.touch()
                self._last_used = time.monotonic()
                return active_cache_path.read_bytes()
            cache_path = active_cache_path
            audio_bytes = self._provider.synthesize(normalized)
            self._last_used = time.monotonic()

        try:
            cache_path.write_bytes(audio_bytes)
            self._evict_cache_if_needed()
        except OSError as exc:
            logger.warning("TTS önbellek yazma hatası (yok sayılıyor): %s", exc)

        return audio_bytes

    async def synthesize_sentence(self, text: str) -> bytes:
        """Tek bir metni (tercihen tek cümle) wav byte'larına çevirir; sonucu diskte önbellekler."""
        stripped = text.strip()
        if not stripped:
            raise TTSError("Boş metin sentezlenemez")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._synthesize_sync, stripped)

    async def synthesize_sentences(self, text: str) -> list[str]:
        """Metni cümlelere böler, her birini sırayla sentezler ve teslim token'ı listesi döner.

        Dönen token'lar sırayla `GET /remote/api/voice/tts/{token}` ile çekilip
        oynatılır (uzun cevapta ilk ses hızlı gelir).
        """
        tokens: list[str] = []
        for sentence in split_sentences(text):
            audio_bytes = await self.synthesize_sentence(sentence)
            tokens.append(self._register_token(audio_bytes))
        return tokens

    def _register_token(self, audio_bytes: bytes) -> str:
        token = uuid.uuid4().hex
        expires_at = time.monotonic() + self._token_ttl_s
        with self._tokens_lock:
            self._sweep_tokens_locked()
            self._tokens[token] = (audio_bytes, expires_at)
            # Üst sınır aşılırsa en eski (ekleme sırası = üretim sırası) düşer.
            while len(self._tokens) > _MAX_LIVE_TOKENS:
                oldest = next(iter(self._tokens))
                del self._tokens[oldest]
        self._ensure_maintenance_thread()
        return token

    def live_token_count(self) -> int:
        with self._tokens_lock:
            return len(self._tokens)

    def resolve_token(self, token: str) -> bytes | None:
        """Token geçerliyse wav byte'larını döner; yok/süresi geçmişse `None`."""
        with self._tokens_lock:
            self._sweep_tokens_locked()
            entry = self._tokens.get(token)
            if entry is None:
                return None
            audio_bytes, expires_at = entry
            if time.monotonic() > expires_at:
                del self._tokens[token]
                return None
            return audio_bytes

    def _sweep_tokens_locked(self) -> None:
        now = time.monotonic()
        expired = [t for t, (_, exp) in self._tokens.items() if now > exp]
        for t in expired:
            del self._tokens[t]

    def unload_now(self) -> None:
        """Modeli hemen bellekten atar (RVOICE-3 §5.9 kill-switch — idle-unload'un
        elle tetiklenmiş hali). Sonraki `synthesize_sentence()` çağrısı modeli
        otomatik yeniden yükler (`_ensure_provider_loaded()`); disk önbelleği etkilenmez.
        """
        with self._lock:
            if self._provider.is_loaded():
                self._provider.unload()
                logger.info("TTS modeli bellekten atıldı (kill-switch)")

    def stop(self) -> None:
        """Arka plan idle-unload thread'ini durdurur (shutdown hook)."""
        self._stopping = True


def get_tts_provider() -> TTSProvider:
    """Ayarlara göre TTS motorunu seçen factory (DIP) — `VOICE_TTS_BACKEND` ile seçilir.

    Yeni bir motor eklenince mevcut dallar değiştirilmez; yeni bir `TTSProvider`
    implementasyonu + burada yeni bir seçim dalı eklenir (OCP). `xtts_provider`
    modülü burada lazy import edilir — torch/coqui-tts ağır bağımlılıkları,
    backend piper iken ana API sürecine hiç yüklenmez (RVOICE-XTTS-3).
    """
    settings = get_settings()
    piper = PiperTTSProvider(
        voice_name=settings.voice_tts_voice,
        model_dir=_resolve_dir(settings.voice_tts_model_dir),
    )
    if settings.voice_tts_backend == "xtts":
        from .xtts_provider import XTTSProvider

        xtts = XTTSProvider(
            model_dir=_resolve_dir(settings.voice_tts_xtts_model_dir),
            speaker_wav=_resolve_dir(settings.voice_tts_xtts_speaker_wav),
            device_pref=settings.voice_tts_xtts_device,
            language=settings.voice_tts_xtts_lang,
            venv_python=_resolve_dir(settings.voice_tts_xtts_venv_python),
        )
        # RVOICE-AUDIT-003: XTTS venv'i/checkpoint'i yoksa ya da worker çökerse Piper'a düş.
        if (settings.voice_tts_fallback_backend or "").strip().lower() == "piper":
            return FallbackTTSProvider(
                xtts, piper, retry_after_s=settings.voice_tts_fallback_retry_s,
            )
        return xtts
    return piper


_service: TTSService | None = None
_service_lock = threading.Lock()


def get_tts_service() -> TTSService:
    """Process-wide TTSService singleton'ını döndürür (lazy oluşturma)."""
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = TTSService(get_tts_provider())
    return _service
