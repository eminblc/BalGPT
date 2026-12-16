"""EXEC-ENGINE-PLUGGABLE-001 — motorların Bridge'e taşıma yolları.

İki taşıma var; ikisi de `CodingEngine` sözleşmesini uygular ve hiç istisna
fırlatmadan sınıflandırılmış bir `BridgeOutcome` döndürür (AUDIT-004):

  * `ClaudeQueryEngine` — Bridge `/query` → Claude Code CLI. Bu, eski
    `BacklogExecutorAgent._call_bridge`'in gövdesidir; davranış (gövde alanları,
    süre, sınıflandırma, sahte-tamamlama korumaları) birebir aynıdır.
  * `CliBridgeEngine` — Bridge `/engine/query` → Claude dışı CLI (codex, gemini,
    cursor-agent, agy, yerel). Bridge hatanın türünü `engine_error` alanında
    döndürür; `EngineErrorMapper` onu bugünkü semantiğe eşler: kota → limit_hit
    (QUOTA), kimlik → koşu hatası (AUTH), ağ → geçici altyapı hatası (beklenir),
    kurulu değil → koşu hatası (beklenmez). Hiçbiri madde sayacına yazılmaz.

Yanıt doğrulaması (`AnswerValidator`: STATUS satırı, kota duyurusu, en kısa yanıt)
iki taşımada ortaktır.
"""
from __future__ import annotations

import logging
import re
from typing import Callable, Protocol

import httpx

from ....i18n import t
from .._bridge_paths import BridgePathPolicy, PathCheck, PathRejection
from .context_flags import ContextFlagsPolicy
from .._failures import (
    LIMIT_MESSAGE_RE,
    BridgeOutcome,
    FailureCause,
    FailureClassifier,
    FailureKind,
    FailureVerdict,
)

logger = logging.getLogger(__name__)

TRANSPORT_CLAUDE_QUERY = "claude_query"
TRANSPORT_BRIDGE_CLI = "bridge_cli"


class CodingEngine(Protocol):
    """Bir maddeyi (ya da birleştirme ajanını) tek çağrıda koşturan motor."""

    async def call(
        self,
        item_id: str,
        prompt: str,
        *,
        session_id: str,
        project_path: str,
        model: str = "",
        effort: str = "",
        thinking: bool = False,
        timeout_s: float | None = None,
    ) -> BridgeOutcome:
        """Çağrıyı yap ve sonucu sınıflandır; ASLA istisna fırlatmaz."""


# EXEC-ITEM-MODEL-1: "engelli" durum satırı — `STATUS: blocked — <neden>` (ayraç `—` `-` `:`
# serbest, neden isteğe bağlı). Büyük/küçük harf duyarsız; markdown süsü soyulmuş satıra uygulanır.
# Yalnız önek eşlenir (`match`, tek satır); neden `blocked_reason`'da kalan metinden kesilir —
# eski `…\s*(?:[—–:\-]+\s*)?(?P<reason>.*)$` kuyruğu örtüşen niceleyiciler taşıyordu (S8786).
_BLOCKED_STATUS_RE = re.compile(r"^STATUS:\s*BLOCKED\b", re.IGNORECASE)


class AnswerValidator:
    """HTTP 200 yanıtının gerçekten iş olup olmadığını denetler (sahte tamamlama koruması)."""

    # Bridge'in HTTP 200 + boş `answer` ile sahte tamamlama döndürmesini engellemek
    # için minimum kabul edilebilir cevap uzunluğu. Ajan gerçek iş yaptığında en
    # azından bir özet cümle (>= ~40 karakter) döner; bunun altı sessiz exit sayılır.
    MIN_ANSWER_LEN = 40
    # Gerçek bir iş özetinin içinde 'limit reached' geçme ihtimaline karşı yalnızca
    # kısa yanıtlar taranır: kota duyuruları tek-iki satırlık kısa metinlerdir.
    LIMIT_MESSAGE_MAX_LEN = 400

    @staticmethod
    def _last_line(answer: str) -> str:
        """Son boş olmayan satır, markdown süsü (`**…**`, `` `…` ``) soyulmuş."""
        for line in reversed(answer.splitlines()):
            stripped = line.strip().strip("*_`").strip()
            if stripped:
                return stripped
        return ""

    @classmethod
    def extract_status(cls, answer: str) -> str:
        """Son boş olmayan satırdaki STATUS sözleşmesi: "ok" | "failed" | "blocked" | "" (yok/uyumsuz).

        Model satırı `**STATUS: ok**` gibi markdown ile sarabildiği için baş/son
        süsleme karakterleri toleranslı soyulur. EXEC-ITEM-MODEL-1: `STATUS: blocked — <neden>`.
        """
        stripped = cls._last_line(answer)
        upper = stripped.upper()
        if upper == "STATUS: OK":
            return "ok"
        if upper == "STATUS: FAILED":
            return "failed"
        if _BLOCKED_STATUS_RE.match(stripped):
            return "blocked"
        return ""

    @classmethod
    def blocked_reason(cls, answer: str) -> str:
        """`STATUS: blocked — <neden>` satırının nedeni (yoksa / boşsa "")."""
        line = cls._last_line(answer)
        match = _BLOCKED_STATUS_RE.match(line)
        if not match:
            return ""
        # Önekten sonra: boşluk, isteğe bağlı ayraç dizisi (— – : -), boşluk, neden.
        rest = line[match.end():].lstrip().lstrip("—–:-")
        return rest.strip().strip("*_`").strip()

    @classmethod
    def looks_like_limit_message(cls, answer: str) -> bool:
        """EXEC-LIMIT-GUARD-1: yanıt iş özeti değil bilinen bir kota duyurusu mu?"""
        return len(answer) <= cls.LIMIT_MESSAGE_MAX_LEN and bool(LIMIT_MESSAGE_RE.search(answer))

    def validate(self, item_id: str, payload: dict) -> BridgeOutcome:
        answer = (payload.get("answer") or "").strip()
        cancelled = bool(payload.get("cancelled"))
        # EXEC-PROMPT-001: son satırdaki `STATUS: ok|failed` mekanik okunur; yoksa
        # uzunluk eşiği (geriye uyumluluk). Açık `STATUS: ok` varken kısa ama geçerli
        # bir özet eşiğe takılmaz.
        status = self.extract_status(answer)
        if status == "blocked" and not cancelled:
            # EXEC-ITEM-MODEL-1: ön koşul yok — başarısızlık değil, ayrı sonuç.
            reason = self.blocked_reason(answer) or "neden belirtilmedi"
            logger.warning("BacklogExecutor[%s]: madde engelli — %s", item_id, reason[:200])
            return BridgeOutcome.failed(FailureVerdict(FailureKind.BLOCKED, reason[:500]), payload)
        status_failed = status == "failed"
        status_ok = status == "ok"
        # EXEC-LIMIT-GUARD-1: STATUS: ok yokken yanıt bilinen bir kota duyurusuysa "done" sayma.
        limit_hit = not status_ok and self.looks_like_limit_message(answer)
        if cancelled or status_failed or limit_hit or (not status_ok and len(answer) < self.MIN_ANSWER_LEN):
            logger.error(
                "BacklogExecutor[%s]: Bridge boş/eksik yanıt, STATUS: failed veya kota/limit "
                "mesajı döndü (cancelled=%s, answer_len=%d, status_failed=%s, limit_hit=%s). "
                "Sahte tamamlama önlendi.",
                item_id, cancelled, len(answer), status_failed, limit_hit,
            )
            # AUDIT-004: kota/limit duyurusu koşu düzeyinde bir hatadır — sayaca yazılırsa
            # kota bitmiş bir koşuda sırayla tüm item'lar [!] kilidine düşer. Diğerleri
            # (STATUS: failed, boş/iptal yanıt) gerçek item hatasıdır.
            verdict = (
                FailureClassifier().classify_limit_message(answer[-300:])
                if limit_hit
                else FailureVerdict(
                    FailureKind.ITEM,
                    f"cancelled={cancelled} status_failed={status_failed} answer_len={len(answer)}",
                )
            )
            return BridgeOutcome.failed(verdict, payload)
        return BridgeOutcome(payload=payload, answer=answer, status_ok=status_ok)


def error_detail(response: object) -> str:
    """Bridge hata yanıtının `error` metni + CLI'nin son sözü (`cli_tail`, EXEC-LIMIT-DETECT-002).

    Kota dolunca CLI token harcamadan kısa bir limit iletisiyle çıkar; Bridge bunu
    `502 empty_cli_response` + `cli_tail` olarak döner. Neden (kota mı?) ve sıfırlanma
    saati bu metinden okunur. Yoksa / okunamazsa boş.
    """
    body = _json_body(response)
    parts = [body.get("error"), body.get("cli_tail")]
    return " · ".join(part for part in parts if isinstance(part, str) and part)


def _json_body(response: object) -> dict:
    try:
        body = response.json()  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 — gövde JSON değil
        return {}
    return body if isinstance(body, dict) else {}


class _BridgeClient:
    """İki taşımanın ortak HTTP + doğrulama iskeleti (Template Method)."""

    _endpoint = "/query"

    def __init__(self, settings: object, default_timeout: Callable[[], float]) -> None:
        self._settings = settings
        self._default_timeout = default_timeout
        self._validator = AnswerValidator()

    def _body(self, prompt: str, session_id: str, model: str, effort: str, thinking: bool, timeout_s: float) -> dict:
        raise NotImplementedError

    def _classify_error(self, response: object, detail: str) -> FailureVerdict:
        return FailureClassifier().classify_http_status(response.status_code, detail)  # type: ignore[attr-defined]

    # Bridge'in kök İÇİNDEKİ bir yolu reddetme nedenleri (400 → madde hatası). REQUIRED /
    # OUTSIDE bunlardan değildir: o yol koşu düzeyinde reddedilir (EXEC-BRIDGE-ROOTS-1 — hiçbir
    # motor aktif proje yedeğine düşmez).
    _REFUSED_INSIDE_ROOTS = frozenset({
        PathRejection.INVALID, PathRejection.NOT_FOUND, PathRejection.UNRESOLVABLE, PathRejection.NOT_DIRECTORY,
    })

    def _path_policy(self) -> BridgePathPolicy:
        return BridgePathPolicy.from_settings(self._settings)

    def _path_outcome(self, policy: BridgePathPolicy, check: PathCheck, project_path: str) -> BridgeOutcome | None:
        """Bridge dizini kabul etmeyecekse çağrıdan önce verilecek sonuç (yoksa None).

        EXEC-ENGINE-PATH-PARITY-1: izinli kök içindeki ama Bridge'in reddedeceği yol
        (`..`, yok, çözülemiyor, dizin değil) eskiden gönderilir, Bridge 400 dönerdi (madde hatası) —
        `..` ise Python'da çözülüp Bridge kuralının etrafından geçerdi. Şimdi aynı madde
        hatası HTTP'siz verilir; yol hiçbir zaman sessizce düşürülüp aktif projeye kaymaz.
        """
        if check.ok:
            return None
        if check.rejection in self._REFUSED_INSIDE_ROOTS and policy.allows(project_path):
            return BridgeOutcome.failed(FailureVerdict(
                FailureKind.ITEM, f"proje dizini Bridge kuralına uymuyor ({check.rejection.value}): {project_path}",
            ))
        # EXEC-BRIDGE-ROOTS-1: boş / kök dışı yol eskiden gönderilmezdi ve Bridge `/query`
        # active_context.json'daki aktif projeye düşüp maddeyi BAŞKA projenin klonunda koşardı.
        # Artık koşu hatası: kendiliğinden düzelmez (PROJECTS_DIRS'e kök eklenip servis yeniden başlatılmalı).
        return BridgeOutcome.failed(FailureVerdict(
            FailureKind.RUN,
            f"{self._engine_label()}: proje dizini Bridge izinli köklerinin dışında: {project_path or '(boş)'}; "
            f"kökler: {policy.describe_roots()} (PROJECTS_DIRS)",
            FailureCause.ENGINE_UNAVAILABLE,
        ))

    def _engine_label(self) -> str:
        return "claude-code"

    def _context_body(self, project_path: str) -> dict:
        """Gövdeye eklenecek bağlam bayrakları (EXEC-MINIMAL-CONTEXT-1); varsayılan yok."""
        return {}

    def _context_label(self, project_path: str) -> str:
        """Ölçüm kaydına yazılacak bayrak etiketi (EXEC-TOKEN-RECORD-1 `context_flags`)."""
        return ""

    def _annotate(self, outcome: BridgeOutcome, project_path: str) -> BridgeOutcome:
        label = self._context_label(project_path)
        if label and outcome.payload is not None:
            outcome.payload["context_flags"] = label
        return outcome

    async def call(
        self,
        item_id: str,
        prompt: str,
        *,
        session_id: str,
        project_path: str,
        model: str = "",
        effort: str = "",
        thinking: bool = False,
        timeout_s: float | None = None,
    ) -> BridgeOutcome:
        try:
            policy = self._path_policy()
            path_check = policy.check(project_path)
            early = self._path_outcome(policy, path_check, project_path)
            if early is not None:
                return early
            if timeout_s is None:
                timeout_s = self._default_timeout()
            settings = self._settings
            url = f"{settings.claude_bridge_url}{self._endpoint}"  # type: ignore[attr-defined]
            headers = {
                "X-Api-Key": settings.api_key.get_secret_value(),  # type: ignore[attr-defined]
                "Content-Type": "application/json",
            }
            body = self._body(prompt, session_id, model, effort, thinking, timeout_s)
            # EXEC-BRIDGE-ROOTS-1: buraya yalnız Bridge'in kabul edeceği yol gelir (yukarıdaki
            # erken sonuç) — `project_path` her çağrıda AÇIKÇA gider, aktif proje yedeği yok.
            body["project_path"] = path_check.path
            body.update(self._context_body(path_check.path))
            # +60s: Bridge'in kendi timeout_ms süresi dolup temiz bir hata dönmesine fırsat ver.
            async with httpx.AsyncClient(timeout=timeout_s + 60.0) as client:
                response = await client.post(url, json=body, headers=headers)

            if response.status_code != 200:
                # AUDIT-004: 401/5xx gibi altyapı kodları item'ın suçu değil.
                # EXEC-NET-RESILIENCE-1: Bridge hata metnini gövdede taşır; 5xx'in
                # nedeni (kota / kimlik / süre aşımı / ayırt edilemeyen) ondan okunur.
                detail = error_detail(response)
                verdict = self._classify_error(response, detail)
                logger.error(
                    "BacklogExecutor[%s]: Bridge %s — HTTP %d (%s hatası, neden=%s) %s",
                    item_id, self._endpoint, response.status_code, verdict.kind.value,
                    verdict.cause.value, detail[:200],
                )
                # EXEC-TOKEN-RECORD-1: hata gövdesi o ana kadarki ölçümü (usage / usage_stats)
                # taşıyabilir — başarısız deneme de token satırı yazsın diye yük olarak geçer.
                return self._annotate(BridgeOutcome.failed(verdict, _json_body(response) or None), path_check.path)

            # HTTP 200 yeterli değil: CLI exit 0 + boş cevapta da 200 döner.
            try:
                payload = response.json()
            except Exception as parse_err:  # noqa: BLE001
                logger.error("BacklogExecutor[%s]: JSON parse hatası: %s", item_id, parse_err)
                return BridgeOutcome.failed(FailureVerdict(FailureKind.ITEM, f"JSON parse: {parse_err}"))
            return self._annotate(self._validator.validate(item_id, payload), path_check.path)

        except Exception as exc:  # noqa: BLE001
            # AUDIT-004: Bridge'e hiç ulaşılamaması (ConnectError vb.) koşu hatasıdır;
            # onun dışındaki istisnalar item hatası sayılır.
            verdict = FailureClassifier().classify_exception(exc)
            logger.exception(
                "BacklogExecutor[%s]: Bridge %s için istisna (%s hatası) — %s",
                item_id, self._endpoint, verdict.kind.value, exc,
            )
            return BridgeOutcome.failed(verdict)


class ClaudeQueryEngine(_BridgeClient):
    """Claude Code — Bridge `/query` (varsayılan motor, bugünkü davranış)."""

    _endpoint = "/query"

    def __init__(
        self, settings: object, default_timeout: Callable[[], float],
        context_policy: ContextFlagsPolicy | None = None,
    ) -> None:
        super().__init__(settings, default_timeout)
        # EXEC-MINIMAL-CONTEXT-1: koşu politikası; verilmezse kapalı (bugünkü davranış).
        self._context = context_policy or ContextFlagsPolicy.disabled()

    def _context_body(self, project_path: str) -> dict:
        return self._context.flags_for(project_path).body()

    def _context_label(self, project_path: str) -> str:
        return self._context.flags_for(project_path).label()

    def _body(self, prompt: str, session_id: str, model: str, effort: str, thinking: bool, timeout_s: float) -> dict:
        body: dict = {
            "session_id": session_id,
            "message": prompt,
            "init_prompt": "",
            "silent": True,
            # PERF-INIT-1: Bridge'in 15KB'lık agentIntro init prompt'unu atla —
            # executor prompt'u zaten dosya bağlamını + kuralları kendi sağlıyor.
            "bare": True,
            # EXEC-TIMEOUT-2: Bridge'in global varsayılanı yerine executor'ın
            # ayarlı süresi (BACKLOG_ITEM_TIMEOUT_SECONDS) kullanılsın.
            "timeout_ms": int(timeout_s * 1000),
            # EXEC-BRIDGE-ROOTS-1: Bridge yol yoksa aktif projeye düşmesin, 400 dönsün.
            "require_project_path": True,
        }
        if model:
            body["model"] = model
        # Effort + thinking iki bağımsız ayar: thinking off iken Bridge'e effort gönderilmez.
        if effort and thinking:
            body["effort"] = effort
            body["thinking"] = True
        return body


class EngineErrorMapper:
    """Bridge `/engine/query` `engine_error` türü → `FailureVerdict` (kayıt tablosu, OCP)."""

    _CAUSES: dict[str, FailureCause] = {
        "quota": FailureCause.QUOTA,
        "auth": FailureCause.AUTH,
        # Ağ hatası geçicidir: bağlantı beklemesi (EXEC-NET-RESILIENCE-1) devreye girer.
        "network": FailureCause.BRIDGE_ERROR,
        "not_installed": FailureCause.ENGINE_UNAVAILABLE,
        "model_unavailable": FailureCause.ENGINE_UNAVAILABLE,
        "unknown_engine": FailureCause.ENGINE_UNAVAILABLE,
        "timeout": FailureCause.TIMEOUT,
    }

    _MESSAGES = {
        "quota": "backlog.engine_quota",
        "model_unavailable": "backlog.engine_model_unavailable",
    }

    def map(self, engine_id: str, kind: str, detail: str) -> FailureVerdict | None:
        cause = self._CAUSES.get(kind)
        if cause is None:
            return None
        reason = t(self._MESSAGES.get(kind, "backlog.engine_error"), engine=engine_id, kind=kind)
        return FailureVerdict(FailureKind.RUN, reason, cause, detail)


class CliBridgeEngine(_BridgeClient):
    """Claude dışı kodlama CLI'si — Bridge `/engine/query` (motor Bridge kaydından seçilir)."""

    _endpoint = "/engine/query"

    def __init__(self, engine_id: str, settings: object, default_timeout: Callable[[], float]) -> None:
        super().__init__(settings, default_timeout)
        self._engine_id = engine_id
        self._mapper = EngineErrorMapper()

    def _engine_label(self) -> str:
        return self._engine_id

    def _body(self, prompt: str, session_id: str, model: str, effort: str, thinking: bool, timeout_s: float) -> dict:
        body: dict = {
            "engine": self._engine_id,
            "session_id": session_id,
            "message": prompt,
            "timeout_ms": int(timeout_s * 1000),
        }
        if model:
            body["model"] = model
        if effort and thinking:
            body["effort"] = effort
        return body

    def _classify_error(self, response: object, detail: str) -> FailureVerdict:
        body = _json_body(response)
        kind = body.get("engine_error")
        if isinstance(kind, str):
            verdict = self._mapper.map(self._engine_id, kind, detail)
            if verdict is not None:
                return verdict
        if response.status_code == 404:  # type: ignore[attr-defined]
            # Eski Bridge (`/engine/query` yok): madde hatası değil, kurulum eksiği.
            return FailureVerdict(
                FailureKind.RUN, "Bridge /engine/query ucunu tanımıyor (Bridge güncel değil)",
                FailureCause.ENGINE_UNAVAILABLE, detail,
            )
        return super()._classify_error(response, detail)


class EngineFactory:
    """Motor tanımından çağrılabilir motor üretir — taşıma kaydı (OCP)."""

    def __init__(
        self, settings: object, default_timeout: Callable[[], float],
        context_policy: ContextFlagsPolicy | None = None,
    ) -> None:
        self._settings = settings
        self._default_timeout = default_timeout
        self._context_policy = context_policy
        self._builders: dict[str, Callable[[str], CodingEngine]] = {
            TRANSPORT_CLAUDE_QUERY: lambda _id: ClaudeQueryEngine(
                self._settings, self._default_timeout, self._context_policy,
            ),
            TRANSPORT_BRIDGE_CLI: lambda engine_id: CliBridgeEngine(engine_id, self._settings, self._default_timeout),
        }

    def create(self, engine_id: str, transport: str) -> CodingEngine:
        builder = self._builders.get(transport)
        if builder is None:
            raise ValueError(f"bilinmeyen motor taşıması: {transport!r} ({engine_id})")
        return builder(engine_id)
