"""Remote web client router paketi — REMOTE-2 / RWEB-REFAC-1.

Login sayfası + chat WebSocket kanalı sunar. `/remote/*` altındaki **tüm**
route'lara router seviyesinde önce `Depends(remote_rate_limit_guard)`
(REMOTE-7 — IP-bazlı rate limit + global circuit breaker + REMOTE-CF-3 ban
listesiyle koordineli brute-force koruması), sonra `Depends(cf_guard)`
uygulanır (REMOTE-CF-2) — Cloudflare Access üzerinden geçmeyen istekler
jenerik 403 alır. Ardından `Depends(public_gate_guard)` uygulanır
(REMOTE-CF-4) — kill-switch kapalıyken jenerik 503 alır; bu guard idle
sayacına DOKUNMAZ (SEC-SKILL-P16A-013 — dokunuş oturum doğrulamasından sonra,
`_shared._API_GUARDS` içindeki `public_gate_touch`). Kimlik doğrulama
(parola + TOTP + ban + session) `RemoteAuthGuard`'a devredilir (REMOTE-CF-3).

REMOTE-4: `/remote/ws` üzerinden gelen metinler WhatsApp/Telegram ile simetrik
şekilde GuardChain'den (dedup → blacklist → permission → rate_limit →
capability) geçirilip `_dispatcher.handle_common_message` üzerinden Bridge'e
yönlendirilir (bkz. `_chat._process_remote_message`). Yanıtın WS üzerinden
istemciye geri dönmesi (WebMessenger adapter) REMOTE-5 kapsamındadır.

REMOTE-6/RWEB-TERM-2/RWEB-TERM-3: `/remote/terminal/*` — kalıcı çoklu PTY
terminal REST+WS API'si (bkz. `_terminal.py`), sekmeli xterm.js frontend'ine
(`static/remote/app/js/views/terminal.js`) bağlanır. Aynı session-cookie
doğrulamasını kullanır. Oturum aç/kapa/attach ve stdin audit
`outputs/logs/remote_audit.log`'a yazılır (bkz. `features/pty_sessions.py`).

RWEB-REFAC-1: Bu paket, eskiden tek dosya olan `remote_client_router.py`
(551 satır) SRP gereği alt modüllere bölünerek oluşturuldu — davranış
değişikliği yoktur, guard zinciri/sırası ve tüm route path'leri birebir
korunur:
  `_shared`   — ortak guard listeleri + oturum-cookie sabiti
  `_pages`    — statik sayfa route'ları + gate_status
  `_auth`     — /remote/login (Telegram onay akışı)
  `_chat`     — /remote/ws + /remote/api/sessions* + model/thinking/effort
  `_terminal` — /remote/terminal WS kanalı
  `_media`    — GET /remote/api/media/{token} — bot→web medya indirme (RWEB-MEDIA-1)
  `_projects` — /remote/api/projects* + /remote/api/context — proje listesi/detay/servis
                aksiyonları + aktif bağlam rozeti (RWEB-PROJ-1)
  `_notifications` — /remote/api/notifications* + /remote/ws/notifications — Telegram
                bildirim aynası (zil + okunmamış sayaç + toast; RWEB-NOTIF-1)
  `_voice`    — GET /remote/api/voice/tts/{token} — Piper TTS ses teslimi (RVOICE-2)
  `_plans`    — /remote/api/plans* — iş planı listele/ekle/tamamla/sil
                (`features/plans.py` reuse; RWEB-PAGE-1)
  `_calendar` — /remote/api/calendar* — yaklaşan etkinlikler listele/ekle/sil
                (`features/calendar.py` reuse; RWEB-PAGE-2)
  `_schedules` — /remote/api/schedules* — zamanlanmış görev listele/oluştur/
                duraklat/devam/sil (`features/scheduler.py` reuse; RWEB-PAGE-3,
                oluşturma RWEB-PAR-2)
  `_history`  — /remote/api/history — son mesajlar (maskeli) + session özetleri
                (`features/history.py` reuse; RWEB-PAGE-4)
  `_command`  — POST /remote/api/command — merkezi komut köprüsü: kayıtlı
                `/komut`ları `_chat._process_remote_message` üzerinden
                tetikler, yanıt `/remote/ws`'e asenkron döner (RWEB-CMD-1)
  `_logs`     — /remote/api/logs* — `outputs/logs/*.log` dosya listesi +
                seçilen dosyanın son N satırı, seviye/metin filtresiyle
                (`/root-log`'tan daha detaylı web görünümü; RWEB-PAR-3)

`prefix="/remote"` her alt modülün kendi `APIRouter()`'ında tanımlanır
(burada değil): `login_page` gibi boş path'li ("") route'lar, FastAPI'nin
`include_router()` doğrulaması (`Prefix and path cannot be both empty`)
yüzünden prefix'siz bir üst router'a boş `prefix=` argümanıyla dahil
edilemiyor — alt router zaten kendi prefix'ini taşıdığı için bu kısıtlamaya
takılmıyor (nihai path'ler birebir aynı kalır).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from .._public_gate_guard import public_gate_guard
from . import _auth, _calendar, _chat, _command, _history, _logs, _media, _notifications, _pages, _plans, _projects, _schedules, _terminal, _voice

router = APIRouter(
    dependencies=[Depends(public_gate_guard)],
    # `public_gate_guard()` parametresiz olduğu için HTTP+WS route'larda ortak
    # kullanılabilir; `remote_rate_limit_guard`/`cf_guard` ise yalnızca `Request`
    # kabul ettiğinden WebSocket route'larda FastAPI bunları inject edemez
    # (TypeError — bkz. EXECUTORS_COMMENTS.md REMOTE-CF-4 notu). Bu yüzden o
    # ikisi router-level'da DEĞİL, her route'a transport'una uygun varyantla
    # (`*_ws` veya normal) ayrı ayrı eklenir (bkz. alt modüller, `_shared.py`).
)

router.include_router(_pages.router)
router.include_router(_auth.router)
router.include_router(_chat.router)
router.include_router(_command.router)
router.include_router(_terminal.router)
router.include_router(_media.router)
router.include_router(_projects.router)
router.include_router(_notifications.router)
router.include_router(_voice.router)
router.include_router(_plans.router)
router.include_router(_calendar.router)
router.include_router(_schedules.router)
router.include_router(_history.router)
router.include_router(_logs.router)

__all__ = ["router"]
