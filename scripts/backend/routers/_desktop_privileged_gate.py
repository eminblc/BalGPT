"""`/internal/desktop` ayrıcalıklı eylemleri için komut başına onay kapısı (SEC-SKILL-P16A-011).

`sudo_exec` ve `run` root'a iner (`sudo -S` + saklı `SYSTEM_PSSWRD`). Bu iki
eylem masaüstü TOTP penceresinden (`_desktop_totp_gate`, 900 sn, süreç geneli)
YARARLANMAZ; her çağrı kendi onayını ister:

  1. İstek gelir → eylem + tam argv + çağıran (`session_id`) bir
     `PrivilegedRequest` olur. Onaylıysa onay tüketilir ve eylem bir kez çalışır.
  2. Onay yoksa sunucu sahibe komutun kendisini gösteren bir mesaj gönderir ve
     messenger'da tek komutluk TOTP bekler; çağırana `requires_totp` döner.
  3. Sahip kodu girer → yalnız o bekleyen istek onaylanır (TOTP tekrar
     koruması, AUDIT-009, kodu ikinci kez geçirmez).
  4. Çağıran AYNI isteği tekrar gönderir → onay tüketilir, eylem çalışır.

Kod LLM'den geçmez; brute-force kilidi masaüstü kapısıyla ortaktır
(`internal_desktop`). Sınır: `session_id` çağıranın beyanıdır — aynı kimliği ve
aynı argv'yi taklit eden bir süreç, sahibin gördüğü ve onayladığı o tek komutu
çalıştırabilir; başka bir şeyi değil.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional, Protocol

from ..features.desktop.privileged_approval import (
    OpenOutcome,
    PrivilegedApprovalRegistry,
    PrivilegedRequest,
)
from ..i18n import t

logger = logging.getLogger(__name__)

#: Root'a inen masaüstü eylemleri — pencere TOTP'si bunları geçirmez.
PRIVILEGED_ACTIONS: frozenset[str] = frozenset({"sudo_exec", "run"})

_ANONYMOUS_CALLER = "anonymous"


class TotpCodeVerifier(Protocol):
    """Tek TOTP kodunu doğrular, brute-force kilidini yönetir."""

    async def try_unlock(self, code: str) -> tuple[bool, Optional[int]]: ...


class OwnerPrompter(Protocol):
    """Sahibe bekleyen ayrıcalıklı isteği gösterir ve kod beklemeye geçer."""

    async def prompt(self, request: PrivilegedRequest, minutes: int) -> None: ...


class ApproveResult(str, Enum):
    APPROVED = "approved"
    INVALID = "invalid"
    LOCKOUT = "lockout"
    NONE_PENDING = "none_pending"


@dataclass(frozen=True)
class ApproveOutcome:
    result: ApproveResult
    request: PrivilegedRequest | None = None
    lockout_minutes: int = 0


def _denial(message: str, **extra: object) -> dict:
    return {"ok": False, "requires_totp": True, "requires_owner_approval": True, "message": message, **extra}


class DesktopPrivilegedGate:
    """Ayrıcalıklı eylemleri tek kullanımlık, isteğe bağlı sahip onayına bağlar.

    SRP: yalnız onay kararını ve akışını yönetir; komutu çalıştırmaz.
    DIP: kayıt defteri, TOTP doğrulayıcı ve sahip bildirimi constructor'dan gelir.
    """

    def __init__(
        self,
        registry: PrivilegedApprovalRegistry,
        verifier: TotpCodeVerifier,
        prompter: OwnerPrompter,
    ) -> None:
        self._registry = registry
        self._verifier = verifier
        self._prompter = prompter

    @staticmethod
    def applies(action: str) -> bool:
        return action in PRIVILEGED_ACTIONS

    async def enforce(self, request: PrivilegedRequest, lang: str) -> Optional[dict]:
        """None → bu istek onaylı, bir kez çalışabilir; dict → ret yanıtı."""
        if self._registry.consume_if_approved(request):
            logger.warning(
                "desktop_privileged_gate: onay tüketildi action=%s argv=%s caller=%s",
                request.action, list(request.argv)[:4], request.caller,
            )
            return None

        outcome = self._registry.open(request)
        minutes = max(1, self._registry.pending_remaining_seconds() // 60)
        if outcome is OpenOutcome.BUSY:
            return _denial(t("desktop.privileged.busy", lang, minutes=minutes))
        if outcome is OpenOutcome.ALREADY_PENDING:
            return _denial(t("desktop.privileged.still_pending", lang, minutes=minutes))

        try:
            await self._prompter.prompt(request, minutes)
        except Exception:  # noqa: BLE001 — sahip görmediyse onay da olamaz
            logger.exception("desktop_privileged_gate: sahibe onay mesajı gönderilemedi")
            self._registry.cancel_pending()
            return _denial(t("desktop.privileged.prompt_failed", lang))
        logger.warning(
            "desktop_privileged_gate: sahip onayı istendi action=%s argv=%s caller=%s",
            request.action, list(request.argv)[:4], request.caller,
        )
        return _denial(t("desktop.privileged.awaiting_owner", lang, minutes=minutes))

    async def approve_with_code(self, code: str) -> ApproveOutcome:
        """Sahibin messenger'dan girdiği kodla bekleyen isteği onaylar."""
        if self._registry.pending() is None:
            return ApproveOutcome(ApproveResult.NONE_PENDING)
        valid, lockout_remaining = await self._verifier.try_unlock(code)
        if valid:
            request = self._registry.approve_pending()
            if request is None:  # kod doğrulanırken süre doldu
                return ApproveOutcome(ApproveResult.NONE_PENDING)
            return ApproveOutcome(ApproveResult.APPROVED, request)
        if lockout_remaining is not None:
            self._registry.cancel_pending()
            return ApproveOutcome(ApproveResult.LOCKOUT, lockout_minutes=max(1, lockout_remaining // 60))
        return ApproveOutcome(ApproveResult.INVALID)

    def cancel(self) -> PrivilegedRequest | None:
        return self._registry.cancel_pending()


# ── İstek kurma ────────────────────────────────────────────────────

def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def build_privileged_request(
    action: str,
    *,
    sudo_cmd: Optional[list[str]],
    target: Optional[str],
    session_id: Optional[str],
) -> PrivilegedRequest | None:
    """Ayrıcalıklı istek birimini kurar; girdi eksik/geçersizse None.

    `run` için argv = (çözülmüş yol, `sha256=<içerik özeti>`): sahip onayladıktan
    sonra dosyanın içeriği değişirse parmak izi tutmaz, onay geçmez.
    """
    caller = (session_id or "").strip() or _ANONYMOUS_CALLER
    if action == "sudo_exec":
        if not sudo_cmd:
            return None
        return PrivilegedRequest(action, tuple(sudo_cmd), caller)
    if action == "run":
        if not target:
            return None
        path = Path(target).expanduser().resolve()
        if not path.is_file():
            return None
        digest = await asyncio.to_thread(_sha256_file, path)
        return PrivilegedRequest(action, (str(path), f"sha256={digest}"), caller)
    return None


# ── Sahip bildirimi (messenger) ────────────────────────────────────

class MessengerOwnerPrompter:
    """Sahibe komutu gösterir ve oturumunu tek komutluk TOTP beklemeye alır."""

    def __init__(self, owner_id: str) -> None:
        self._owner_id = owner_id

    async def prompt(self, request: PrivilegedRequest, minutes: int) -> None:
        from ..adapters.messenger.messenger_factory import get_messenger
        from ..guards import get_session_mgr

        session = get_session_mgr().get(self._owner_id)
        lang = session.get("lang", "tr")
        session.start_desktop_privileged_totp()
        await get_messenger().send_text(
            self._owner_id,
            t(
                "auth.desktop_privileged.prompt", lang,
                action=request.action,
                cmd=request.display_command,
                caller=request.caller,
                minutes=minutes,
            ),
        )


class _GateHolder:
    """Süreç geneli tek `DesktopPrivilegedGate` — ilk kullanımda kurulur."""

    def __init__(self) -> None:
        self._gate: DesktopPrivilegedGate | None = None

    def get(self) -> DesktopPrivilegedGate:
        if self._gate is None:
            from ..config import settings
            from ._desktop_totp_gate import DesktopTotpGate

            # ttl=0: doğrulama pencere açmaz; kilit anahtarı masaüstü kapısıyla ortak.
            verifier = DesktopTotpGate(ttl_seconds=0)
            self._gate = DesktopPrivilegedGate(
                PrivilegedApprovalRegistry(),
                verifier,
                MessengerOwnerPrompter(settings.owner_id),
            )
        return self._gate

    def reset(self) -> None:
        """Testler için — sonraki `get()` temiz bir kapı kurar."""
        self._gate = None


_holder = _GateHolder()


def get_desktop_privileged_gate() -> DesktopPrivilegedGate:
    """Process-wide `DesktopPrivilegedGate` singleton'u."""
    return _holder.get()


def reset_desktop_privileged_gate() -> None:
    _holder.reset()
