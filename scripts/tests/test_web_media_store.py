"""`adapters/messenger/web_media_store.py::WebMediaStore` TTL testleri — RWEB-SEC-1.

Bot→web medya token'ı (`GET /remote/api/media/{token}`, `_media.py`) süresi
geçmiş veya bilinmeyen token'lar için jenerik 404 döndürmeli — bu davranış
`resolve()`'un TTL süpürmesine dayanır. Ham dosya yolu asla token dışında
istemciye çıkmamalı.
"""
from __future__ import annotations

import time

from backend.adapters.messenger.web_media_store import WebMediaStore


def test_register_returns_token_and_resolve_returns_path_and_filename():
    store = WebMediaStore(ttl_seconds=60)
    token = store.register("/tmp/foo/bar.png", filename="bar.png")

    resolved = store.resolve(token)
    assert resolved == ("/tmp/foo/bar.png", "bar.png")


def test_register_without_filename_uses_path_basename():
    store = WebMediaStore(ttl_seconds=60)
    token = store.register("/tmp/foo/report.pdf")

    _, filename = store.resolve(token)
    assert filename == "report.pdf"


def test_resolve_unknown_token_returns_none():
    store = WebMediaStore(ttl_seconds=60)
    assert store.resolve("nonexistent-token") is None


def test_token_expires_after_ttl():
    store = WebMediaStore(ttl_seconds=0.05)
    token = store.register("/tmp/foo/bar.png")

    assert store.resolve(token) is not None
    time.sleep(0.15)
    assert store.resolve(token) is None


def test_resolved_expired_token_is_removed_from_store():
    """Süresi geçmiş token bir kez resolve edildikten sonra dahili kayıttan silinmeli."""
    store = WebMediaStore(ttl_seconds=0.05)
    token = store.register("/tmp/foo/bar.png")
    time.sleep(0.15)

    assert store.resolve(token) is None
    assert token not in store._entries  # noqa: SLF001 — dahili temizliği doğrula


def test_sweep_removes_expired_entries_on_next_register():
    """`register()` her çağrıda süresi geçmiş kayıtları süpürür (bellek sızıntısı önleme)."""
    store = WebMediaStore(ttl_seconds=0.05)
    old_token = store.register("/tmp/old.png")
    time.sleep(0.15)

    new_token = store.register("/tmp/new.png")

    assert old_token not in store._entries  # noqa: SLF001
    assert new_token in store._entries  # noqa: SLF001
    assert store.resolve(new_token) is not None


def test_each_register_call_returns_unique_token():
    store = WebMediaStore(ttl_seconds=60)
    token1 = store.register("/tmp/a.png")
    token2 = store.register("/tmp/b.png")
    assert token1 != token2


def test_get_web_media_store_is_singleton_and_reset_works():
    from backend.adapters.messenger.web_media_store import (
        get_web_media_store, reset_web_media_store,
    )

    reset_web_media_store()
    first = get_web_media_store()
    second = get_web_media_store()
    assert first is second

    reset_web_media_store()
    third = get_web_media_store()
    assert third is not first
    reset_web_media_store()
