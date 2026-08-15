"""Messenger factory ve singleton davranışı testleri."""
import pytest
from unittest.mock import MagicMock, patch


@pytest.fixture(autouse=True)
def reset_messenger_singleton():
    """Her test öncesi singleton'ı sıfırla."""
    import backend.adapters.messenger.messenger_factory as mf
    mf._instance = None
    yield
    mf._instance = None


# ── get_messenger factory ─────────────────────────────────────────

def test_get_messenger_whatsapp():
    """RWEB-NOTIF-1: non-web yolda dönen instance `MirroringMessenger` ile sarılıdır;
    sarılan (`inner`) örnek beklenen concrete tipte olmalı."""
    mock_settings = MagicMock()
    mock_settings.messenger_type = "whatsapp"
    mock_settings.environment = "test"

    with patch("backend.adapters.messenger.messenger_factory.settings", mock_settings):
        from backend.adapters.messenger.messenger_factory import get_messenger
        from backend.adapters.messenger.mirroring_messenger import MirroringMessenger
        from backend.adapters.messenger.whatsapp_messenger import WhatsAppMessenger
        m = get_messenger()
    assert isinstance(m, MirroringMessenger)
    assert isinstance(m.inner, WhatsAppMessenger)


def test_get_messenger_telegram():
    mock_settings = MagicMock()
    mock_settings.messenger_type = "telegram"
    mock_settings.environment = "test"

    with patch("backend.adapters.messenger.messenger_factory.settings", mock_settings):
        from backend.adapters.messenger.messenger_factory import get_messenger
        from backend.adapters.messenger.mirroring_messenger import MirroringMessenger
        from backend.adapters.messenger.telegram_messenger import TelegramMessenger
        m = get_messenger()
    assert isinstance(m, MirroringMessenger)
    assert isinstance(m.inner, TelegramMessenger)


def test_get_messenger_cli():
    mock_settings = MagicMock()
    mock_settings.messenger_type = "cli"
    mock_settings.environment = "test"

    with patch("backend.adapters.messenger.messenger_factory.settings", mock_settings):
        from backend.adapters.messenger.messenger_factory import get_messenger
        from backend.adapters.messenger.mirroring_messenger import MirroringMessenger
        from backend.adapters.messenger.cli_messenger import CLIMessenger
        m = get_messenger()
    assert isinstance(m, MirroringMessenger)
    assert isinstance(m.inner, CLIMessenger)


def test_get_messenger_singleton():
    """İki kez çağrıldığında aynı örnek dönmeli."""
    mock_settings = MagicMock()
    mock_settings.messenger_type = "cli"
    mock_settings.environment = "test"

    with patch("backend.adapters.messenger.messenger_factory.settings", mock_settings):
        from backend.adapters.messenger.messenger_factory import get_messenger
        m1 = get_messenger()
        m2 = get_messenger()
    assert m1 is m2


def test_get_messenger_unknown_non_production_fallback():
    """Bilinmeyen type + non-production → WhatsApp fallback."""
    mock_settings = MagicMock()
    mock_settings.messenger_type = "unknown_platform"
    mock_settings.environment = "test"

    with patch("backend.adapters.messenger.messenger_factory.settings", mock_settings):
        from backend.adapters.messenger.messenger_factory import get_messenger
        from backend.adapters.messenger.whatsapp_messenger import WhatsAppMessenger
        m = get_messenger()
    assert isinstance(m.inner, WhatsAppMessenger)


def test_get_messenger_unknown_production_raises():
    """Bilinmeyen type + production → ValueError fırlatmalı."""
    mock_settings = MagicMock()
    mock_settings.messenger_type = "unknown_platform"
    mock_settings.environment = "production"

    with patch("backend.adapters.messenger.messenger_factory.settings", mock_settings):
        from backend.adapters.messenger.messenger_factory import get_messenger
        with pytest.raises(ValueError, match="unknown_platform"):
            get_messenger()


# ── register_messenger OCP extension ─────────────────────────────

def test_register_messenger_custom():
    from backend.adapters.messenger.messenger_factory import register_messenger, _MESSENGERS

    class _FakeMessenger:
        async def send_text(self, to, text): pass
        async def send_buttons(self, to, text, buttons): pass
        async def send_list(self, to, text, sections): pass

    register_messenger("fake_platform", _FakeMessenger)
    assert "fake_platform" in _MESSENGERS
    # Temizlik
    del _MESSENGERS["fake_platform"]


# ── CLIMessenger temel davranış ───────────────────────────────────

@pytest.mark.asyncio
async def test_cli_messenger_send_text_no_error():
    from backend.adapters.messenger.cli_messenger import CLIMessenger
    m = CLIMessenger()
    # Çıktıyı stdout'a yazmalı, exception fırlatmamalı
    await m.send_text("905001234567", "Merhaba")


@pytest.mark.asyncio
async def test_cli_messenger_send_buttons_no_error():
    from backend.adapters.messenger.cli_messenger import CLIMessenger
    m = CLIMessenger()
    await m.send_buttons("905001234567", "Seç", [{"id": "a", "title": "A"}])


@pytest.mark.asyncio
async def test_cli_messenger_send_list_no_error():
    from backend.adapters.messenger.cli_messenger import CLIMessenger
    m = CLIMessenger()
    await m.send_list("905001234567", "Liste", [{"title": "S1", "rows": []}])


@pytest.mark.asyncio
async def test_cli_messenger_send_image_no_error():
    from backend.adapters.messenger.cli_messenger import CLIMessenger
    m = CLIMessenger()
    await m.send_image("905001234567", "/tmp/test.png", caption="Ekran görüntüsü")


@pytest.mark.asyncio
async def test_cli_messenger_send_video_no_error():
    from backend.adapters.messenger.cli_messenger import CLIMessenger
    m = CLIMessenger()
    await m.send_video("905001234567", "/tmp/test.mp4", caption="Video")


@pytest.mark.asyncio
async def test_cli_messenger_send_document_no_error():
    from backend.adapters.messenger.cli_messenger import CLIMessenger
    m = CLIMessenger()
    await m.send_document("905001234567", "/tmp/test.pdf", filename="rapor.pdf", caption="PDF")


@pytest.mark.asyncio
async def test_cli_messenger_send_list_with_rows():
    """send_list, section row'larını hatasız işlemeli."""
    from backend.adapters.messenger.cli_messenger import CLIMessenger
    m = CLIMessenger()
    sections = [
        {
            "title": "Bölüm 1",
            "rows": [
                {"id": "r1", "title": "Satır 1", "description": "Açıklama"},
                {"id": "r2", "title": "Satır 2"},
            ],
        }
    ]
    await m.send_list("905001234567", "Başlık", sections)


def test_cli_messenger_supports_interactive_buttons():
    """CLIMessenger interaktif buton desteğini bildirmeli."""
    from backend.adapters.messenger.cli_messenger import CLIMessenger
    assert CLIMessenger.supports_interactive_buttons is True


def test_cli_messenger_supports_media():
    """CLIMessenger medya desteğini bildirmeli."""
    from backend.adapters.messenger.cli_messenger import CLIMessenger
    assert CLIMessenger.supports_media is True


# ── SEC-SCAN2-S2 — Concurrent singleton (get_messenger) ──────────

def test_get_messenger_concurrent_same_instance():
    """10 thread aynı anda get_messenger() çağırırsa hepsi aynı instance'ı döndürmeli (SEC-SCAN2-S2)."""
    import threading

    import backend.adapters.messenger.messenger_factory as mf
    mf._instance = None  # fixture autouse sıfırladı ama ek güvence

    mock_settings = MagicMock()
    mock_settings.messenger_type = "cli"
    mock_settings.environment = "test"

    results: list = []
    errors: list = []

    def _call():
        try:
            with patch("backend.adapters.messenger.messenger_factory.settings", mock_settings):
                from backend.adapters.messenger.messenger_factory import get_messenger
                results.append(get_messenger())
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_call) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"Thread'lerden hata geldi: {errors}"
    assert len(results) == 10, "Tüm thread'ler sonuç döndürmeli"
    # Hepsi aynı instance olmalı
    first = results[0]
    for instance in results[1:]:
        assert instance is first, "Singleton ihlali: farklı instance'lar döndü"


def test_get_messenger_singleton_reset_then_recreate():
    """_instance=None sonrası get_messenger() yeni instance oluşturmalı (SEC-SCAN2-S2)."""
    import backend.adapters.messenger.messenger_factory as mf

    mock_settings = MagicMock()
    mock_settings.messenger_type = "cli"
    mock_settings.environment = "test"

    with patch("backend.adapters.messenger.messenger_factory.settings", mock_settings):
        from backend.adapters.messenger.messenger_factory import get_messenger
        first = get_messenger()

    # Singleton sıfırla
    mf._instance = None

    with patch("backend.adapters.messenger.messenger_factory.settings", mock_settings):
        from backend.adapters.messenger.messenger_factory import get_messenger
        second = get_messenger()

    # Yeniden oluşturuldu — aynı tip ama farklı nesne olabilir
    from backend.adapters.messenger.cli_messenger import CLIMessenger
    assert isinstance(second.inner, CLIMessenger)


# ── RWEB-NOTIF-1 — web-origin mirror dedup ────────────────────────

@pytest.fixture(autouse=True)
def reset_web_messenger_singleton():
    """Her test öncesi/sonrası web messenger singleton'ını sıfırla (izolasyon)."""
    from backend.adapters.messenger.messenger_factory import reset_web_messenger
    reset_web_messenger()
    yield
    reset_web_messenger()


def test_get_messenger_during_active_web_session_returns_unwrapped_web_messenger():
    """Aktif web chat oturumu varken `get_messenger()` `get_web_messenger()`'ı
    döndürmeli — `MirroringMessenger` ile SARILMAMALI. Aksi halde web-origin
    yanıtlar hem web soketine hem de bildirim aynasına yazılır ve çift kayıt
    (mirror dedup ihlali) oluşur (bkz. `mirroring_messenger.py` docstring)."""
    from backend.adapters.messenger.messenger_factory import get_messenger, get_web_messenger
    from backend.adapters.messenger.mirroring_messenger import MirroringMessenger
    from backend.adapters.messenger.web_messenger import WebMessenger
    from backend.guards.runtime_state import web_channel_context

    with web_channel_context("web_" + "a" * 32):
        m = get_messenger()

    assert isinstance(m, WebMessenger)
    assert not isinstance(m, MirroringMessenger)
    assert m is get_web_messenger()


def test_get_messenger_outside_web_session_is_mirrored_and_distinct_from_web_messenger():
    """Web oturumu YOKKEN dönen instance `MirroringMessenger` ile sarılı olmalı ve
    web-only singleton'dan (`get_web_messenger()`) farklı bir nesne olmalı —
    böylece aynı mesaj iki kez (hem birincil kanal hem web) mirror'lanmaz."""
    mock_settings = MagicMock()
    mock_settings.messenger_type = "whatsapp"
    mock_settings.environment = "test"

    with patch("backend.adapters.messenger.messenger_factory.settings", mock_settings):
        from backend.adapters.messenger.messenger_factory import get_messenger, get_web_messenger
        from backend.adapters.messenger.mirroring_messenger import MirroringMessenger

        m = get_messenger()
        web_m = get_web_messenger()

    assert isinstance(m, MirroringMessenger)
    assert m is not web_m


@pytest.mark.asyncio
async def test_web_channel_context_does_not_leak_across_calls():
    """`web_channel_context` bloğu kapandıktan sonra `get_messenger()` normal
    (non-web) yola dönmeli — contextvar sızıntısı sonraki mesajları yanlış
    kanala yönlendirmemeli."""
    from backend.guards.runtime_state import get_active_web_session_id, web_channel_context

    assert get_active_web_session_id() is None
    with web_channel_context("web_" + "b" * 32):
        assert get_active_web_session_id() == "web_" + "b" * 32
    assert get_active_web_session_id() is None


# ── SEC-SCAN2-S3 — Concurrent singleton (get_media_downloader) ───

def test_get_media_downloader_concurrent_same_instance():
    """5 thread aynı anda get_media_downloader() çağırırsa hepsi aynı instance döndürmeli (SEC-SCAN2-S3)."""
    import threading

    import backend.adapters.media.media_factory as mf_media
    # Önce downloaders'ın kayıtlı olduğundan owner ol
    import backend.adapters.media  # noqa: F401 — register_downloader side-effects için
    mf_media._instance = None

    mock_settings = MagicMock()
    mock_settings.messenger_type = "whatsapp"

    results: list = []
    errors: list = []

    def _call():
        try:
            with patch("backend.config.settings", mock_settings):
                from backend.adapters.media.media_factory import get_media_downloader
                results.append(get_media_downloader())
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_call) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Cleanup
    mf_media._instance = None

    assert not errors, f"Thread'lerden hata geldi: {errors}"
    assert len(results) == 5, "Tüm thread'ler sonuç döndürmeli"
    first = results[0]
    for instance in results[1:]:
        assert instance is first, "MediaDownloader singleton ihlali: farklı instance'lar döndü"


def test_get_media_downloader_singleton_reset_then_recreate():
    """_instance=None sonrası get_media_downloader() yeni instance oluşturmalı (SEC-SCAN2-S3)."""
    import backend.adapters.media.media_factory as mf_media
    import backend.adapters.media  # noqa: F401 — register_downloader side-effects
    mf_media._instance = None

    mock_settings = MagicMock()
    mock_settings.messenger_type = "whatsapp"

    with patch("backend.config.settings", mock_settings):
        from backend.adapters.media.media_factory import get_media_downloader
        first = get_media_downloader()

    mf_media._instance = None

    with patch("backend.config.settings", mock_settings):
        second = get_media_downloader()

    from backend.adapters.media.whatsapp_downloader import WhatsAppMediaDownloader
    assert isinstance(second, WhatsAppMediaDownloader)

    # Cleanup
    mf_media._instance = None


# ── TG-DOC-MOJIBAKE-1 — UTF-8 BOM for text document previews ─────

def test_prepare_text_document_adds_bom_for_md(tmp_path):
    """Telegram önizlemesi BOM'suz UTF-8 .md dosyalarında mojibake gösterebiliyor;
    _prepare_text_document Telegram'a giden kopyaya BOM eklemeli, diski değiştirmemeli."""
    from backend.adapters.messenger.telegram_messenger import _prepare_text_document, _UTF8_BOM

    src = tmp_path / "BACKLOG.md"
    original = "# Başlık\n\n— Türkçe karakterler: ÖÇŞİĞÜ".encode("utf-8")
    src.write_bytes(original)

    payload = _prepare_text_document(str(src), "BACKLOG.md", None)

    assert payload is not None
    assert payload.startswith(_UTF8_BOM)
    assert payload == _UTF8_BOM + original
    # Diskteki orijinal dosyaya dokunulmamalı
    assert src.read_bytes() == original


def test_prepare_text_document_does_not_double_bom(tmp_path):
    """Dosyada zaten BOM varsa ikinci kez eklenmemeli."""
    from backend.adapters.messenger.telegram_messenger import _prepare_text_document, _UTF8_BOM

    src = tmp_path / "notes.txt"
    src.write_bytes(_UTF8_BOM + b"hello")

    payload = _prepare_text_document(str(src), "notes.txt", None)

    assert payload == _UTF8_BOM + b"hello"


def test_prepare_text_document_returns_none_for_binary(tmp_path):
    """Binary/ikili dosyalar (ör. pdf) için None dönmeli — doğrudan diskten stream edilir."""
    from backend.adapters.messenger.telegram_messenger import _prepare_text_document

    src = tmp_path / "rapor.pdf"
    src.write_bytes(b"%PDF-1.4 binary content")

    payload = _prepare_text_document(str(src), "rapor.pdf", "application/pdf")

    assert payload is None


@pytest.mark.asyncio
async def test_telegram_send_document_sends_bom_payload_for_md(tmp_path, monkeypatch):
    """send_document, .md dosyası gönderirken BOM eklenmiş bytes payload'ı kullanmalı."""
    import httpx

    from backend.adapters.messenger.telegram_messenger import TelegramMessenger, _UTF8_BOM

    src = tmp_path / "BACKLOG.md"
    original = "— madde".encode("utf-8")
    src.write_bytes(original)

    captured = {}

    class _FakeResponse:
        is_success = True
        status_code = 200
        text = "ok"

        def raise_for_status(self):
            return None

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, data=None, files=None, json=None, timeout=None):
            captured["files"] = files
            return _FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    mock_settings = MagicMock()
    mock_settings.telegram_bot_token.get_secret_value.return_value = "fake-token"
    with patch("backend.adapters.messenger.telegram_messenger.settings", mock_settings):
        m = TelegramMessenger()
        await m.send_document("12345", str(src), "BACKLOG.md", caption="")

    sent_filename, sent_payload, sent_mime = captured["files"]["document"]
    assert sent_filename == "BACKLOG.md"
    assert sent_payload == _UTF8_BOM + original
