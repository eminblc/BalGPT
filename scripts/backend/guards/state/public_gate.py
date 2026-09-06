"""Public gate (`/remote/*` kill-switch) durumu — AUDIT-024.

Eskiden `guards/runtime_state.py` içinde modül düzeyinde global'ler ve tek bir
paylaşılan `_state_lock` ile tutuluyordu; kapı state'i backlog sayacı, login
onayı ve remote-cc kapısıyla aynı kilidi paylaşıyordu. Artık kendi kilidine
sahip tek sorumluluklu bir sınıf (SRP): kapının açık/kapalı durumu, idle
sayacı, uzatma/uyarı bayrakları ve o kapıya bağlı aktif WebSocket kaydı.

Socket kaydı bilinçli olarak burada duruyor: kapı kapandığında (`/public-off`
ya da idle-timeout) tüm soketler force-disconnect edilir — iki state aynı
yaşam döngüsünün parçası.
"""
from __future__ import annotations

import threading
import time
from typing import Any

# REMOTE-CF-4/5: pencere uzunluğu, uyarı öncesi süre ve maksimum uzatma sayısı.
PUBLIC_GATE_IDLE_TIMEOUT_SECONDS = 3600   # 60 dk
PUBLIC_GATE_WARNING_LEAD_SECONDS = 300    # 5 dk
PUBLIC_GATE_MAX_EXTENDS = 3


class PublicGateState:
    """`/remote/*` kapısının çalışma zamanı durumu + aktif soket kaydı.

    REMOTE-CF-4: kapı varsayılan KAPALI. Yalnızca `/public-on` (Perm.OWNER_TOTP)
    açar; `/public-off` veya idle-timeout kapatır. DB'ye yazılan son durum
    yalnızca denetim amaçlıdır — restart sonrası GERİ YÜKLENMEZ.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open: bool = False
        self._last_activity: float = 0.0
        self._extend_count: int = 0
        self._warning_sent: bool = False
        # ws → kind ("chat" | "terminal" | "voice" | "notification") —
        # REMOTE-CF-6: WebMessenger yalnızca "chat" soketlerine chat payload'ı
        # push etmeli; terminal soketi kendi protokolünü bekler.
        self._sockets: dict[Any, str] = {}
        # RWEB-UI-1: ws → session_id ("web_<hex>"), yalnızca kind="chat" için
        # doldurulur; yanıt yalnızca ilgili sekmenin soketine iletilsin diye.
        self._socket_session_id: dict[Any, str] = {}

    # ── Kapı durumu ─────────────────────────────────────────────────────────
    def is_open(self) -> bool:
        with self._lock:
            return self._open

    def set_open(self, value: bool) -> None:
        """Kapı durumunu değiştirir; açılışta activity/uzatma/uyarı state'ini sıfırlar."""
        with self._lock:
            self._open = value
            self._last_activity = time.time() if value else 0.0
            self._extend_count = 0
            self._warning_sent = False

    def touch_activity(self) -> None:
        """Kapı açıkken her `/remote/*` isteğinde çağrılır — idle sayacını sıfırlar."""
        with self._lock:
            if self._open:
                self._last_activity = time.time()
                self._warning_sent = False

    def idle_seconds(self) -> float:
        """Kapı açıldığından/son aktiviteden bu yana geçen saniye; kapalıysa 0.0."""
        with self._lock:
            if not self._open:
                return 0.0
            return time.time() - self._last_activity

    def remaining_seconds(self) -> float:
        """Idle-timeout'a kalan saniye — TOUCH'TAN ÖNCE okunmalı (nötr banner için)."""
        with self._lock:
            if not self._open:
                return 0.0
            idle = time.time() - self._last_activity
            return max(0.0, PUBLIC_GATE_IDLE_TIMEOUT_SECONDS - idle)

    # ── Uyarı / uzatma ──────────────────────────────────────────────────────
    def is_warning_sent(self) -> bool:
        with self._lock:
            return self._warning_sent

    def mark_warning_sent(self) -> None:
        with self._lock:
            self._warning_sent = True

    def extend_count(self) -> int:
        with self._lock:
            return self._extend_count

    def extend(self) -> bool:
        """`/public-extend` — kapı açıksa ve limit dolmadıysa idle sayacını sıfırlar.

        Returns:
            True → uzatma uygulandı. False → kapı kapalı ya da
            PUBLIC_GATE_MAX_EXTENDS limitine ulaşıldı (yeniden `/public-on` gerekir).
        """
        with self._lock:
            if not self._open:
                return False
            if self._extend_count >= PUBLIC_GATE_MAX_EXTENDS:
                return False
            self._extend_count += 1
            self._last_activity = time.time()
            self._warning_sent = False
            return True

    # ── Aktif soket kaydı ───────────────────────────────────────────────────
    def register_socket(self, ws: Any, kind: str, session_id: str | None = None) -> None:
        """Aktif bir `/remote/ws`|`/remote/terminal` bağlantısını kayda al."""
        with self._lock:
            self._sockets[ws] = kind
            if session_id is not None:
                self._socket_session_id[ws] = session_id

    def unregister_socket(self, ws: Any) -> None:
        """Bağlantı kendiliğinden kapandığında kayıttan çıkar."""
        with self._lock:
            self._sockets.pop(ws, None)
            self._socket_session_id.pop(ws, None)

    def pop_sockets(self) -> list[Any]:
        """Tüm aktif bağlantıları döndürüp kaydı temizler (force-disconnect akışı)."""
        with self._lock:
            sockets = list(self._sockets.keys())
            self._sockets.clear()
            return sockets

    def pop_sockets_by_kind(self, kind: str) -> list[Any]:
        """Yalnızca belirtilen `kind`'a ait bağlantıları döndürüp kayıttan çıkarır."""
        with self._lock:
            matching = [ws for ws, k in self._sockets.items() if k == kind]
            for ws in matching:
                del self._sockets[ws]
            return matching

    def get_sockets(self, kind: str) -> list[Any]:
        """Belirtilen `kind` için aktif bağlantıların SALT-OKUNUR kopyası."""
        with self._lock:
            return [ws for ws, k in self._sockets.items() if k == kind]

    def get_chat_sockets_for_session(self, session_id: str) -> list[Any]:
        """RWEB-UI-1: yalnızca verilen `session_id`'ye kayıtlı "chat" soketleri."""
        with self._lock:
            return [
                ws for ws, k in self._sockets.items()
                if k == "chat" and self._socket_session_id.get(ws) == session_id
            ]


public_gate_state = PublicGateState()
