"""Google Gemini REST API adaptörü (DIST-3).

Bağımlılıklar:
    - httpx (zaten requirements.txt'te mevcut)
    - config.settings.gemini_api_key   (GEMINI_API_KEY env değişkeni)
    - config.settings.gemini_model     (varsayılan: gemini-2.0-flash)

Endpoint:
    POST https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent

Mesaj dönüşümü (OpenAI → Gemini):
    system  → systemInstruction.parts[0].text
    user    → contents[role=user]
    assistant → contents[role=model]
"""
from __future__ import annotations

import asyncio
import logging

import httpx

from ...config import settings
from .result import CompletionResult

logger = logging.getLogger(__name__)

_MAX_RETRIES = 3
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}

_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

_MODEL_NAMES: dict[str, str] = {
    "gemini-2.0-flash": "Gemini 2.0 Flash",
    "gemini-2.5-flash-latest": "Gemini 2.5 Flash",
    "gemini-2.5-flash": "Gemini 2.5 Flash",
    "gemini-exp-1114": "Gemini Exp 1114",
}


class GeminiProvider:
    """Google Gemini generateContent API üzerinden LLM tamamlama sağlar."""

    def __init__(
        self,
        api_key: str | None = None,
        default_model: str | None = None,
        timeout: float = 60.0,
    ) -> None:
        self._api_key      = api_key or settings.gemini_api_key.get_secret_value()
        self._default_model = default_model or settings.gemini_model
        self._timeout      = timeout

    async def complete(
        self,
        messages: list[dict],
        model: str | None = None,
        max_tokens: int = 4096,
        cache_system: bool = False,  # noqa: ARG002 — Gemini implicit caching, no-op
    ) -> CompletionResult:
        """Gemini generateContent API'ye istek gönderir, CompletionResult döndürür.

        OpenAI uyumlu mesaj listesini Gemini formatına dönüştürür:
          - "system" role → systemInstruction
          - "user" / "assistant" → contents (role: user / model)
        cache_system parametresi LSP uyumluluğu için kabul edilir, yok sayılır.
        """
        if not self._api_key:
            raise RuntimeError(
                "Gemini API anahtarı tanımlı değil (GEMINI_API_KEY)"
            )

        resolved_model = model or self._default_model

        # Sistem mesajını ayır
        system_parts: list[str] = []
        contents: list[dict]    = []
        for msg in messages:
            role    = msg.get("role", "user")
            content = msg.get("content", "")
            if role == "system":
                system_parts.append(content)
            elif role == "assistant":
                contents.append({"role": "model", "parts": [{"text": content}]})
            else:
                contents.append({"role": "user", "parts": [{"text": content}]})

        payload: dict = {
            "contents": contents,
            "generationConfig": {
                "maxOutputTokens": max_tokens,
            },
        }
        if system_parts:
            payload["systemInstruction"] = {
                "parts": [{"text": "\n\n".join(system_parts)}]
            }

        url = f"{_API_BASE}/{resolved_model}:generateContent"
        headers = {"x-goog-api-key": self._api_key}

        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES):
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.post(url, json=payload, headers=headers)

                if resp.is_success:
                    # Önceki denemelerin hatası bu başarılı yanıtı geçersiz
                    # kılmamalı — bayat last_exc temizlenir (BUG-COR-2).
                    last_exc = None
                    break

                if resp.status_code not in _RETRYABLE_STATUS:
                    logger.error(
                        "GeminiProvider hata: status=%s body=%.200s",
                        resp.status_code,
                        resp.text,
                    )
                    resp.raise_for_status()

                logger.warning(
                    "GeminiProvider geçici hata (deneme %d/%d): status=%d",
                    attempt + 1, _MAX_RETRIES, resp.status_code,
                )
                if attempt < _MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** attempt)
                else:
                    resp.raise_for_status()

            except httpx.TimeoutException as exc:
                last_exc = exc
                logger.warning(
                    "GeminiProvider timeout (deneme %d/%d): %s",
                    attempt + 1, _MAX_RETRIES, exc,
                )
                if attempt < _MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** attempt)
                else:
                    raise
            except httpx.ConnectError as exc:
                last_exc = exc
                logger.warning(
                    "GeminiProvider bağlantı hatası (deneme %d/%d): %s",
                    attempt + 1, _MAX_RETRIES, exc,
                )
                if attempt < _MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** attempt)
                else:
                    raise

        if last_exc is not None:
            raise last_exc

        data = resp.json()
        try:
            text = data["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"Gemini yanıt parse hatası: {data}") from exc

        usage = data.get("usageMetadata", {})
        return CompletionResult(
            text=text,
            model_id=resolved_model,
            model_name=_MODEL_NAMES.get(resolved_model, resolved_model),
            backend="gemini",
            input_tokens=usage.get("promptTokenCount", 0),
            output_tokens=usage.get("candidatesTokenCount", 0),
        )
