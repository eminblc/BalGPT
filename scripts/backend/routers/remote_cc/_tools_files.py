"""RCC-FILES-1 — dosya aktarımı tool'ları (`file_put`, `file_get`, `file_list`, `file_roots`).

`_tools.py`'nin kendi docstring'inde tarif ettiği OCP deseninin ilk uygulaması:
yeni bir dosya + `from ._tools import registry` + `registry.register(...)` —
`_tools.py`'nin Protocol/Registry kısmına HİÇ dokunulmaz. Kayıt, paket
import'unda (`routers/remote_cc/__init__.py`) tetiklenir; böylece her iki taşıma
katmanı da (REST `POST /tools/{tool}` — `_tools_dispatch.py`; MCP `POST /mcp` —
`_mcp.py`) bu tool'ları otomatik görür, o iki dosya da değişmez.

Bu dosya **ince** bir katmandır: taşıma (base64 ⇄ bytes), boyut sınırı, hata
çevirisi (`RemoteCcFileError` → `RemoteCcToolError`), denetim izi ve owner
bildirimi. Tüm dosya sistemi güvenliği (kök hapsi, symlink, denylist)
`features/remote_cc/file_transfer.py` içindedir — bkz. o modülün docstring'i.

Neden ayrı bir `POST /remote-cc/files` endpoint'i DEĞİL de tool:
  - Scope kontrolü, rate limit, gate, CF Access ve `remote_cc.log` denetimi
    zaten tool yüzeyinde hazır — ayrı bir route hepsini yeniden kurardı.
  - Tool olarak yazıldığında uzak Claude Code MCP üzerinden **native tool
    çağrısı** yapabilir (`tools/list` şemayı otomatik keşfeder); ayrı bir REST
    endpoint MCP'de hiç görünmezdi.
  - Registry düz JSON dict ile çalışır (`registry.dispatch(tool_id, raw_params)`),
    bu yüzden içerik multipart değil **base64** taşınır. Multipart, registry'yi
    tamamen atlayıp yukarıdaki iki maddeyi de kaybetmek anlamına gelirdi.

Boyut: çağrı başına `REMOTE_CC_FILES_MAX_BYTES` (varsayılan 8 MiB, çözülmüş
bayt). Daha büyük dosyalar için parçalı taşıma sözleşmesi:
  gönderim → 1. parça `mode="overwrite"`, sonraki parçalar `mode="append"`;
  alım     → `offset` ilerleterek `eof: true` görene kadar `file_get`.
Base64 dizisinin uzunluğu çözülmeden ÖNCE kontrol edilir (dev bir gövdeyi
belleğe açmamak için).

Parametre modelleri `extra="forbid"` kullanır: istemci (`rcc`) desteklenmeyen
bir alan gönderdiğinde 422 alır. docs/guides/remote-cc-api.md §13/3 —
sessizce yutulan alan istemciyi kör bırakıyor.

Denetim (RCC-6): her `file_put`/`file_get` `root_actions.log`'a yazılır
(`_audit_log.py`, `git_push` ile aynı şema) — `remote_cc.log` middleware
kaydının üstüne. Telegram bildirimi gürültüyü sınırlamak için yalnızca
**dosya başına bir kez** gönderilir: yazımda ilk parça (`create`/`overwrite`),
okumada `offset=0`. Parçalı devam çağrıları sessizdir ama denetim izine yazılır.
"""
from __future__ import annotations

import base64
import binascii
import logging
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ...features.remote_cc.file_transfer import (
    BUILTIN_ROOT_NAME,
    RemoteCcFileError,
    get_remote_cc_file_service,
)
from ._audit_log import append_root_action_log
from ._tools import RemoteCcToolError, registry

logger = logging.getLogger(__name__)

_AUDIT_SESSION = "remote_cc"


def _max_bytes() -> int:
    """Çağrı başına çözülmüş bayt sınırı — her çağrıda okunur (env değişimi anında geçerli)."""
    from ...config import settings

    return max(1, settings.remote_cc_files_max_bytes)


def _to_tool_error(exc: RemoteCcFileError) -> RemoteCcToolError:
    """Feature katmanı hatasını tool katmanı hatasına çevirir (bağımlılık yönü korunur).

    Kod adları birebir taşınır — `_tools_dispatch.py` bunların hepsini genel
    400'e, `_mcp.py` `isError: true` sonucuna çevirir (ikisi de OCP: yeni bir
    hata kodu o dosyaları değiştirmez).
    """
    return RemoteCcToolError(exc.code, exc.message)


def _decode(content_b64: str) -> bytes:
    limit = _max_bytes()
    # 4 base64 karakteri = 3 bayt; padding'i saymadan üst sınır tahmini yeterli.
    approx_size = (len(content_b64) // 4) * 3
    if approx_size > limit:
        raise RemoteCcToolError(
            "too_large",
            f"İçerik çağrı sınırını aşıyor (~{approx_size} > {limit} bayt). "
            "Büyük dosyalar için mode='append' ile parçalı gönder.",
        )
    try:
        data = base64.b64decode(content_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RemoteCcToolError("invalid_base64", f"content_b64 çözümlenemedi: {exc}") from exc
    if len(data) > limit:
        raise RemoteCcToolError(
            "too_large", f"İçerik çağrı sınırını aşıyor ({len(data)} > {limit} bayt).",
        )
    return data


async def _notify_owner(key: str, **kwargs) -> None:
    """Tek satırlık owner bildirimi — `_tools.py::_notify_git_push` ile aynı desen."""
    from ...config import settings

    if not settings.remote_cc_notify_owner or not settings.owner_id:
        return
    try:
        from ...adapters.messenger.messenger_factory import get_messenger
        from ...i18n import t

        await get_messenger().send_text(
            settings.owner_id, t(key, settings.default_language, **kwargs),
        )
    except Exception:
        logger.debug("remote_cc files: bildirim gönderilemedi", exc_info=True)


# ══════════════════════════════════════════════════════════════════
# file_put — yerel → sunucu (base64 gövde, opsiyonel parçalı)
# ══════════════════════════════════════════════════════════════════


class FilePutParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path:        str = Field(min_length=1, max_length=1024)
    content_b64: str = Field(max_length=64 * 1024 * 1024)
    root:        str = Field(default=BUILTIN_ROOT_NAME, max_length=32)
    mode:        Literal["create", "overwrite", "append"] = "create"
    sha256:      str | None = Field(default=None, min_length=64, max_length=64)


class FilePutTool:
    """Uzak makineden gönderilen dosyayı adlandırılmış bir kök altına yazar."""

    tool_id        = "file_put"
    required_scope = "files:write"
    param_model    = FilePutParams

    async def execute(self, params: FilePutParams) -> dict:
        data = _decode(params.content_b64)
        try:
            result = await get_remote_cc_file_service().write(
                params.root, params.path, data, params.mode,
            )
        except RemoteCcFileError as exc:
            raise _to_tool_error(exc) from exc

        if params.sha256 and params.sha256.lower() != result.sha256:
            # Dosya diske yazıldı ama içerik istemcinin beklediği değil — istemci
            # yeniden göndersin diye açıkça hata döneriz (sessiz bozulma olmaz).
            raise RemoteCcToolError(
                "checksum_mismatch",
                f"Yazılan parçanın sha256'sı beklenenle eşleşmiyor "
                f"(beklenen={params.sha256.lower()}, yazılan={result.sha256}).",
            )

        append_root_action_log(
            _AUDIT_SESSION, self.tool_id,
            f"root={result.root} path={result.path} mode={result.mode}",
            f"bytes={result.bytes_written} total={result.total_size} sha256={result.sha256[:16]}",
        )
        if params.mode != "append":
            await _notify_owner(
                "remote_cc.file_put_notify",
                root=result.root, path=result.path, size=result.total_size,
            )
        return {
            "root":          result.root,
            "path":          result.path,
            "abs_path":      result.abs_path,
            "mode":          result.mode,
            "bytes_written": result.bytes_written,
            "total_size":    result.total_size,
            "sha256":        result.sha256,
        }


registry.register(FilePutTool())


# ══════════════════════════════════════════════════════════════════
# file_get — sunucu → yerel (offset ile parçalı okuma)
# ══════════════════════════════════════════════════════════════════


class FileGetParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path:      str = Field(min_length=1, max_length=1024)
    root:      str = Field(default=BUILTIN_ROOT_NAME, max_length=32)
    offset:    int = Field(default=0, ge=0)
    max_bytes: int = Field(default=0, ge=0)   # 0 → sunucu sınırı (REMOTE_CC_FILES_MAX_BYTES)


class FileGetTool:
    """Adlandırılmış bir kök altındaki dosyayı base64 olarak döndürür."""

    tool_id        = "file_get"
    required_scope = "files:read"
    param_model    = FileGetParams

    async def execute(self, params: FileGetParams) -> dict:
        limit = _max_bytes()
        chunk = min(params.max_bytes, limit) if params.max_bytes else limit
        try:
            result = await get_remote_cc_file_service().read(
                params.root, params.path, params.offset, chunk,
            )
        except RemoteCcFileError as exc:
            raise _to_tool_error(exc) from exc

        append_root_action_log(
            _AUDIT_SESSION, self.tool_id,
            f"root={result.root} path={result.path} offset={result.offset}",
            f"bytes={result.bytes_returned} total={result.total_size} eof={result.eof}",
        )
        if result.offset == 0:
            await _notify_owner(
                "remote_cc.file_get_notify",
                root=result.root, path=result.path, size=result.total_size,
            )
        return {
            "root":           result.root,
            "path":           result.path,
            "abs_path":       result.abs_path,
            "offset":         result.offset,
            "bytes_returned": result.bytes_returned,
            "total_size":     result.total_size,
            "eof":            result.eof,
            "content_b64":    base64.b64encode(result.data).decode("ascii"),
            "sha256_chunk":   result.sha256_chunk,
            "sha256_file":    result.sha256_file,
            "modified_at":    result.modified_at,
        }


registry.register(FileGetTool())


# ══════════════════════════════════════════════════════════════════
# file_list — kök altındaki dizini listele
# ══════════════════════════════════════════════════════════════════


class FileListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root:      str = Field(default=BUILTIN_ROOT_NAME, max_length=32)
    path:      str = Field(default="", max_length=1024)
    recursive: bool = False
    limit:     int = Field(default=200, ge=1, le=1000)


class FileListTool:
    """Adlandırılmış bir kök altındaki dizinin içeriğini listeler."""

    tool_id        = "file_list"
    required_scope = "files:read"
    param_model    = FileListParams

    async def execute(self, params: FileListParams) -> dict:
        try:
            return await get_remote_cc_file_service().list_dir(
                params.root, params.path, params.recursive, params.limit,
            )
        except RemoteCcFileError as exc:
            raise _to_tool_error(exc) from exc


registry.register(FileListTool())


# ══════════════════════════════════════════════════════════════════
# file_roots — keşif: hangi kökler var, sınır ne
# ══════════════════════════════════════════════════════════════════


class FileRootsParams(BaseModel):
    """Parametre almaz — istemcinin kök adlarını/sınırı keşfetmesi için."""

    model_config = ConfigDict(extra="forbid")


class FileRootsTool:
    """Dosya aktarımına açık kökleri ve çağrı başına boyut sınırını döndürür."""

    tool_id        = "file_roots"
    required_scope = "files:read"
    param_model    = FileRootsParams

    async def execute(self, params: FileRootsParams) -> dict:
        return {
            "roots":              get_remote_cc_file_service().roots_info(),
            "max_bytes_per_call": _max_bytes(),
            "default_root":       BUILTIN_ROOT_NAME,
        }


registry.register(FileRootsTool())


__all__ = [
    "FileGetParams",
    "FileGetTool",
    "FileListParams",
    "FileListTool",
    "FilePutParams",
    "FilePutTool",
    "FileRootsParams",
    "FileRootsTool",
]
