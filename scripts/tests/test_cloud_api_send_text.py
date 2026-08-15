"""BUG-COR-3 — çok parçalı send_text'te retry, gönderilmiş parçaları tekrarlamaz.

`send_text` 4096 karakteri aşan metinleri parçalara bölüp sırayla gönderir.
Retry fonksiyonun tamamını sarmalasaydı, k. parçadaki geçici hata (429/503/
131056/bağlantı hatası) 1..k-1 parçalarını ikinci kez göndererek kullanıcıya
mükerrer mesaj düşürürdü. Retry artık parça bazında.
"""
import httpx
import pytest
import tenacity
from unittest.mock import AsyncMock, patch

from backend.constants import WA_MAX_LEN
from backend.whatsapp import cloud_api


_REQUEST = httpx.Request("POST", "https://graph.facebook.com/v20.0/1/messages")


def _ok(body: dict | None = None) -> httpx.Response:
    return httpx.Response(200, json=body or {"messages": [{"id": "wamid.ok"}]},
                          request=_REQUEST)


def _rate_limited() -> httpx.Response:
    """Meta'nın Business–Consumer çifti oran sınırı — retry edilebilir (H29)."""
    return httpx.Response(400, json={"error": {"code": 131056}}, request=_REQUEST)


def _sent_bodies(post_mock: AsyncMock) -> list[str]:
    return [c.kwargs["json"]["text"]["body"] for c in post_mock.await_args_list]


@pytest.fixture
def no_throttle():
    """1 sn'lik çıkış gecikmesini testte devre dışı bırak."""
    with patch.object(cloud_api, "_throttle", AsyncMock(return_value=None)):
        yield


async def test_retry_does_not_resend_earlier_parts(no_throttle):
    text = "A" * WA_MAX_LEN + "\n" + "B" * 100
    parts = cloud_api._split_text(text)
    assert len(parts) == 2, "test kurulumu: metin iki parçaya bölünmeli"

    post = AsyncMock(side_effect=[_ok(), _rate_limited(), _ok()])
    with patch.object(cloud_api, "_client", return_value=AsyncMock(post=post)), \
         patch.object(cloud_api._send_text_part.retry, "wait", tenacity.wait_none()):
        await cloud_api.send_text("905001234567", text)

    bodies = _sent_bodies(post)
    assert bodies == [parts[0], parts[1], parts[1]], (
        "ikinci parçanın retry'ı birinci parçayı tekrar göndermemeli"
    )
    assert bodies.count(parts[0]) == 1


async def test_retry_budget_is_per_part(no_throttle):
    """Parça bazlı retry tükendiğinde hata yükselir; önceki parça tekrarlanmaz."""
    text = "A" * WA_MAX_LEN + "\n" + "B" * 100
    parts = cloud_api._split_text(text)

    post = AsyncMock(side_effect=[_ok(), _rate_limited(), _rate_limited(), _rate_limited()])
    with patch.object(cloud_api, "_client", return_value=AsyncMock(post=post)), \
         patch.object(cloud_api._send_text_part.retry, "wait", tenacity.wait_none()):
        with pytest.raises(httpx.HTTPStatusError):
            await cloud_api.send_text("905001234567", text)

    assert _sent_bodies(post).count(parts[0]) == 1


async def test_single_part_message_returns_api_result(no_throttle):
    post = AsyncMock(return_value=_ok({"messages": [{"id": "wamid.single"}]}))
    with patch.object(cloud_api, "_client", return_value=AsyncMock(post=post)):
        result = await cloud_api.send_text("905001234567", "kısa mesaj")

    assert post.await_count == 1
    assert result == {"messages": [{"id": "wamid.single"}]}
