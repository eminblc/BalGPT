"""VoiceTaskRouter — sesli görev yönlendirme + paralel oturum (RVOICE-5, plan §5.6).

RVOICE-3/4'ün V1 minimal döngüsünde her söz AYNI `web_voice_*` bridge
session'ında, WS receive loop'unu bloklayarak sırayla işleniyordu (tek
`session_id` bağlantı açılışında bir kez üretiliyor, `_handle_utterance`
her seferinde `await` ile bekleniyordu — bkz. `routers/remote/_voice.py`
RVOICE-3 docstring'i). Bu modül onun yerine:

  - Her yeni görev sözü kendi `web_voice_*` session_id'sini alır ve
    `asyncio.create_task()` ile PARALEL çalışır — WS receive loop'u
    bloklanmaz, kullanıcı iş sürerken yeni bir söz söyleyebilir (örn. "dur"
    ya da başka bir görev).
  - "dur/iptal" (`VoiceIntent.CANCEL`, sınıflandırma `concierge.py`'de)
    aktif görev(ler)i Bridge'in `/cancel` endpoint'ine POST ederek gerçekten
    durdurur (`guards/commands/cancel_cmd.py::_cancel_bridge_query` ile aynı
    HTTP çağrısı — ama session dict'teki `active_context`'e değil, bu
    router'ın kendi izlediği voice session_id'lerine hedeflenir; bilinçli
    olarak kopyalandı, `CancelCommand` session-keyed çalıştığından burada
    doğrudan yeniden kullanılamaz).
  - Meşgulken (aktif paralel görev varken) yeni görev sözü gelirse — global
    `voice_auto_parallel` ayarı (vars. False → teyitli) kapalıysa önce sesli
    teyit istenir ("Şu an X sürüyor — bunu paralel başlatayım mı?"); sıradaki
    söz evet/hayır olarak yorumlanır (`classify_confirmation_reply`). Ayar
    açıksa (kullanıcı "sormadan paralel başlat"ı etkinleştirdiyse) teyit
    atlanır, görev doğrudan paralel başlar.

Her WS bağlantısı kendi `VoiceTaskRouter` örneğini alır (bağlantı-yerel
state — tek kullanıcılı sistemde aynı anda tek voice WS bağlantısı beklenir).
Aynı projeye ikinci paralel görev çakışma koruması RVOICE-10 kapsamındadır.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from typing import Awaitable, Callable

from ...config import settings

logger = logging.getLogger(__name__)

# `routers/remote/_voice.py::_VOICE_SESSION_PREFIX` ile aynı değer.
_VOICE_SESSION_PREFIX = "web_voice_"

_YES_RE = re.compile(
    r"\b(evet|tamam|olur|başlat\w*|onayl\w*|yes|ok(ay)?|sure|go\s+ahead)\b",
    re.IGNORECASE,
)
_NO_RE = re.compile(
    r"\b(hay[ıi]r|iptal(\s+et)?|vazge[cç]\w*|dur|no|cancel|stop)\b",
    re.IGNORECASE,
)


async def _cancel_bridge_session(session_id: str) -> bool:
    """Bridge'deki belirli bir `session_id`'ye ait aktif sorguyu iptal eder.

    `cancel_cmd.py::_cancel_bridge_query` ile aynı HTTP çağrısı — kasıtlı
    olarak burada tekrarlandı: o fonksiyon `session["active_context"]`'e göre
    TEK bir (Telegram/WhatsApp "main") session_id hesaplıyor, burada ise
    paralel voice görevlerinin KENDİ session_id'leri hedefleniyor.
    """
    import httpx

    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.post(
                f"{settings.claude_bridge_url}/cancel",
                headers={"X-Api-Key": settings.api_key.get_secret_value()},
                json={"session_id": session_id},
            )
            data = r.json()
            return bool(data.get("ok", False))
    except Exception as exc:
        logger.warning("VoiceTaskRouter: Bridge cancel isteği başarısız (session=%s): %s", session_id, exc)
        return False


class _ActiveVoiceTask:
    __slots__ = ("session_id", "text", "task", "started_at")

    def __init__(self, session_id: str, text: str, task: "asyncio.Task[None]") -> None:
        self.session_id = session_id
        self.text = text
        self.task = task
        self.started_at = time.time()


class VoiceTaskRouter:
    """Tek bir `/remote/voice/ws` bağlantısı için görev yönlendirme + paralel oturum durumu."""

    def __init__(self) -> None:
        self._active: dict[str, _ActiveVoiceTask] = {}
        self._pending_confirmation: str | None = None

    # ── Meşguliyet / aktif görev sorgulama ───────────────────────────────
    def _reap_done(self) -> None:
        for sid in [sid for sid, entry in self._active.items() if entry.task.done()]:
            del self._active[sid]

    def is_busy(self) -> bool:
        self._reap_done()
        return bool(self._active)

    def active_summary(self) -> str | None:
        """Aktif görevlerden ilkinin (tek kullanıcı, genelde tek aktif görev) metnini döner."""
        self._reap_done()
        if not self._active:
            return None
        return next(iter(self._active.values())).text

    # ── Bekleyen paralel-başlatma teyidi ─────────────────────────────────
    def set_pending_confirmation(self, text: str) -> None:
        self._pending_confirmation = text

    def pop_pending_confirmation(self) -> str | None:
        text = self._pending_confirmation
        self._pending_confirmation = None
        return text

    def has_pending_confirmation(self) -> bool:
        return self._pending_confirmation is not None

    @staticmethod
    def classify_confirmation_reply(text: str) -> bool | None:
        """Teyit sözünü evet(True)/hayır(False)/belirsiz(None) olarak yorumlar."""
        if _YES_RE.search(text):
            return True
        if _NO_RE.search(text):
            return False
        return None

    # ── Görev başlatma / iptal ────────────────────────────────────────────
    def start(self, text: str, run: Callable[[str], Awaitable[None]]) -> str:
        """Yeni bir görevi kendi `session_id`'siyle PARALEL (`asyncio.create_task`) başlatır.

        `run(session_id)` çağırana aittir — genelde `web_channel_context(session_id)`
        içinde GuardChain + `_dispatcher.handle_common_message()` çağırır (bkz.
        `routers/remote/_voice.py::_start_voice_task`). Döndürülen `session_id`
        yalnızca loglama/test amaçlıdır.
        """
        session_id = f"{_VOICE_SESSION_PREFIX}{uuid.uuid4().hex}"
        task = asyncio.create_task(run(session_id), name=f"voice-task-{session_id}")
        self._active[session_id] = _ActiveVoiceTask(session_id, text, task)
        task.add_done_callback(lambda t, sid=session_id: self._on_task_done(sid, t))
        return session_id

    def _on_task_done(self, session_id: str, task: "asyncio.Task[None]") -> None:
        """Bitmiş görevi kayıttan düşürür ve istisnasını LOGLAR (RVOICE-AUDIT-001).

        Önceden `create_task` ile başlatılan görevin istisnası hiç okunmuyordu —
        asyncio bunu ancak GC anında "Task exception was never retrieved" olarak
        raporluyordu (ne zaman/hangi söz için olduğu görünmüyordu).
        """
        self._active.pop(session_id, None)
        if task.cancelled():
            logger.info("VoiceTaskRouter: görev iptal edildi (session=%s)", session_id)
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "VoiceTaskRouter: sesli görev istisnayla bitti (session=%s): %r", session_id, exc,
                exc_info=exc,
            )

    async def cancel_active(self) -> bool:
        """Aktif görev(ler)i Bridge tarafında iptal eder. En az biri iptal edildiyse True döner."""
        self._reap_done()
        if not self._active:
            return False
        cancelled_any = False
        for entry in list(self._active.values()):
            if await _cancel_bridge_session(entry.session_id):
                cancelled_any = True
            entry.task.cancel()
        return cancelled_any
