"""VoiceAnnouncer — proaktif seslendirme + pasif mod (RVOICE-7, plan §5.7).

Sesli asistan bağlantısı açıkken üç olay türünün nasıl seslendirileceğini
tek yerden karara bağlar (plan §5.7 tablosu):

  - `kind="progress"` — ara ilerleme bildirimi: kısa metin aynen, uzun metin
    yalnızca ilk cümlesiyle seslendirilir.
  - `kind="done"` — iş bitti duyurusu: kısa metin aynen, uzun metinde tüm
    içerik okunmaz; "detayını ister misin?" istemi seslendirilir (tam metin
    yine de `text` alanıyla transcript'e/ekrana düşer — yalnızca TTS kısaltılır).
  - `kind="system"` — birincil kanala (WhatsApp/Telegram) giden proaktif bir
    bildirim; sesli oturum açıkken aynı anda seslendirilir. `MirroringMessenger.
    _mirror()` (RWEB-NOTIF-1) buraya bağlanır — bu sınıf o aynanın tüketicisidir
    (bkz. `concierge.py` docstring'indeki not).

Pasif mod (`guards/runtime_state.get_voice_passive_mode`, `/remote/voice/ws`
`{"type":"passive","on":true}` ile açılır) üçünü de tamamen susturur —
`should_speak()` False dönünce hiçbir TTS sentezi yapılmaz; olaylar yine de
normal WS mesajları (`reply`/`notification`) üzerinden transcript'e sessizce
düşer, çünkü bu sınıf yalnızca SESLENDİRMEYİ (TTS push'unu) engeller, metin
teslimatına karışmaz.

RVOICE-13: `kind="progress"` artık `announce_progress()` üzerinden gerçek bir
çağırana bağlı — `features/backlog_executor/runner.py`
(`_announce_item_progress`) her item tamamlandığında/başarısız olduğunda
best-effort bir ara ilerleme bildirimi seslendirir. `announce_system()`'den
farkı: bildirim geçmişine (`NotificationStore`) yazılmaz, yalnızca aktif sesli
WS soketine seslendirilir — ara ilerleme kalıcı bir bildirim değildir.
"""
from __future__ import annotations

import logging

from ...guards.runtime_state import get_active_remote_sockets, get_voice_passive_mode
from ...i18n import t

logger = logging.getLogger(__name__)

# Bu eşiğin altındaki metinler "kısa" sayılır ve aynen seslendirilir.
_SHORT_TEXT_CHARS = 160


class VoiceAnnouncer:
    """Proaktif olayları (progress/done/system) sesli oturuma seslendirir."""

    def should_speak(self) -> bool:
        """Pasif modda proaktif seslendirme tamamen susturulur (plan §5.7)."""
        return not get_voice_passive_mode()

    def has_active_voice_socket(self) -> bool:
        return bool(get_active_remote_sockets("voice"))

    def shape_for_speech(self, text: str, kind: str, lang: str = "tr") -> str:
        """Metni `kind`'e göre seslendirilecek (kısaltılmış) forma indirger.

        Ekrana/transcript'e giden tam metni DEĞİŞTİRMEZ — yalnızca TTS'e
        verilecek metni üretir (çağıran tam metni ayrıca göndermeye devam eder).
        """
        stripped = text.strip()
        if not stripped or len(stripped) <= _SHORT_TEXT_CHARS:
            return stripped
        if kind == "progress":
            from .tts_service import split_sentences
            sentences = split_sentences(stripped)
            return sentences[0] if sentences else stripped
        if kind == "done":
            from .tts_service import split_sentences
            sentences = split_sentences(stripped)
            if not sentences:
                return stripped
            # Plan §5.7: "1-2 cümlelik sonuç duyurusu; uzun sonuçta 'detayı
            # ister misin?'" — önceki sürüm sonucu hiç seslendirmeden direkt
            # kalıp cümleye düşüyordu (RVOICE-QUALITY-1 bug'ı: sohbet
            # cevapları bile "iş tamamlandı" kalıbına dönüşüyordu). Artık
            # gerçek içeriğin ilk 1-2 cümlesi seslendirilir; yalnızca
            # bunun ötesinde içerik varsa detay istemi eklenir.
            summary = " ".join(sentences[:2])
            if len(sentences) <= 2:
                return summary
            return f"{summary} {t('voice.done_detail_prompt', lang)}"
        return stripped

    async def announce_system(self, text: str, lang: str = "tr") -> None:
        """Birincil kanala giden proaktif bir bildirimi sesli oturuma seslendirir.

        Pasif modda veya açık bir voice WS soketi yokken no-op — çağıran
        (`MirroringMessenger._mirror`) için best-effort'tur, asıl bildirim
        akışını asla bloklamaz/başarısız kılmaz.
        """
        if not self.should_speak() or not self.has_active_voice_socket():
            return
        speak_text = self.shape_for_speech(text, kind="system", lang=lang)
        await self._push(speak_text, lang=lang)

    async def announce_progress(self, text: str, lang: str = "tr") -> None:
        """Uzun süren bir işin (scan/backlog) ara ilerleme adımını sesli oturuma seslendirir.

        `announce_system()`'in aksine `NotificationStore`'a yazmaz — ara
        ilerleme kalıcı bir bildirim değildir, yalnızca aktif sesli WS
        soketi açıkken duyulur. Pasif modda veya soket yokken no-op;
        çağıran için best-effort'tur, asıl iş akışını asla bloklamaz/
        başarısız kılmaz.
        """
        if not self.should_speak() or not self.has_active_voice_socket():
            return
        speak_text = self.shape_for_speech(text, kind="progress", lang=lang)
        await self._push(speak_text, lang=lang)

    async def _push(self, text: str, lang: str = "tr") -> None:
        try:
            from .speech_text_normalizer import normalize_for_speech
            from .tts_service import get_tts_service
            clean_text = normalize_for_speech(text, lang=lang)
            tokens = await get_tts_service().synthesize_sentences(clean_text)
        except Exception as exc:
            logger.warning("VoiceAnnouncer: TTS sentezi başarısız (atlanıyor): %s", exc)
            return
        if not tokens:
            return
        payload = {"type": "reply", "text": text, "tts": tokens, "source": "system"}
        for ws in get_active_remote_sockets("voice"):
            try:
                await ws.send_json(payload)
            except Exception as exc:
                logger.debug("VoiceAnnouncer: WS push başarısız (görmezden geliniyor): %s", exc)


_instance: VoiceAnnouncer | None = None


def get_voice_announcer() -> VoiceAnnouncer:
    """Süreç boyunca tek örnek (diğer `get_*_service()` fabrikalarıyla simetrik)."""
    global _instance
    if _instance is None:
        _instance = VoiceAnnouncer()
    return _instance


def reset_voice_announcer() -> None:
    """Test izolasyonu için singleton'ı sıfırla. Production kodunda çağrılmamalı."""
    global _instance
    _instance = None
