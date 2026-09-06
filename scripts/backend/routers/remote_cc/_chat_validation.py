"""`POST /remote-cc/chat` istek/yanıt sözleşmesi ve alan doğrulayıcıları (AUDIT-026).

`_chat.py`'den ayrıldı: bu modül yalnızca "istemcinin gönderdiği JSON geçerli
mi, yanıt hangi alanları taşır" sorusunu yanıtlar — Bridge çağrısı
(`_chat_bridge.py`), job yürütme (`_chat_job.py`) ve bildirim
(`_chat_notify.py`) buraya hiç sızmaz. Doğrulama hataları `ValueError` olarak
fırlatılır; FastAPI bunları 422'ye çevirir.
"""
from __future__ import annotations

import re

from pydantic import BaseModel, Field, field_validator

from ...features.remote_cc.process_stamp import server_started_at

_MAX_WAIT_SECONDS = 120.0
# AUDIT-012: `message` için üst sınır. Bridge gövde limiti 2 MB (server.js
# `BODY_LIMIT`); 1 M karakter UTF-8'de bunun altında kalır. Sınır aşılırsa
# istemci sessiz bir 413/`failed` job yerine açıklayıcı bir 422 alır.
_MAX_MESSAGE_CHARS = 1_000_000

# RCC-CHAT-MODEL-1: model/effort — `_tools.py::_validate_effort`/server.js'in
# `--model` regex'iyle aynı desen, bilinçli olarak kopyalanmış (bkz. o
# dosyanın "Effort whitelist" yorumu — route dosyaları arası paylaşılan util
# modülü yok). Bridge'e alias DEĞİL tam model ID'si gider: server.js yalnızca
# bu regex'i kontrol eder, alias çözümlemesi yapmaz (`resolve_model_alias`
# yalnızca 99-root'un kendi `/model` komutu + backlog_run tool'un
# `BacklogExecutorAgent._resolve_model`'ı gibi iç çağrı yollarında devreye
# girer) — bu yüzden burada da alias çözümlenmez, yalnızca format doğrulanır.
_VALID_EFFORT_VALUES = frozenset({"low", "medium", "high", "xhigh", "max"})
_MODEL_ID_RE = re.compile(r"^[a-zA-Z0-9_\-.]{1,64}$")


def _validate_effort(value: str | None) -> str | None:
    """Effort string'ini whitelist'e karşı doğrula; 'off'/boş → None."""
    if value is None:
        return None
    v = value.strip().lower()
    if not v or v == "off":
        return None
    if v not in _VALID_EFFORT_VALUES:
        raise ValueError(
            f"Geçersiz effort seviyesi: {value!r}. "
            f"Kabul edilenler: {sorted(_VALID_EFFORT_VALUES)} | off"
        )
    return v


def _validate_model(value: str | None) -> str | None:
    """Model ID'sini server.js'nin `--model` regex'ine karşı doğrula; boş → None."""
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    if not _MODEL_ID_RE.match(v):
        raise ValueError(
            f"Geçersiz model ID formatı: {value!r}. "
            "Yalnızca alfanumerik, '_', '-', '.' karakterleri — 1-64 karakter."
        )
    return v


class _ChatRequest(BaseModel):
    message: str
    # Bridge session_id `^[a-zA-Z0-9_\-]{1,64}$` dışını 400 ile reddeder
    # (server.js) — istemcinin serbestçe seçtiği conversation_id bu yüzden
    # baştan dar bir karakter setiyle sınırlanır (slugify yerine reddet).
    conversation_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,32}$")
    # RCC-CHAT-PROJECT-1: opsiyonel, per-call — `conversation_id` ile kalıcı
    # eşleme KURULMAZ, her çağrıda yeniden değerlendirilir. Varlığı `chat()`
    # içinde `project_get()` ile doğrulanır (yoksa 422); DB'deki proje ID
    # formatı `project_repo.py::_PROJECT_ID_RE` ile sınırlı olduğundan burada
    # ayrıca bir pattern zorunlu kılınmaz — `backlog_run` tool'unun
    # `BacklogRunParams.project_id`'siyle aynı yaklaşım (varlık kontrolü,
    # biçim kontrolü değil).
    project_id: str | None = None
    wait_seconds: float = Field(default=0.0, ge=0.0, le=_MAX_WAIT_SECONDS)
    # RCC-7: job done/failed olduğunda opsiyonel webhook bildirimi. Burada yalnızca
    # temel biçim (https:// öneki) doğrulanır — host allowlist gönderim anında
    # job_callback.py içinde kontrol edilir (bkz. o modülün docstring'i).
    callback_url: str | None = Field(default=None, max_length=2048)
    # RCC-CHAT-MODEL-1: opsiyonel model/effort/thinking override — `_tools.py`'nin
    # `BacklogRunParams`'ıyla aynı üç alan sözleşmesi. `model`/`effort` geçersizse
    # `field_validator`'ın attığı `ValueError` FastAPI tarafından 422'ye çevrilir
    # (önceden bu alanlar hiç yoktu, bilinmeyen JSON alanları Pydantic'in
    # varsayılan davranışıyla sessizce yutuluyordu).
    model: str | None = None
    effort: str | None = None
    thinking: bool = False

    @field_validator("message")
    @classmethod
    def _check_message(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("message boş olamaz")
        if len(v) > _MAX_MESSAGE_CHARS:
            raise ValueError(
                f"message çok uzun: {len(v)} karakter, üst sınır "
                f"{_MAX_MESSAGE_CHARS} karakter — istemci metni bölmeli ya da "
                "dosyayı `file_put` ile gönderip yolunu referans vermeli"
            )
        return v

    @field_validator("callback_url")
    @classmethod
    def _check_callback_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if not v.startswith("https://"):
            raise ValueError("callback_url https:// ile başlamalı")
        return v

    @field_validator("model")
    @classmethod
    def _check_model(cls, v: str | None) -> str | None:
        return _validate_model(v)

    @field_validator("effort", mode="before")
    @classmethod
    def _check_effort(cls, v):
        return _validate_effort(v)


class _ChatResponse(BaseModel):
    job_id: str
    conversation_id: str
    status: str
    answer: str | None = None
    needs_owner: bool = False
    needs_owner_reason: str | None = None
    error: str | None = None
    # AUDIT-015: `GET /jobs/{id}` ile aynı damga — `wait_seconds` dolduğu için
    # `queued` dönen bir `/chat` çağrısında istemci, poll'a başlarken
    # karşılaştıracağı ilk değeri buradan alır (bkz. `_jobs.py`).
    server_started_at: float = Field(default_factory=server_started_at)


__all__ = ["_ChatRequest", "_ChatResponse", "_MAX_MESSAGE_CHARS", "_MAX_WAIT_SECONDS"]
