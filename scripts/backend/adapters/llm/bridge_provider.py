"""Bridge LLM adaptörü — scan/batch görevleri için Claude Code Bridge üzerinden LLM çağrısı.

Her çağrı benzersiz session_id ile gönderilir; conversation history sıfırlanır.
Bu sayede API key gerektirmez — Bridge'in kendi key'ini kullanır.
"""
from __future__ import annotations

import logging
import uuid

import httpx

from ...config import settings
from ...constants import BRIDGE_PERM_MODE_RESTRICTED
from . import AbstractLLMProvider
from .model_catalog import supports_xhigh_effort
from .result import CompletionResult

logger = logging.getLogger(__name__)

# BUG-BR-7: Bu httpx timeout'u Bridge'in CLI timeout'undan (CLAUDE_CODE_TIMEOUT_MS,
# varsayılan 7200s — TIMEOUT-BUMP-2) KISA olmamalı. Kısa olursa 10 dk'yı aşan
# scan/review batch'lerinde Python tarafı vazgeçip bağlantıyı kapatır, Claude Code
# CLI ise arkada orphan olarak çalışmaya devam eder (sonucu kimse toplamaz).
# Sabit değer yerine _bridge_client.py ile aynı `bridge_client_timeout` ayarı
# kullanılır; okuma çağrı anında yapılır ki .env override'ı geçerli olsun.
# connect/write/pool bilinçli olarak kısa tutulur — Bridge ayaktaysa localhost'ta
# anında bağlanır, ölüyse 2 saat asılı kalmak yerine hızlı hata döner.
def _bridge_timeout() -> httpx.Timeout:
    return httpx.Timeout(
        connect=10.0,
        read=float(settings.bridge_client_timeout),
        write=30.0,
        pool=5.0,
    )


class BridgeLLMProvider:
    """Claude Code Bridge üzerinden LLM tamamlama sağlar.

    DIP: settings üzerinden bridge URL ve api_key okur.
    Her complete() çağrısı bağımsız session_id ile gönderilir —
    sohbet geçmişi birikimi olmaz.

    `default_model` constructor parametresi `get_scan_llm()` ve `get_llm()`
    fabrikası tarafından set edilir; complete() çağrısında ayrı model
    belirtilmezse bu değer Bridge'in /query endpoint'ine `model` alanı olarak
    iletilir (Bridge bunu CLI'ye `--model <id>` bayrağıyla aktarır).
    """

    # /effort komutuyla aynı whitelist — Bridge server.js de aynı set'i kabul ediyor.
    _VALID_EFFORTS: frozenset[str] = frozenset({"low", "medium", "high", "xhigh", "max"})
    # Claude Code CLI `--effort` flag'i model bazlı gate'lenir. Bundle'lı CLI
    # 2.1.101 kaynağındaki karar zinciri (EXEC-EFFORT-FABLE-1 analizi, 2026-07-10):
    #   1) opus-4-6 / sonnet-4-6 → effort uygulanır
    #   2) ID'sinde haiku/sonnet/opus geçen DİĞER modeller → sessizce yok sayılır
    #   3) hiçbirine uymayan first-party modeller (Fable 5, Mythos 5) → effort uygulanır
    # Fable 5 canlı testle doğrulandı (`--model claude-fable-5 --effort max` → OK).
    # Opus 4.7/4.8 Haziran 2026 docs gereği whitelist'te kalır.
    #
    # EXEC-EFFORT-XHIGH-1 (2026-09-02, CLI 2.1.258): Sonnet 5 ARTIK whitelist'te.
    # Eski not "Sonnet 5 CLI yolunda sessizce düşer" diyordu; bu artık YANLIŞ —
    # 2.1.258 kataloğunda claude-sonnet-5 capabilities'i ["effort","max_effort",
    # "xhigh_effort",...] taşıyor ve canlı `--model claude-sonnet-5 --effort xhigh`
    # çağrısında uygulanan seviye ($CLAUDE_EFFORT) "xhigh" döndü.
    # Mythos 5/5.1 ise tersine: katalogda effort taşıyor ama bu hesapta model
    # erişilebilir değil, bu yüzden bilinçli olarak dışarıda.
    #
    # EXEC-EFFORT-OPUS5-1 (2026-07-31): CLI artık cli.js kaynağı değil, derlenmiş
    # bin/claude.exe native binary (CLI-BINPKG-1) — kaynak analizi bu sefer binary
    # string dump'ı üzerinden yapıldı (`strings`/`grep -aoP` ile model kataloğu
    # object'i çıkarıldı). CLI 2.1.220 binary'sindeki gömülü model kataloğunda
    # `claude-opus-5` capabilities=["effort","max_effort","xhigh_effort",
    # "adaptive_thinking", ...] taşıyor — opus-4-8/fable-5 ile aynı desen, ID'de
    # "opus-5" geçtiği için `sonnet-5`/`mythos-5` yok-sayma dalına düşmüyor.
    # Canlı `--model claude-opus-5 --effort max --permission-mode plan` çağrısı da
    # hatasız döndü. Bu yüzden opus-5 fable-5 ile aynı şekilde whitelist'te.
    @staticmethod
    def _supports_cli_effort(model_id: str) -> bool:
        m = (model_id or "").lower()
        if "haiku" in m:
            return False
        # Mythos 5 / 5.1 katalogda effort tasir ama bu hesapta erisilebilir degil
        # (canli cagri "may not exist or you may not have access" ile 1 donuyor).
        if "mythos" in m:
            return False
        if any(k in m for k in ("sonnet-5", "opus-5", "fable-5")):
            return True
        return any(k in m for k in ("sonnet-4-6", "opus-4-6", "opus-4-7", "opus-4-8"))

    def __init__(
        self,
        default_model: str | None = None,
        default_effort: str | None = None,
        default_thinking: bool = False,
    ) -> None:
        self._default_model = default_model
        self._default_effort = (
            default_effort if default_effort in self._VALID_EFFORTS else None
        )
        self._default_thinking = bool(default_thinking)

    async def complete(
        self,
        messages: list[dict],
        model: str | None = None,
        max_tokens: int = 4096,
        effort: str | None = None,
        thinking: bool | None = None,
        cache_system: bool = False,  # noqa: ARG002 — Bridge cache'i kendi yönetir, no-op kabul edilir
    ) -> CompletionResult:
        """Bridge /query endpoint'ine gönderir, text yanıtını döndürür.

        messages listesindeki tüm user/assistant içerikleri birleştirilerek
        Bridge'e tek bir message olarak iletilir.

        cache_system: Claude Code CLI prompt caching'i otomatik uyguladığı için
        bu parametre Bridge tarafında yok sayılır (LSP uyumluluğu).
        """
        parts: list[str] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role == "system":
                parts.insert(0, content)
            else:
                parts.append(content)
        prompt = "\n\n".join(p for p in parts if p)

        session_id = f"scan_chunk_{uuid.uuid4().hex[:12]}"
        bridge_url = settings.claude_bridge_url.rstrip("/")
        api_key = settings.api_key.get_secret_value()

        # Model önceliği: complete(model=...) > self._default_model
        # Bridge server.js /query body'sinden `model` okur ve CLI'ye
        # --model <id> bayrağıyla iletir. Boş string Bridge'i CLI default'una
        # düşürür.
        effective_model = (model or self._default_model or "").strip()

        payload = {
            "session_id":  session_id,
            "message":     prompt,
            "init_prompt": "",
            "silent":      True,
            # PERF-INIT-1: Bridge'in 15KB'lık agentIntro+coreFiles+KESİN YASAKLAR init
            # prompt'unu atla — scan/review prompt'unu zaten kendi kuruyor.
            "bare":        True,
            # SEC-SKILL-P16A-030: taranan dosya içeriği güvenilmez; Bridge varsayılanı
            # bypassPermissions'a düşmesin diye salt-okunur kip açıkça istenir.
            "perm_mode":   BRIDGE_PERM_MODE_RESTRICTED,
        }
        if effective_model:
            payload["model"] = effective_model

        # Thinking + effort: model bazlı per-capability gate.
        # - Sonnet 4.6 / Opus 4.6 / Opus 4.7 / Opus 4.8 / Fable 5 / Opus 5: hem thinking
        #   hem effort flag'i çalışır (Fable 5: EXEC-EFFORT-FABLE-1; Opus 5:
        #   EXEC-EFFORT-OPUS5-1 — ikisi de canlı doğrulandı).
        # - Haiku 4.5: CLI `--effort` desteklemez; effort hiç gönderilmez.
        # - Sonnet 5 / Mythos 5: effort gönderilmez (CLI yolunda sessizce düşer).
        #   Thinking CLI'da `--effort` üzerinden kontrol edildiği için bu
        #   modellerde thinking payload'u da Bridge yolunda no-op.
        effective_thinking = thinking if thinking is not None else self._default_thinking
        effective_effort = effort if effort in self._VALID_EFFORTS else self._default_effort
        if effective_thinking and effective_effort and self._supports_cli_effort(effective_model):
            # EXEC-EFFORT-XHIGH-1: xhigh'i desteklemeyen modelde CLI seviyeyi
            # SESSIZCE 'high'a düşürüyor. Sessiz düşürme yerine burada açıkça
            # düşürüp logluyoruz — böylece gönderilen bayrak ile gerçekte
            # uygulanan seviye aynı olur.
            if effective_effort == "xhigh" and not supports_xhigh_effort(effective_model):
                logger.info(
                    "BridgeLLMProvider: %s xhigh desteklemiyor — effort 'high'a düşürüldü",
                    effective_model,
                )
                effective_effort = "high"
            payload["effort"] = effective_effort
            payload["thinking"] = True

        async with httpx.AsyncClient(timeout=_bridge_timeout()) as client:
            resp = await client.post(
                f"{bridge_url}/query",
                headers={"X-Api-Key": api_key},
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()

        answer: str = data.get("answer") or ""
        return CompletionResult(
            text=answer,
            model_id="bridge",
            model_name="Bridge (Claude Code CLI)",
            backend="bridge",
            input_tokens=0,
            output_tokens=0,
        )
