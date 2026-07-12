"""Zaten banlı bir IP için tekrar bildirim gönderimini önler (REMOTE-NOTIF-DEDUP-1).

`_remote_rate_limit_guard.py:_check_rate_limit` zaten banlı bir IP için en
başta `banned_until > now` kontrolüyle erken çıkış yapıp bildirim yollamıyor
(bkz. o dosyadaki REMOTE-RL-1 notu). Ancak `honeypot_router.py` ve
`_cf_guard.py:_alert_bypass_attempt` aynı kontrolü yapmadan, IP zaten uzun
süreli banlıyken bile HER tekrar denemede owner'a ayrı Telegram bildirimi
gönderiyordu — kullanıcı "banlı olsam bile bildirimler geliyor" diye
bildirdi. Bu modül, o iki çağrı noktasının paylaştığı tek satırlık kontrolü
tekilleştirir (SRP — kod tekrarı yerine tek yerden import).
"""
from __future__ import annotations

import time


async def is_ip_already_banned(ip: str) -> bool:
    """IP şu anda aktif banlıysa True döner (yeni bildirim gönderilmemeli)."""
    from ..store.sqlite_store import remote_ban_get

    _count, banned_until = await remote_ban_get(ip)
    return banned_until > time.time()
