"""Sahip onayı servisi (OWNER-APPROVAL-1): Evet/Hayır düğmeli soru gönder, cevabı kaydet.

Yerel bir süreç (ör. Mac'teki bir ajanın ssh ile çağırdığı iç uç) sahibe bir soru
sorar; sahip mesajlaşma kanalındaki düğmeye basınca kayıt kapanır, isteyen taraf
durumu sorgulayarak öğrenir. Bu modül yalnız akışı yönetir: durum `registry`'de,
mesaj gönderimi enjekte edilen `messenger`'da, çeviri `translate`'te.

Güvenlik:
  - Düğme `callback_data`'sı yalnız sahibe giden `answer_token`'ı taşır; isteği açan
    `request_id`'yi bilir, cevabı veremez (`registry` docstring'i).
  - Cevap yalnız sahibin kimliğinden kabul edilir (`owner_id` karşılaştırması); kanal
    yönlendiricisinin sahip denetimine ek ikinci kat.
"""
from __future__ import annotations

import logging
from typing import Awaitable, Callable, Protocol, Sequence

from .registry import AnswerOutcome, ApprovalRecord, OwnerApprovalRegistry

logger = logging.getLogger(__name__)

#: Düğme kimliği önekleri — `_dispatcher` kilitsiz düğme kaydı bunları yönlendirir.
APPROVE_PREFIX = "oappr_ok:"
DENY_PREFIX = "oappr_no:"
#: Soru metninde en çok kaç ayrıntı satırı gösterilir (sohbet taşmasın).
MAX_DETAIL_LINES = 20
MAX_LINE_CHARS = 200
MAX_TITLE_CHARS = 120


class _ButtonMessenger(Protocol):
    async def send_buttons(self, to: str, text: str, buttons: list[dict]) -> None: ...
    async def send_text(self, to: str, text: str) -> None: ...


Translate = Callable[..., str]


async def _default_lang() -> str:
    return "tr"


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class OwnerApprovalService:
    def __init__(
        self,
        registry: OwnerApprovalRegistry,
        messenger: Callable[[], _ButtonMessenger],
        owner_id: Callable[[], str],
        translate: Translate,
        lang: Callable[[], Awaitable[str]] = _default_lang,
    ) -> None:
        self._registry = registry
        self._messenger = messenger
        self._owner_id = owner_id
        self._t = translate
        self._lang = lang

    @property
    def registry(self) -> OwnerApprovalRegistry:
        return self._registry

    async def request(self, title: str, details: Sequence[str], ttl_seconds: int) -> ApprovalRecord:
        """Kaydı aç, sahibe düğmeli soruyu gönder. Gönderim düşerse kayıt reddedilmiş kapanır."""
        clean_title = _clip(title, MAX_TITLE_CHARS)
        record = self._registry.create(clean_title, ttl_seconds)
        lang = await self._lang()
        lines = [_clip(line, MAX_LINE_CHARS) for line in list(details)[:MAX_DETAIL_LINES] if str(line).strip()]
        minutes = max(1, round((record.expires_at - record.created_at) / 60))
        body = self._t("owner_approval.prompt", lang, title=clean_title,
                       details="\n".join(f"• {line}" for line in lines), minutes=minutes)
        buttons = [
            {"id": f"{APPROVE_PREFIX}{record.answer_token}", "title": self._t("owner_approval.btn_yes", lang)},
            {"id": f"{DENY_PREFIX}{record.answer_token}", "title": self._t("owner_approval.btn_no", lang)},
        ]
        try:
            await self._messenger().send_buttons(self._owner_id(), body, buttons)
        except Exception:
            # Soru sahibe ulaşmadıysa onay da gelemez: kaydı ret sayıp kapat.
            self._registry.answer(record.answer_token, approved=False)
            raise
        logger.info("owner_approval: soru gönderildi request=%s title=%r", record.request_id, clean_title)
        return record

    async def answer(self, sender: str, reply_id: str) -> AnswerOutcome:
        """Düğme cevabı. Sahip dışından gelen cevap kayda dokunmaz."""
        approved = reply_id.startswith(APPROVE_PREFIX)
        token = reply_id.split(":", 1)[1] if ":" in reply_id else ""
        if str(sender) != str(self._owner_id()):
            logger.warning("owner_approval: sahip dışı cevap yok sayıldı sender=%s", str(sender)[:6])
            return AnswerOutcome.UNKNOWN
        outcome, record = self._registry.answer(token, approved)
        lang = await self._lang()
        title = record.title if record else ""
        await self._messenger().send_text(
            self._owner_id(), self._t(f"owner_approval.answer_{outcome.value}", lang, title=title),
        )
        logger.info("owner_approval: cevap outcome=%s request=%s", outcome.value,
                    record.request_id if record else "-")
        return outcome


_service: OwnerApprovalService | None = None


def get_owner_approval_service() -> OwnerApprovalService:
    """Süreç içi tek örnek — iç uç ile düğme yönlendiricisi aynı kaydı görür."""
    global _service
    if _service is None:
        from ...adapters.messenger.messenger_factory import get_messenger
        from ...config import settings
        from ...i18n import t
        from ..owner_lang import owner_lang

        _service = OwnerApprovalService(
            OwnerApprovalRegistry(),
            messenger=get_messenger,
            owner_id=lambda: settings.owner_id,
            translate=t,
            lang=owner_lang,
        )
    return _service


async def handle_owner_approval_button(sender: str, reply_id: str) -> None:
    """`_dispatcher` kilitsiz düğme kaydının girişi."""
    await get_owner_approval_service().answer(sender, reply_id)
