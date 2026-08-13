"""RCC-DIAG-1 — teşhis tool'ları (`logs`, `log_files`, `health`).

`_tools_files.py` ile aynı OCP uygulaması: yeni dosya + `from ._tools import
registry` + `registry.register(...)`. `_tools.py`'nin Protocol/Registry kısmına,
`_tools_dispatch.py`'ye (REST) ve `_mcp.py`'ye (MCP) HİÇ dokunulmaz — her iki
taşıma katmanı bu tool'ları otomatik görür.

Bu dosya **ince** bir katmandır: param şeması, hata çevirisi
(`RemoteCcLogError` → `RemoteCcToolError`) ve denetim izi. Tüm iş mantığı ve
—kritik olarak— tüm sır maskeleme `features/remote_cc/log_access.py` ile
`features/remote_cc/health.py` içindedir.

Neden `/root-log` yetmiyordu: o komut `root_actions.log`'un son 5 satırını
veriyor; hangi dosya, hangi seviye, hangi zaman aralığı seçilemiyor. Uzaktan
teşhis için (bir şey çöktü, neden?) yetersizdi.

──────────────────────────────────────────────────────────────────────
GÜVENLİK
──────────────────────────────────────────────────────────────────────
* **Yol yok, ad var.** `logs` tool'u dosyayı ADIYLA seçer; istemci dizesi yola
  hiç girmez (`LogFileRegistry.resolve` ad → `LOG_DIR / f"{name}.log"`).
  `../`, mutlak yol, symlink diye bir kavram bu yüzeyde yoktur.
* **Maskeleme kapatılamaz.** Parametresi yoktur. Gerekçe ölçüme dayanır —
  diskteki loglarda gerçek GitHub PAT'i, `POSTGRES_PASSWORD` ve
  `MINIO_ROOT_PASSWORD` değerleri bulundu; bkz. `log_access.py` modül
  docstring'i.
* **`grep` düz metindir, regex DEĞİL** (ReDoS yüzeyi yok) ve **maskelenmiş
  metin üzerinde** çalışır — aksi hâlde sır kehanetine dönüşürdü.
* **`health` sır döndürmez** ve gate/kilit durumları için yalnızca boolean +
  süre okur.

Ayrı scope'lar (`logs:read`, `health:read`): "ayakta mı?" yetkisini vermek,
"logları oku" yetkisini vermek zorunda bırakmasın diye. En küçük yetki ilkesi
— `REMOTE_CC_ALLOWED_SCOPES`'a yalnızca `health:read` yazmak geçerli ve
anlamlı bir kurulumdur.

Denetim (RCC-6): `logs` çağrıları `root_actions.log`'a yazılır (`git_push` /
`file_get` ile aynı şema) — hangi log, hangi süzgeç, kaç satır döndü. `health`
BİLEREK denetim izi yazmaz: salt-okunur, sırsız ve sık çağrılması beklenen bir
yoklamadır; her çağrıyı loglamak 59 MB'lık `root_actions.log`'u daha da
şişirir (aynı gerekçeyle owner'a Telegram bildirimi de gönderilmez —
`file_put`'un aksine burada haber verilecek bir yan etki yok).
"""
from __future__ import annotations

import logging

from pydantic import BaseModel, ConfigDict, Field

from ...features.remote_cc.health import get_health_service
from ...features.remote_cc.log_access import (
    MAX_LINES_LIMIT,
    RemoteCcLogError,
    get_remote_cc_log_service,
)
from ._audit_log import append_root_action_log
from ._tools import RemoteCcToolError, registry

logger = logging.getLogger(__name__)

_AUDIT_SESSION = "remote_cc"

LOGS_SCOPE = "logs:read"
HEALTH_SCOPE = "health:read"


def _to_tool_error(exc: RemoteCcLogError) -> RemoteCcToolError:
    """Feature katmanı hatasını tool katmanı hatasına çevirir (bağımlılık yönü korunur)."""
    return RemoteCcToolError(exc.code, exc.message)


# ══════════════════════════════════════════════════════════════════
# logs — allowlist'li log okuma (maskeli)
# ══════════════════════════════════════════════════════════════════


class LogsParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name:     str = Field(min_length=1, max_length=64)
    lines:    int = Field(default=100, ge=1, le=MAX_LINES_LIMIT)
    level:    str | None = Field(default=None, max_length=16)
    grep:     str | None = Field(default=None, max_length=200)
    since:    int | None = Field(default=None, ge=1, le=60 * 24 * 30)   # dakika, azami 30 gün
    rotation: int = Field(default=0, ge=0, le=10)


class LogsTool:
    """Allowlist'teki bir log dosyasının sonundan, maskelenmiş satırları döndürür."""

    tool_id        = "logs"
    required_scope = LOGS_SCOPE
    param_model    = LogsParams

    async def execute(self, params: LogsParams) -> dict:
        try:
            result = await get_remote_cc_log_service().read(
                params.name,
                lines=params.lines,
                level=params.level,
                grep=params.grep,
                since_minutes=params.since,
                rotation=params.rotation,
            )
        except RemoteCcLogError as exc:
            raise _to_tool_error(exc) from exc

        append_root_action_log(
            _AUDIT_SESSION, self.tool_id,
            f"log={params.name} rotation={params.rotation} lines={params.lines} "
            f"level={params.level or '-'} grep={'yes' if params.grep else 'no'} "
            f"since={params.since or '-'}",
            f"returned={result['returned']} redacted={result['redacted']}",
        )
        logger.info(
            "remote_cc logs: name=%s returned=%d redacted=%d",
            params.name, result["returned"], result["redacted"],
        )
        return result


registry.register(LogsTool())


# ══════════════════════════════════════════════════════════════════
# log_files — keşif: hangi loglar var, hangisi hassas
# ══════════════════════════════════════════════════════════════════


class LogFilesParams(BaseModel):
    """Parametre almaz — istemcinin geçerli log adlarını keşfetmesi için."""

    model_config = ConfigDict(extra="forbid")


class LogFilesTool:
    """Okunabilir log adlarını, boyutlarını ve son yazılma zamanlarını listeler.

    `file_roots`'un log dünyasındaki karşılığı: istemci ad tahmin etmek yerine
    tek çağrıyla allowlist'i öğrenir.
    """

    tool_id        = "log_files"
    required_scope = LOGS_SCOPE
    param_model    = LogFilesParams

    async def execute(self, params: LogFilesParams) -> dict:
        return get_remote_cc_log_service().catalog()


registry.register(LogFilesTool())


# ══════════════════════════════════════════════════════════════════
# health — tek çağrılık sistem sağlığı
# ══════════════════════════════════════════════════════════════════


class HealthParams(BaseModel):
    """Parametre almaz — tüm problar her zaman çalışır (tek çağrıda tam tablo)."""

    model_config = ConfigDict(extra="forbid")


class HealthTool:
    """Servisler, Bridge, hatalar, işler, kapılar ve disk — tek senkron çağrı."""

    tool_id        = "health"
    required_scope = HEALTH_SCOPE
    param_model    = HealthParams

    async def execute(self, params: HealthParams) -> dict:
        return await get_health_service().collect()


registry.register(HealthTool())


__all__ = [
    "HEALTH_SCOPE",
    "LOGS_SCOPE",
    "HealthParams",
    "HealthTool",
    "LogFilesParams",
    "LogFilesTool",
    "LogsParams",
    "LogsTool",
]
