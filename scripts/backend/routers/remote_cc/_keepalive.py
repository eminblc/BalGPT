"""Gate keep-alive politikası — "hangi istek kapıyı açık tutar?" (RCC-KEEPALIVE-1).

**Sorun (2026-08-13 güvenlik incelemesi).** `remote_cc_gate_guard` idle
sayacını router seviyesinde, yani JWT doğrulamasından ÖNCE sıfırlıyordu.
Zincir `cf_guard → rate_limit → gate → (route) jwt` olduğu için, geçerli bir
Cloudflare Access service token'ı olan ama `client_secret`'i OLMAYAN bir
çağıran — her isteğinde 401 alsa bile — `/cc-on` ile açılmış kapıyı süresiz
açık tutabiliyordu: idle auto-close (`features/remote_cc/service.py`) hiç
tetiklenmiyordu. Kapının tek otomatik kapanma yolu buydu.

**Kural.** Idle sayacı YALNIZCA kimliği doğrulanmış aktivitede sıfırlanır:

  1. `remote_cc_jwt_guard` — Bearer JWT imza/exp/aud (+ MCP generation)
     doğrulaması geçtikten SONRA (`_jwt_guard.py`).
  2. `POST /auth/token` — `client_credentials` doğrulaması BAŞARILI olduğunda
     (`_auth.py`). Bu şart: `rcc` istemcisinin heartbeat/extend mekanizması
     kapıyı canlı tutmak için `/auth/token`'a ping atıyor (bkz.
     `docs/guides/remote-cc-api.md` §13) ve o çağrı henüz bir JWT taşımaz —
     buradan düşerse uzaktaki oturum, hiçbir hata görmeden, 60 dk sonra
     kapının altında kalır.

Başarısız `/auth/token` denemeleri (401/429) ve JWT'siz/geçersiz JWT'li
istekler kapıyı BESLEMEZ.

SRP: bu modül yalnızca politikayı taşır — `runtime_state`'in mekanizmasını
(`touch_remote_cc_gate_activity`) tek noktadan sarar ki iki çağıran arasında
kural çatallanmasın.
"""
from __future__ import annotations

from ...guards.runtime_state import touch_remote_cc_gate_activity


def touch_gate_on_authenticated_request() -> None:
    """Kimliği doğrulanmış bir `/remote-cc/*` isteğinden sonra idle sayacını sıfırlar.

    Kapı kapalıysa `runtime_state.touch_remote_cc_gate_activity()` zaten
    no-op'tur — çağıranların ayrıca kontrol etmesi gerekmez.
    """
    touch_remote_cc_gate_activity()


__all__ = ["touch_gate_on_authenticated_request"]
