"""`/remote-cc/*` router paketi — RCC-2.

Uzak Claude Code makinesinin 99-root'a HTTP üzerinden konuştuğu yüzey
(bkz. `research/remote-cc-api_2026-08-10.md`). `routers/remote/` ile aynı
SRP paket deseni; `features/_registry.py`'nin `remote_cc` manifest girdisi
bu paketi yalnızca `settings.remote_cc_enabled` iken `/remote-cc` prefix'iyle
mount eder (main.py'ye dokunulmaz).

Guard zinciri — TÜM route'lara router seviyesinde uygulanır:
  1. `cf_guard`             — Cloudflare Access (CF-Ray + ham peer + CF Access JWT)
  2. `remote_cc_gate_guard` — kill-switch (`/cc-on`/`/cc-off`, varsayılan kapalı
                              + idle auto-close, bkz. `features/remote_cc/service.py`)

`remote_cc_jwt_guard` (`_jwt_guard.py`) BİLEREK router seviyesinde DEĞİL —
JWT üreten `/auth/token` route'u henüz sahip olmadığı bir JWT'ye tabi olamaz.
Korumalı route'lar (RCC-3/5: chat/jobs) kendi route tanımlarında
`Depends(remote_cc_jwt_guard)` ekler — bu dosya değişmeden (OCP). `_jobs` ve
`_chat` bu deseni izler (RCC-3, RCC-5). `_tools.py`'nin (RCC-4) tool registry'sini
tüketen bir `/remote-cc/tools/{tool}` route'u henüz YOK — bkz. o dosyanın
docstring'i.

Alt modüller:
  _gate_guard — remote_cc_gate_guard (kill-switch dependency)
  _jwt_guard  — remote_cc_jwt_guard (Bearer JWT dependency, RCC-3/4/5 için hazır)
  _auth       — POST /auth/token (client_credentials → JWT)
  _jobs       — GET /jobs/{id} (+`?wait` long-poll), GET /jobs (RCC-3, `jobs:read` scope)
  _chat       — POST /chat (RCC-5, `chat` scope) — soru/görev → Bridge köprüsü

**KRİTİK — loopback muafiyeti YASAK:** `require_api_key_or_localhost` (veya
benzeri bir loopback bypass) bu route'larda ASLA kullanılmamalı — cloudflared
tüneli origin'e HER ZAMAN loopback'ten bağlanır, bu yüzden "loopback = güvenilir
localhost çağrısı" varsayımı burada YANLIŞTIR ve tüm dış-dünya trafiğini
kimliksiz bırakır. Zincir her zaman cf_guard + gate + (varsa) JWT olmalı.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from .._cf_guard import cf_guard
from . import _auth, _chat, _jobs
from ._gate_guard import remote_cc_gate_guard

router = APIRouter(dependencies=[Depends(cf_guard), Depends(remote_cc_gate_guard)])

router.include_router(_auth.router)
router.include_router(_jobs.router)
router.include_router(_chat.router)

__all__ = ["router"]
