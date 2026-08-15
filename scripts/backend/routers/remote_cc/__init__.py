"""`/remote-cc/*` router paketi — RCC-2.

Uzak Claude Code makinesinin 99-root'a HTTP üzerinden konuştuğu yüzey
(bkz. `research/remote-cc-api_2026-08-10.md`). `routers/remote/` ile aynı
SRP paket deseni; `features/_registry.py`'nin `remote_cc` manifest girdisi
bu paketi yalnızca `settings.remote_cc_enabled` iken `/remote-cc` prefix'iyle
mount eder (main.py'ye dokunulmaz).

Guard zinciri — TÜM route'lara router seviyesinde uygulanır:
  1. `cf_guard_remote_cc`       — Cloudflare Access (CF-Ray + ham peer + CF Access JWT);
                                  `_cf_guard.make_cf_guard("remote_cc_cf_aud")` ile üretilir
                                  (RCC-CF-AUD-1) — `/remote-cc/*` kendi Cloudflare Access
                                  Application'ını (`REMOTE_CC_CF_AUD`) kullanabilir; boşsa
                                  `/remote/*` ile aynı Application'ın AUD'una (`REMOTE_CF_AUD`)
                                  düşer
  2. `remote_cc_rate_limit_guard` — genel IP rate limiti (RCC-6, `_rate_limit_guard.py`);
                                  cf_guard'dan hemen sonra, gate kapalıyken bile sayılır
                                  (ucuz in-memory kontrol — kapalıyken hamlama da sınırlanır)
  3. `remote_cc_gate_guard`     — kill-switch (`/cc-on`/`/cc-off`, varsayılan kapalı
                                  + idle auto-close, bkz. `features/remote_cc/service.py`)

**Idle sayacı bu zincirde beslenmez (RCC-KEEPALIVE-1).** Kapının idle
auto-close sayacını yalnızca kimliği DOĞRULANMIŞ istekler sıfırlar:
`remote_cc_jwt_guard`'ın başarılı yolu + `POST /auth/token`'ın başarılı
client_credentials yolu. Politika tek dosyada: `_keepalive.py`.

`remote_cc_jwt_guard` (`_jwt_guard.py`) BİLEREK router seviyesinde DEĞİL —
JWT üreten `/auth/token` route'u henüz sahip olmadığı bir JWT'ye tabi olamaz.
Korumalı route'lar (RCC-3/5/9/10: chat/jobs/tools/mcp) kendi route tanımlarında
`Depends(remote_cc_jwt_guard)` ekler — bu dosya değişmeden (OCP). `_jobs`,
`_chat`, `_tools_dispatch` ve `_mcp` bu deseni izler (RCC-3, RCC-5, RCC-9, RCC-10).
`_tools.py`'nin (RCC-4) tool registry'sini tüketen `/remote-cc/tools/{tool}`
route'u `_tools_dispatch.py`'dedir (RCC-10) — scope kontrolü `registry.dispatch()`'ten
ÖNCE, route seviyesinde yapılır (bkz. o dosyanın docstring'i). Aynı registry
`/remote-cc/mcp`'de (RCC-9) MCP streamable HTTP olarak da sarmalanır —
`_mcp.py`, bkz. o dosyanın docstring'i.

TÜM route'lara düşen istekler (reddedilenler dahil) `_audit_middleware.py`nin
`RemoteCcAuditMiddleware`'i tarafından `outputs/logs/remote_cc.log`'a yazılır
(RCC-6) — bu middleware router seviyesinde DEĞİL, `main.py`'de global olarak
eklenir (yalnızca `/remote-cc` path prefix'i için çalışır) çünkü reddedilen
istekler bu router'ın route handler'larına hiç ulaşmaz; bkz. o dosyanın
docstring'i.

Alt modüller:
  _gate_guard       — remote_cc_gate_guard (kill-switch dependency)
  _rate_limit_guard — remote_cc_rate_limit_guard (genel) + remote_cc_token_rate_limit_guard (RCC-6)
  _jwt_guard        — remote_cc_jwt_guard (Bearer JWT dependency, RCC-3/4/5 için hazır)
  _keepalive        — gate idle sayacı keep-alive politikası (RCC-KEEPALIVE-1)
  _audit_state      — request.state üzerinden audit bağlamı stash'i (RCC-6)
  _auth             — POST /auth/token (client_credentials → JWT; RCC-6: sıkı rate limit +
                       3-başarısız-deneme kilidi + Telegram uyarısı)
  _jobs             — GET /jobs/{id} (+`?wait` long-poll), GET /jobs (RCC-3, `jobs:read` scope)
  _job_cancel       — POST /jobs/{id}/cancel (RCC-JOBCANCEL-1, `jobs:cancel` scope) — job_type'a
                       göre dallanır: chat → Bridge `/cancel`, backlog_run → cooperative flag.
                       İş mantığı `features/remote_cc/job_cancel.py`'de
  _chat             — POST /chat (RCC-5, `chat` scope) — soru/görev → Bridge köprüsü;
                       RCC-6: messages tablosuna tam kayıt + başlangıç/bitiş bildirimi
  _tools_dispatch   — POST /tools/{tool} (RCC-10) — `_tools.py` registry'sinin HTTP yüzeyi;
                       scope kontrolü dispatch'ten önce route seviyesinde
  _tools_diagnostics — RCC-DIAG-1: logs/log_files (scope `logs:read`) + health
                       (scope `health:read`) tool'ları (route YOK — aynı
                       `registry.register()` yan etkisi deseni). İş mantığı
                       `features/remote_cc/log_access.py` + `.../health.py`'de;
                       log çıktısı ZORUNLU olarak maskelenir (bkz. o modülün
                       docstring'indeki ölçülmüş sır sızıntısı bulguları)
  _tools_files      — RCC-FILES-1: file_put/file_get/file_list/file_roots tool'ları
                       (route YOK — yalnızca `registry.register()` yan etkisi için
                       import edilir; `_tools.py`'nin OCP deseni). İş mantığı
                       `features/remote_cc/file_transfer.py`'de
  _audit_log        — root_actions.log yazıcısı (git_push + file_put/file_get ortak, RCC-6)
  _mcp              — POST /mcp (RCC-9) — aynı `_tools.py` registry'sinin MCP streamable
                       HTTP yüzeyi (`claude mcp add --transport http`); hand-rolled
                       JSON-RPC 2.0, scope kontrolü aynen dispatch'ten önce

**KRİTİK — loopback muafiyeti YASAK:** `require_api_key_or_localhost` (veya
benzeri bir loopback bypass) bu route'larda ASLA kullanılmamalı — cloudflared
tüneli origin'e HER ZAMAN loopback'ten bağlanır, bu yüzden "loopback = güvenilir
localhost çağrısı" varsayımı burada YANLIŞTIR ve tüm dış-dünya trafiğini
kimliksiz bırakır. Zincir her zaman cf_guard + gate + (varsa) JWT olmalı.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from .._cf_guard import cf_guard_remote_cc
from . import _auth, _chat, _job_cancel, _jobs, _mcp, _tools_dispatch
from . import _tools_diagnostics  # noqa: F401 — import yan etkisi: tool'ları registry'ye kaydeder
from . import _tools_files  # noqa: F401 — import yan etkisi: tool'ları registry'ye kaydeder
from ._gate_guard import remote_cc_gate_guard
from ._rate_limit_guard import remote_cc_rate_limit_guard

router = APIRouter(
    dependencies=[
        Depends(cf_guard_remote_cc),
        Depends(remote_cc_rate_limit_guard),
        Depends(remote_cc_gate_guard),
    ]
)

router.include_router(_auth.router)
router.include_router(_jobs.router)
router.include_router(_job_cancel.router)
router.include_router(_chat.router)
router.include_router(_tools_dispatch.router)
router.include_router(_mcp.router)

__all__ = ["router"]
