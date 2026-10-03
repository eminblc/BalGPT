"""/sleep komutu — sunucuyu belirtilen süre RAM'e askıya al, RTC alarmıyla uyan (SLEEP-1).

Kullanım: `/sleep 60` · `/sleep 30dk` · `/sleep 1s` · `/sleep 1s30dk` (1–720 dk).

Güvenlik (GUARDRAILS.md KATEGORİ 1 — Sistem kapatma/uyutma; sabahki ajan
akışıyla eşit ya da daha sıkı):
  - Yalnız owner: guard zinciri (`OwnerPermissionGuard`) owner dışındaki her
    göndericiyi komuta ulaşmadan keser ve owner'a bildirir.
  - `Perm.OWNER_TOTP` + `_MATH_CHALLENGE_CMDS` → /restart, /shutdown ile aynı
    kademe: önce matematik sorusu (bilinçli onay), sonra TEK bir owner TOTP.
    TOTP doğrulaması ortak `PermissionManager` üzerinden — brute-force kilidi
    (3 deneme → 15 dk) ve replay koruması aynen geçerli.
  - `preflight()` argümanı ve makine desteğini auth akışından ÖNCE denetler:
    hatalı süre TOTP kodu harcatmaz.
  - Ayrıcalıklı adımlar mevcut desktop `sudo_exec` yolundan geçer ve yalnız
    `rtcwake -m no|disable` ile `systemctl suspend` çalıştırabilir.
  - Her adım `security.log`'a WARNING olarak düşer (bu modül + servis logger'ı).
"""
from __future__ import annotations

import logging
import time

from ...features.system_sleep import (
    SleepDurationError,
    SleepDurationParser,
    get_system_sleep_service,
)
from ...i18n import t
from ...store.message_logger import _mask_phone
from ..permission import Perm
from ._preflight import PreflightResult
from ._sleep_reporter import MessengerSleepReporter, format_wake_time
from .registry import registry

logger = logging.getLogger(__name__)


class SleepCommand:
    cmd_id      = "/sleep"
    perm        = Perm.OWNER_TOTP
    label       = "Uyku (süreli askıya alma)"
    description = (
        "Sunucuyu verilen süre kadar RAM'e askıya alır, RTC alarmıyla kendisi uyanır "
        "(1–720 dk; matematik + TOTP). Kapatma/yeniden başlatma yapmaz."
    )
    usage       = "/sleep <süre>  — örn. /sleep 60 · /sleep 30dk · /sleep 1s · /sleep 1s30dk"

    def __init__(
        self,
        parser: SleepDurationParser | None = None,
        service_factory=get_system_sleep_service,
        reporter_factory=MessengerSleepReporter,
        now=time.time,
    ) -> None:
        self._parser = parser or SleepDurationParser()
        self._service_factory = service_factory
        self._reporter_factory = reporter_factory
        self._now = now

    # ── Auth akışından önce (bkz. _preflight.py) ──────────────────────

    def preflight(self, arg: str, lang: str) -> PreflightResult:
        try:
            minutes = self._parser.parse(arg)
        except SleepDurationError as exc:
            return PreflightResult(ok=False, message=t(exc.key, lang, **exc.params))

        service = self._service_factory()
        rejection = self._service_rejection(service, lang)
        if rejection is not None:
            return PreflightResult(ok=False, message=rejection)

        message = t(
            "sleep.preview", lang,
            minutes=minutes,
            wake_time=format_wake_time(self._now() + minutes * 60),
        )
        busy_work = _describe_active_work()
        if busy_work:
            message += "\n" + t("sleep.active_work_warning", lang, work=busy_work)
        return PreflightResult(ok=True, message=message)

    # ── Matematik + TOTP sonrası ─────────────────────────────────────

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger

        lang = session.get("lang", "tr")
        messenger = get_messenger()

        # Savunma derinliği: auth akışını atlatan bir çağrı yolu olsa bile
        # argüman burada yeniden doğrulanır.
        try:
            minutes = self._parser.parse(arg)
        except SleepDurationError as exc:
            logger.warning("/sleep: geçersiz süre reddedildi arg=%r", (arg or "")[:32])
            await messenger.send_text(sender, t(exc.key, lang, **exc.params))
            return

        service = self._service_factory()
        rejection = self._service_rejection(service, lang)
        if rejection is not None:
            logger.warning("/sleep: reddedildi (destek/meşgul) sender=%s", _mask_phone(sender))
            await messenger.send_text(sender, rejection)
            return

        logger.warning(
            "/sleep: owner onayı (matematik + TOTP) tamam — uyku akışı başlatılıyor minutes=%d sender=%s",
            minutes, _mask_phone(sender),
        )
        reporter = self._reporter_factory(sender, lang, messenger.send_text)
        service.start(minutes, reporter)

    @staticmethod
    def _service_rejection(service, lang: str) -> str | None:
        problem = service.check_support()
        if problem is not None:
            return t("sleep.failed", lang, reason=t(problem.key, lang, **problem.params))
        if service.is_busy():
            return t("sleep.failed", lang, reason=t("sleep.reason_busy", lang))
        return None


def _describe_active_work() -> str:
    """Uyku sırasında donacak işlerin kısa özeti (yoksa boş)."""
    from ..runtime_state import get_active_backlog_project_ids, get_active_bridge_queries

    parts: list[str] = []
    try:
        queries = get_active_bridge_queries()
        if queries:
            parts.append(f"Claude: {len(queries)}")
        projects = get_active_backlog_project_ids()
        if projects:
            parts.append("backlog: " + ", ".join(sorted(projects)))
    except Exception:  # noqa: BLE001 — uyarı best-effort, akışı kırmaz
        logger.debug("/sleep: aktif iş özeti alınamadı", exc_info=True)
    return " · ".join(parts)


registry.register(SleepCommand())
