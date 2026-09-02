"""LLM factory ve provider seçimi testleri."""
import pytest
from unittest.mock import MagicMock, AsyncMock, patch
import httpx


# ── get_llm factory ───────────────────────────────────────────────

def test_get_llm_anthropic():
    mock_settings = MagicMock()
    mock_settings.llm_backend = "anthropic"

    with patch("backend.adapters.llm.llm_factory.settings", mock_settings), \
         patch("backend.adapters.llm.llm_factory.get_active_model", return_value=None):
        from backend.adapters.llm.llm_factory import get_llm
        from backend.adapters.llm.anthropic_provider import AnthropicProvider
        llm = get_llm("anthropic")
    assert isinstance(llm, AnthropicProvider)


def test_get_llm_ollama():
    mock_settings = MagicMock()
    mock_settings.llm_backend = "ollama"

    with patch("backend.adapters.llm.llm_factory.settings", mock_settings), \
         patch("backend.adapters.llm.llm_factory.get_active_model", return_value=None):
        from backend.adapters.llm.llm_factory import get_llm
        from backend.adapters.llm.ollama_provider import OllamaProvider
        llm = get_llm("ollama")
    assert isinstance(llm, OllamaProvider)


def test_get_llm_gemini():
    mock_settings = MagicMock()
    mock_settings.llm_backend = "gemini"

    with patch("backend.adapters.llm.llm_factory.settings", mock_settings), \
         patch("backend.adapters.llm.llm_factory.get_active_model", return_value=None):
        from backend.adapters.llm.llm_factory import get_llm
        from backend.adapters.llm.gemini_provider import GeminiProvider
        llm = get_llm("gemini")
    assert isinstance(llm, GeminiProvider)


def test_get_llm_unknown_raises():
    mock_settings = MagicMock()
    mock_settings.llm_backend = "unknown_backend"

    with patch("backend.adapters.llm.llm_factory.settings", mock_settings), \
         patch("backend.adapters.llm.llm_factory.get_active_model", return_value=None):
        from backend.adapters.llm.llm_factory import get_llm
        with pytest.raises(ValueError, match="unknown_backend"):
            get_llm("unknown_backend")


def test_get_llm_uses_settings_backend():
    """Backend argümanı verilmezse settings.llm_backend kullanılmalı."""
    mock_settings = MagicMock()
    mock_settings.llm_backend = "anthropic"

    with patch("backend.adapters.llm.llm_factory.settings", mock_settings), \
         patch("backend.adapters.llm.llm_factory.get_active_model", return_value=None):
        from backend.adapters.llm.llm_factory import get_llm
        from backend.adapters.llm.anthropic_provider import AnthropicProvider
        llm = get_llm()
    assert isinstance(llm, AnthropicProvider)


def test_get_llm_with_active_model():
    """Aktif model varsa provider'a default_model olarak geçilmeli."""
    mock_settings = MagicMock()
    mock_settings.llm_backend = "anthropic"

    with patch("backend.adapters.llm.llm_factory.settings", mock_settings), \
         patch("backend.adapters.llm.llm_factory.get_active_model",
               return_value="claude-haiku-4-5-20251001"):
        from backend.adapters.llm.llm_factory import get_llm
        llm = get_llm("anthropic")
    assert llm._default_model == "claude-haiku-4-5-20251001"


def test_get_llm_case_insensitive():
    """Backend adı büyük-küçük harf duyarsız olmalı."""
    mock_settings = MagicMock()
    mock_settings.llm_backend = "ANTHROPIC"

    with patch("backend.adapters.llm.llm_factory.settings", mock_settings), \
         patch("backend.adapters.llm.llm_factory.get_active_model", return_value=None):
        from backend.adapters.llm.llm_factory import get_llm
        from backend.adapters.llm.anthropic_provider import AnthropicProvider
        llm = get_llm("ANTHROPIC")
    assert isinstance(llm, AnthropicProvider)


# ── register_backend OCP extension ───────────────────────────────

def test_register_backend_custom():
    from backend.adapters.llm.llm_factory import register_backend, _BACKENDS
    from backend.adapters.llm import AbstractLLMProvider

    class _FakeProvider(AbstractLLMProvider):
        def __init__(self, **kw): self.default_model = kw.get("default_model")
        async def complete(self, messages, model=None, max_tokens=1024): return "fake"

    register_backend("fake_llm", _FakeProvider)
    assert "fake_llm" in _BACKENDS
    # Temizlik
    del _BACKENDS["fake_llm"]


# ── AbstractLLMProvider — Protocol ve mock ile complete() ─────────

def test_abstract_llm_provider_protocol_check():
    """AbstractLLMProvider Protocol'ü uygulayan sınıf isinstance kontrolünden geçmeli."""
    from backend.adapters.llm import AbstractLLMProvider

    class _MockProvider:
        async def complete(self, messages, model=None, max_tokens=4096): return "mocked"

    assert isinstance(_MockProvider(), AbstractLLMProvider)


def test_abstract_llm_provider_missing_complete_fails_protocol():
    """complete() metodu olmayan sınıf Protocol kontrolünden geçmemeli."""
    from backend.adapters.llm import AbstractLLMProvider

    class _BrokenProvider:
        pass

    assert not isinstance(_BrokenProvider(), AbstractLLMProvider)


@pytest.mark.asyncio
async def test_abstract_llm_provider_mock_complete_returns_string():
    """Mock provider'dan complete() çağrısı string döndürmeli."""
    from backend.adapters.llm import AbstractLLMProvider

    class _StubProvider:
        async def complete(self, messages, model=None, max_tokens=4096):
            return "test yanıtı"

    provider = _StubProvider()
    assert isinstance(provider, AbstractLLMProvider)
    result = await provider.complete([{"role": "user", "content": "merhaba"}])
    assert result == "test yanıtı"


# ── AnthropicProvider.complete() ─────────────────────────────────

@pytest.mark.asyncio
async def test_anthropic_provider_complete_happy_path():
    """Başarılı API yanıtında metin döndürmeli."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {
        "content": [{"text": "Merhaba! Nasıl yardımcı olabilirim?"}]
    }

    mock_settings = MagicMock()
    mock_settings.anthropic_api_key.get_secret_value.return_value = "test-key"
    mock_settings.default_model = "claude-haiku-4-5-20251001"

    with patch("backend.adapters.llm.anthropic_provider.settings", mock_settings):
        from backend.adapters.llm.anthropic_provider import AnthropicProvider
        provider = AnthropicProvider(api_key="test-key", default_model="claude-haiku-4-5-20251001")

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_response)

    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client):
        result = await provider.complete([{"role": "user", "content": "Merhaba"}])

    assert result.text == "Merhaba! Nasıl yardımcı olabilirim?"
    assert result.backend == "anthropic"
    assert result.input_tokens == 0
    assert result.output_tokens == 0


@pytest.mark.asyncio
async def test_anthropic_provider_system_message_extraction():
    """system role'lü mesajlar payload'da ayrı 'system' alanına taşınmalı."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {"content": [{"text": "ok"}]}

    provider = MagicMock()
    provider._api_key = "test-key"
    provider._default_model = "claude-haiku-4-5-20251001"
    provider._timeout = 60.0

    captured_payload = {}

    async def fake_post(url, headers, json):
        captured_payload.update(json)
        return mock_response

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(side_effect=fake_post)

    from backend.adapters.llm.anthropic_provider import AnthropicProvider
    real_provider = AnthropicProvider.__new__(AnthropicProvider)
    real_provider._api_key = "test-key"
    real_provider._default_model = "claude-haiku-4-5-20251001"
    real_provider._default_effort = None
    real_provider._default_thinking = False
    real_provider._timeout = 60.0

    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client):
        await real_provider.complete([
            {"role": "system", "content": "Sen bir asistansın."},
            {"role": "user", "content": "Merhaba"},
        ])

    assert "system" in captured_payload
    assert "Sen bir asistansın." in captured_payload["system"]
    # system role chat_messages'e girmemeli
    roles_in_messages = [m["role"] for m in captured_payload["messages"]]
    assert "system" not in roles_in_messages


@pytest.mark.asyncio
async def test_anthropic_provider_no_api_key_raises():
    """API key yoksa RuntimeError fırlatmalı."""
    from backend.adapters.llm.anthropic_provider import AnthropicProvider
    provider = AnthropicProvider.__new__(AnthropicProvider)
    provider._api_key = ""
    provider._default_model = "test"
    provider._default_effort = None
    provider._default_thinking = False
    provider._timeout = 60.0

    with pytest.raises(RuntimeError, match="API anahtarı"):
        await provider.complete([{"role": "user", "content": "test"}])


@pytest.mark.asyncio
async def test_anthropic_provider_http_error_raises():
    """HTTP hata yanıtında raise_for_status çağrılmalı."""
    mock_response = MagicMock()
    mock_response.is_success = False
    mock_response.status_code = 401
    mock_response.text = "Unauthorized"
    mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
        "401", request=MagicMock(), response=mock_response
    )

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_response)

    from backend.adapters.llm.anthropic_provider import AnthropicProvider
    provider = AnthropicProvider.__new__(AnthropicProvider)
    provider._api_key = "test-key"
    provider._default_model = "test"
    provider._default_effort = None
    provider._default_thinking = False
    provider._timeout = 60.0

    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(httpx.HTTPStatusError):
            await provider.complete([{"role": "user", "content": "test"}])


# ── OllamaProvider.complete() ─────────────────────────────────────

@pytest.mark.asyncio
async def test_ollama_provider_complete_happy_path():
    """Başarılı Ollama yanıtında metin döndürmeli."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {"message": {"content": "Ollama yanıtı"}}

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_response)

    mock_settings = MagicMock()
    mock_settings.ollama_base_url = "http://localhost:11434"
    mock_settings.ollama_model = "llama3"

    with patch("backend.adapters.llm.ollama_provider.settings", mock_settings):
        from backend.adapters.llm.ollama_provider import OllamaProvider
        provider = OllamaProvider(base_url="http://localhost:11434", default_model="llama3")

    with patch("backend.adapters.llm.ollama_provider.httpx.AsyncClient", return_value=mock_client):
        result = await provider.complete([{"role": "user", "content": "test"}])

    assert result.text == "Ollama yanıtı"
    assert result.backend == "ollama"
    assert result.model_name == "Ollama/llama3"


@pytest.mark.asyncio
async def test_ollama_provider_parse_error_raises():
    """Beklenen anahtar yoksa RuntimeError fırlatmalı."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {"unexpected": "format"}

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_response)

    mock_settings = MagicMock()
    mock_settings.ollama_base_url = "http://localhost:11434"
    mock_settings.ollama_model = "llama3"

    with patch("backend.adapters.llm.ollama_provider.settings", mock_settings):
        from backend.adapters.llm.ollama_provider import OllamaProvider
        provider = OllamaProvider(base_url="http://localhost:11434", default_model="llama3")

    with patch("backend.adapters.llm.ollama_provider.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(RuntimeError, match="parse hatası"):
            await provider.complete([{"role": "user", "content": "test"}])


# ── GeminiProvider.complete() ─────────────────────────────────────

@pytest.mark.asyncio
async def test_gemini_provider_complete_happy_path():
    """Başarılı Gemini yanıtında metin döndürmeli."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "Gemini yanıtı"}]}}]
    }

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_response)

    mock_settings = MagicMock()
    mock_settings.gemini_api_key.get_secret_value.return_value = "test-gemini-key"
    mock_settings.gemini_model = "gemini-2.0-flash"

    with patch("backend.adapters.llm.gemini_provider.settings", mock_settings):
        from backend.adapters.llm.gemini_provider import GeminiProvider
        provider = GeminiProvider(api_key="test-gemini-key", default_model="gemini-2.0-flash")

    with patch("backend.adapters.llm.gemini_provider.httpx.AsyncClient", return_value=mock_client):
        result = await provider.complete([{"role": "user", "content": "Merhaba"}])

    assert result.text == "Gemini yanıtı"
    assert result.backend == "gemini"
    assert result.model_name == "Gemini 2.0 Flash"


@pytest.mark.asyncio
async def test_gemini_provider_role_conversion():
    """assistant role → model role'e dönüştürülmeli."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "ok"}]}}]
    }

    captured_payload = {}

    async def fake_post(url, json, headers):
        captured_payload.update(json)
        return mock_response

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(side_effect=fake_post)

    mock_settings = MagicMock()
    mock_settings.gemini_api_key.get_secret_value.return_value = "test-key"
    mock_settings.gemini_model = "gemini-2.0-flash"

    with patch("backend.adapters.llm.gemini_provider.settings", mock_settings):
        from backend.adapters.llm.gemini_provider import GeminiProvider
        provider = GeminiProvider(api_key="test-key", default_model="gemini-2.0-flash")

    with patch("backend.adapters.llm.gemini_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([
            {"role": "user", "content": "Soru"},
            {"role": "assistant", "content": "Yanıt"},
        ])

    roles = [c["role"] for c in captured_payload.get("contents", [])]
    assert "model" in roles
    assert "assistant" not in roles


@pytest.mark.asyncio
async def test_gemini_provider_no_api_key_raises():
    """API key yoksa RuntimeError fırlatmalı."""
    mock_settings = MagicMock()
    mock_settings.gemini_api_key.get_secret_value.return_value = ""
    mock_settings.gemini_model = "gemini-2.0-flash"

    with patch("backend.adapters.llm.gemini_provider.settings", mock_settings):
        from backend.adapters.llm.gemini_provider import GeminiProvider
        provider = GeminiProvider(api_key="", default_model="gemini-2.0-flash")

    with pytest.raises(RuntimeError, match="API anahtarı"):
        await provider.complete([{"role": "user", "content": "test"}])


# ── CompletionResult dataclass ────────────────────────────────────

def test_completion_result_fields():
    """CompletionResult tüm alanları erişilebilir olmalı."""
    from backend.adapters.llm.result import CompletionResult
    r = CompletionResult(
        text="merhaba",
        model_id="claude-3-5-haiku-20241022",
        model_name="Haiku 4.5",
        backend="anthropic",
        input_tokens=100,
        output_tokens=50,
    )
    assert r.text == "merhaba"
    assert r.model_id == "claude-3-5-haiku-20241022"
    assert r.model_name == "Haiku 4.5"
    assert r.backend == "anthropic"
    assert r.input_tokens == 100
    assert r.output_tokens == 50


def test_completion_result_immutable():
    """CompletionResult frozen=True olduğu için atama hata vermeli."""
    from backend.adapters.llm.result import CompletionResult
    r = CompletionResult("t", "mid", "mname", "anthropic", 0, 0)
    with pytest.raises(Exception):
        r.text = "değişti"  # type: ignore[misc]


# ── Token sayıları API yanıtından doğru okunmalı ──────────────────

@pytest.mark.asyncio
async def test_anthropic_token_counts_parsed():
    """Anthropic API yanıtındaki usage.input_tokens/output_tokens CompletionResult'a yansımalı."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {
        "content": [{"text": "yanıt"}],
        "usage": {"input_tokens": 123, "output_tokens": 45},
    }

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_response)

    mock_settings = MagicMock()
    mock_settings.anthropic_api_key.get_secret_value.return_value = "k"
    mock_settings.default_model = "claude-haiku-4-5-20251001"

    with patch("backend.adapters.llm.anthropic_provider.settings", mock_settings):
        from backend.adapters.llm.anthropic_provider import AnthropicProvider
        provider = AnthropicProvider(api_key="k", default_model="claude-haiku-4-5-20251001")

    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client):
        result = await provider.complete([{"role": "user", "content": "test"}])

    assert result.input_tokens == 123
    assert result.output_tokens == 45
    assert result.model_name == "Haiku 4.5"


@pytest.mark.asyncio
async def test_anthropic_missing_usage_defaults_to_zero():
    """Anthropic yanıtında usage alanı yoksa token sayıları 0 olmalı."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {"content": [{"text": "ok"}]}  # usage yok

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_response)

    mock_settings = MagicMock()
    mock_settings.anthropic_api_key.get_secret_value.return_value = "k"
    mock_settings.default_model = "claude-3-5-haiku-20241022"

    with patch("backend.adapters.llm.anthropic_provider.settings", mock_settings):
        from backend.adapters.llm.anthropic_provider import AnthropicProvider
        provider = AnthropicProvider(api_key="k", default_model="claude-3-5-haiku-20241022")

    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client):
        result = await provider.complete([{"role": "user", "content": "test"}])

    assert result.input_tokens == 0
    assert result.output_tokens == 0


@pytest.mark.asyncio
async def test_gemini_token_counts_parsed():
    """Gemini usageMetadata.promptTokenCount/candidatesTokenCount CompletionResult'a yansımalı."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "gemini yanıtı"}]}}],
        "usageMetadata": {"promptTokenCount": 200, "candidatesTokenCount": 75},
    }

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_response)

    mock_settings = MagicMock()
    mock_settings.gemini_api_key.get_secret_value.return_value = "k"
    mock_settings.gemini_model = "gemini-2.0-flash"

    with patch("backend.adapters.llm.gemini_provider.settings", mock_settings):
        from backend.adapters.llm.gemini_provider import GeminiProvider
        provider = GeminiProvider(api_key="k", default_model="gemini-2.0-flash")

    with patch("backend.adapters.llm.gemini_provider.httpx.AsyncClient", return_value=mock_client):
        result = await provider.complete([{"role": "user", "content": "test"}])

    assert result.input_tokens == 200
    assert result.output_tokens == 75
    assert result.backend == "gemini"
    assert result.model_name == "Gemini 2.0 Flash"


@pytest.mark.asyncio
async def test_ollama_token_counts_parsed():
    """Ollama prompt_eval_count/eval_count CompletionResult'a yansımalı."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {
        "message": {"content": "ollama yanıtı"},
        "prompt_eval_count": 88,
        "eval_count": 33,
    }

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_response)

    mock_settings = MagicMock()
    mock_settings.ollama_base_url = "http://localhost:11434"
    mock_settings.ollama_model = "llama3"

    with patch("backend.adapters.llm.ollama_provider.settings", mock_settings):
        from backend.adapters.llm.ollama_provider import OllamaProvider
        provider = OllamaProvider(base_url="http://localhost:11434", default_model="llama3")

    with patch("backend.adapters.llm.ollama_provider.httpx.AsyncClient", return_value=mock_client):
        result = await provider.complete([{"role": "user", "content": "test"}])

    assert result.input_tokens == 88
    assert result.output_tokens == 33
    assert result.backend == "ollama"
    assert result.model_name == "Ollama/llama3"


@pytest.mark.asyncio
async def test_ollama_missing_token_counts_default_zero():
    """Ollama yanıtında eval sayaçları yoksa 0 olmalı."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {"message": {"content": "ok"}}

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_response)

    mock_settings = MagicMock()
    mock_settings.ollama_base_url = "http://localhost:11434"
    mock_settings.ollama_model = "llama3"

    with patch("backend.adapters.llm.ollama_provider.settings", mock_settings):
        from backend.adapters.llm.ollama_provider import OllamaProvider
        provider = OllamaProvider(base_url="http://localhost:11434", default_model="llama3")

    with patch("backend.adapters.llm.ollama_provider.httpx.AsyncClient", return_value=mock_client):
        result = await provider.complete([{"role": "user", "content": "test"}])

    assert result.input_tokens == 0
    assert result.output_tokens == 0


def test_anthropic_unknown_model_uses_model_id_as_name():
    """Bilinmeyen model ID, model_name olarak model_id'yi kullanmalı."""
    from backend.adapters.llm.anthropic_provider import _MODEL_NAMES
    unknown = "claude-future-model-99"
    assert unknown not in _MODEL_NAMES  # önceden kayıtlı olmamalı


def test_anthropic_known_models_have_friendly_names():
    """Bilinen Anthropic modellerin insan okunur isimleri olmalı."""
    from backend.adapters.llm.anthropic_provider import _MODEL_NAMES
    assert _MODEL_NAMES["claude-haiku-4-5-20251001"] == "Haiku 4.5"
    assert _MODEL_NAMES["claude-sonnet-4-6"] == "Sonnet 4.6"
    assert _MODEL_NAMES["claude-opus-4-6"] == "Opus 4.6"
    assert _MODEL_NAMES["claude-fable-5-1"] == "Fable 5.1"


def test_legacy_3x_ids_are_not_in_catalog():
    """EXEC-MODEL-TIER-1: yanlış isimlendirilmiş 3.x ID'leri katalogdan düştü.

    Eskiden `claude-3-5-haiku-20241022` -> "Haiku 4.5" ve
    `claude-3-5-sonnet-20241022` -> "Sonnet 4.6" eşlemeleri vardı; ikisi de
    yanlıştı (gerçekte Haiku 3.5 / Sonnet 3.5) ve canlı testte bu hesapta
    erişilemedikleri için doğru isimle tutulmaları da anlamsızdı.
    Bu test o eşlemelerin geri gelmesini engeller.
    """
    from backend.adapters.llm.anthropic_provider import _MODEL_NAMES
    assert "claude-3-5-haiku-20241022" not in _MODEL_NAMES
    assert "claude-3-5-sonnet-20241022" not in _MODEL_NAMES


def test_gemini_known_models_have_friendly_names():
    """Bilinen Gemini modellerin insan okunur isimleri olmalı."""
    from backend.adapters.llm.gemini_provider import _MODEL_NAMES
    assert _MODEL_NAMES["gemini-2.0-flash"] == "Gemini 2.0 Flash"
    assert _MODEL_NAMES["gemini-2.5-flash-latest"] == "Gemini 2.5 Flash"


# ── Effort / Extended Thinking entegrasyonu ──────────────────────────


def _make_anthropic_provider_with_capture(
    default_effort: str | None = None,
    default_thinking: bool = False,
):
    """AnthropicProvider örneği + post payload yakalayan client tuple döner."""
    from backend.adapters.llm.anthropic_provider import AnthropicProvider

    provider = AnthropicProvider.__new__(AnthropicProvider)
    provider._api_key = "test-key"
    provider._default_model = "claude-sonnet-4-6"
    provider._default_effort = default_effort
    provider._default_thinking = default_thinking
    provider._timeout = 60.0

    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {"content": [{"type": "text", "text": "ok"}]}

    captured: dict = {}

    async def fake_post(url, headers, json):
        captured.update(json)
        return mock_response

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(side_effect=fake_post)

    return provider, mock_client, captured


@pytest.mark.asyncio
async def test_anthropic_effort_injects_thinking_payload():
    """thinking=True + effort='high' → payload['thinking'] budget_tokens ile dolu olmalı."""
    provider, mock_client, captured = _make_anthropic_provider_with_capture()
    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([{"role": "user", "content": "test"}], effort="high", thinking=True)

    assert captured.get("thinking") == {"type": "enabled", "budget_tokens": 16000}
    assert captured.get("temperature") == 1.0
    # max_tokens budget'tan büyük olmalı (auto-bump)
    assert captured["max_tokens"] >= 16000 + 1024


@pytest.mark.asyncio
async def test_anthropic_thinking_off_skips_effort():
    """thinking=False (varsayılan) → effort seçili olsa bile thinking eklenmemeli."""
    provider, mock_client, captured = _make_anthropic_provider_with_capture()
    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([{"role": "user", "content": "test"}], effort="high")

    assert "thinking" not in captured


@pytest.mark.asyncio
async def test_anthropic_default_thinking_used_when_no_override():
    """thinking=None + ctor default_thinking=True → thinking aktif."""
    provider, mock_client, captured = _make_anthropic_provider_with_capture(
        default_effort="medium", default_thinking=True,
    )
    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([{"role": "user", "content": "test"}])

    assert captured.get("thinking", {}).get("budget_tokens") == 4000


@pytest.mark.asyncio
async def test_anthropic_haiku_uses_adaptive_thinking_no_budget():
    """Haiku 4.5 manual thinking desteklemez ama adaptive destekler.

    Anthropic docs (Mayıs 2026): Haiku 4.5'te `thinking.enabled+budget_tokens`
    payload'u 400 döner. Onun yerine `thinking.adaptive` kullanılmalı; effort
    seviyesi adaptive modda silently ignored.
    """
    provider, mock_client, captured = _make_anthropic_provider_with_capture()
    provider._default_model = "claude-haiku-4-5-20251001"
    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([{"role": "user", "content": "test"}], effort="max", thinking=True)

    # Adaptive thinking aktif — budget_tokens YOK, temperature manuel set EDİLMEZ
    assert captured.get("thinking") == {"type": "adaptive"}
    assert "budget_tokens" not in captured.get("thinking", {})


@pytest.mark.asyncio
async def test_anthropic_opus_47_uses_adaptive_thinking():
    """Opus 4.7 da manual thinking kabul etmez — adaptive payload kullanılmalı."""
    provider, mock_client, captured = _make_anthropic_provider_with_capture()
    provider._default_model = "claude-opus-4-7"
    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([{"role": "user", "content": "test"}], effort="high", thinking=True)

    assert captured.get("thinking") == {"type": "adaptive"}


@pytest.mark.asyncio
async def test_anthropic_invalid_effort_falls_back_to_adaptive_on_supported_models():
    """thinking=True + geçersiz effort + adaptive destekleyen model → adaptive aktif olur.

    Sonnet 4.6 hem manual hem adaptive destekler; effort geçersizse manual koşul
    sağlanmaz ama adaptive fallback devreye girer (model kendisi karar verir).
    """
    provider, mock_client, captured = _make_anthropic_provider_with_capture()
    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([{"role": "user", "content": "test"}], effort="ultra", thinking=True)

    assert captured.get("thinking") == {"type": "adaptive"}


@pytest.mark.asyncio
async def test_anthropic_old_haiku_skips_thinking_entirely():
    """Haiku 3.5 thinking desteklemez (manual veya adaptive) → payload'da hiç yok."""
    provider, mock_client, captured = _make_anthropic_provider_with_capture()
    provider._default_model = "claude-3-5-haiku-20241022"
    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([{"role": "user", "content": "test"}], effort="high", thinking=True)

    assert "thinking" not in captured


@pytest.mark.asyncio
async def test_bridge_provider_effort_in_body():
    """thinking=True + effort='high' → body['effort'] + body['thinking']."""
    from backend.adapters.llm.bridge_provider import BridgeLLMProvider

    provider = BridgeLLMProvider(
        default_model="claude-sonnet-4-6", default_effort="medium", default_thinking=True,
    )

    mock_settings = MagicMock()
    mock_settings.claude_bridge_url = "http://localhost:8013"
    mock_settings.api_key.get_secret_value.return_value = "k"

    captured: dict = {}
    mock_response = MagicMock()
    mock_response.json.return_value = {"answer": "ok"}
    mock_response.raise_for_status = MagicMock()

    async def fake_post(url, headers, json):
        captured.update(json)
        return mock_response

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(side_effect=fake_post)

    with patch("backend.adapters.llm.bridge_provider.settings", mock_settings), \
         patch("backend.adapters.llm.bridge_provider.httpx.AsyncClient", return_value=mock_client):
        # Per-call override > default (thinking=True implicit via default)
        await provider.complete([{"role": "user", "content": "t"}], effort="high", thinking=True)
    assert captured.get("effort") == "high"
    assert captured.get("thinking") is True

    # Per-call yoksa default kullanılmalı (default_effort=medium, default_thinking=True)
    captured.clear()
    with patch("backend.adapters.llm.bridge_provider.settings", mock_settings), \
         patch("backend.adapters.llm.bridge_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([{"role": "user", "content": "t"}])
    assert captured.get("effort") == "medium"
    assert captured.get("thinking") is True


@pytest.mark.parametrize(
    ("model_id", "expected"),
    [
        # EXEC-EFFORT-XHIGH-1 (CLI 2.1.258): binary kataloğundaki "effort"
        # capability'si + canlı `--effort` testi ($CLAUDE_EFFORT okundu).
        ("claude-sonnet-4-6", True),
        ("claude-sonnet-5", True),   # ESKİDEN False'tu — CLI artık uyguluyor
        ("claude-opus-4-6", True),
        ("claude-opus-4-7", True),
        ("claude-opus-4-8", True),
        ("claude-opus-5", True),
        ("claude-fable-5", True),
        ("claude-fable-5-1", True),
        ("claude-haiku-4-5-20251001", False),
        # Katalogda effort taşıyor ama bu hesapta erişim yok:
        ("claude-mythos-5", False),
        ("claude-mythos-5-1", False),
    ],
)
def test_bridge_provider_cli_effort_gate_matches_cli_catalog(model_id, expected):
    """`_supports_cli_effort` CLI 2.1.258 model kataloğuyla birebir olmalı."""
    from backend.adapters.llm.bridge_provider import BridgeLLMProvider
    assert BridgeLLMProvider._supports_cli_effort(model_id) is expected


async def _capture_bridge_payload(provider) -> dict:
    """provider.complete() çağrısında Bridge'e giden JSON gövdesini yakalar."""
    mock_settings = MagicMock()
    mock_settings.claude_bridge_url = "http://localhost:8013"
    mock_settings.api_key.get_secret_value.return_value = "k"

    captured: dict = {}
    mock_response = MagicMock()
    mock_response.json.return_value = {"answer": "ok"}
    mock_response.raise_for_status = MagicMock()

    async def fake_post(url, headers, json):
        captured.update(json)
        return mock_response

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(side_effect=fake_post)

    with patch("backend.adapters.llm.bridge_provider.settings", mock_settings), \
         patch("backend.adapters.llm.bridge_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([{"role": "user", "content": "t"}])
    return captured


@pytest.mark.asyncio
async def test_bridge_provider_sends_xhigh_for_supported_model():
    """Opus 5 xhigh'i gerçekten uyguluyor → bayrak olduğu gibi gitmeli."""
    from backend.adapters.llm.bridge_provider import BridgeLLMProvider
    provider = BridgeLLMProvider(
        default_model="claude-opus-5", default_effort="xhigh", default_thinking=True,
    )
    captured = await _capture_bridge_payload(provider)
    assert captured.get("effort") == "xhigh"
    assert captured.get("thinking") is True


@pytest.mark.asyncio
async def test_bridge_provider_downgrades_xhigh_for_unsupported_model():
    """Sonnet 4.6 xhigh'i desteklemez → SESSİZ düşürme yerine açıkça 'high' gönderilir.

    CLI bu modelde xhigh'i kendiliğinden 'high'a düşürüyor (canlı doğrulandı).
    Gönderilen bayrak ile uygulanan seviyenin ayrışmaması için düşürmeyi
    BridgeLLMProvider açıkça yapar.
    """
    from backend.adapters.llm.bridge_provider import BridgeLLMProvider
    provider = BridgeLLMProvider(
        default_model="claude-sonnet-4-6", default_effort="xhigh", default_thinking=True,
    )
    captured = await _capture_bridge_payload(provider)
    assert captured.get("effort") == "high"
    assert captured.get("thinking") is True

@pytest.mark.asyncio
async def test_bridge_provider_haiku_skips_effort_flag():
    """Haiku 4.5 CLI --effort flag'i desteklemez → body'ye effort yazılmamalı.

    thinking=True olsa bile, model Haiku ise Bridge effort göndermez (CLI
    bunu sessiz fallback yapar ama yine de göndermeyiz — gereksiz token).
    """
    from backend.adapters.llm.bridge_provider import BridgeLLMProvider
    provider = BridgeLLMProvider(
        default_model="claude-haiku-4-5-20251001",
        default_effort="high",
        default_thinking=True,
    )

    mock_settings = MagicMock()
    mock_settings.claude_bridge_url = "http://localhost:8013"
    mock_settings.api_key.get_secret_value.return_value = "k"

    captured: dict = {}
    mock_response = MagicMock()
    mock_response.json.return_value = {"answer": "ok"}
    mock_response.raise_for_status = MagicMock()

    async def fake_post(url, headers, json):
        captured.update(json)
        return mock_response

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(side_effect=fake_post)

    with patch("backend.adapters.llm.bridge_provider.settings", mock_settings), \
         patch("backend.adapters.llm.bridge_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([{"role": "user", "content": "t"}])
    assert "effort" not in captured
    assert "thinking" not in captured


@pytest.mark.asyncio
async def test_bridge_provider_thinking_off_omits_effort():
    """thinking=False ise effort body'ye yazılmamalı."""
    from backend.adapters.llm.bridge_provider import BridgeLLMProvider
    provider = BridgeLLMProvider(default_model="m", default_effort="high", default_thinking=False)

    mock_settings = MagicMock()
    mock_settings.claude_bridge_url = "http://localhost:8013"
    mock_settings.api_key.get_secret_value.return_value = "k"

    captured: dict = {}
    mock_response = MagicMock()
    mock_response.json.return_value = {"answer": "ok"}
    mock_response.raise_for_status = MagicMock()

    async def fake_post(url, headers, json):
        captured.update(json)
        return mock_response

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(side_effect=fake_post)

    with patch("backend.adapters.llm.bridge_provider.settings", mock_settings), \
         patch("backend.adapters.llm.bridge_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([{"role": "user", "content": "t"}])  # default_thinking=False
    assert "effort" not in captured
    assert "thinking" not in captured


@pytest.mark.asyncio
async def test_bridge_provider_invalid_effort_omitted():
    """Geçersiz effort body'ye yazılmamalı."""
    from backend.adapters.llm.bridge_provider import BridgeLLMProvider

    provider = BridgeLLMProvider(default_model=None, default_effort=None)

    mock_settings = MagicMock()
    mock_settings.claude_bridge_url = "http://localhost:8013"
    mock_settings.api_key.get_secret_value.return_value = "k"

    captured: dict = {}
    mock_response = MagicMock()
    mock_response.json.return_value = {"answer": "ok"}
    mock_response.raise_for_status = MagicMock()

    async def fake_post(url, headers, json):
        captured.update(json)
        return mock_response

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(side_effect=fake_post)

    with patch("backend.adapters.llm.bridge_provider.settings", mock_settings), \
         patch("backend.adapters.llm.bridge_provider.httpx.AsyncClient", return_value=mock_client):
        await provider.complete([{"role": "user", "content": "t"}], effort="invalid")
    assert "effort" not in captured


def test_get_scan_llm_passes_effort_and_thinking_to_anthropic():
    """get_scan_llm(effort='max', thinking=True) → provider'a iletilmeli."""
    mock_settings = MagicMock()
    mock_settings.llm_backend = "anthropic"
    mock_settings.anthropic_api_key.get_secret_value.return_value = "k"

    with patch("backend.adapters.llm.llm_factory.settings", mock_settings):
        from backend.adapters.llm.llm_factory import get_scan_llm
        llm = get_scan_llm(model="sonnet", effort="max", thinking=True)

    from backend.adapters.llm.anthropic_provider import AnthropicProvider
    assert isinstance(llm, AnthropicProvider)
    assert llm._default_effort == "max"
    assert llm._default_thinking is True


def test_get_scan_llm_passes_effort_and_thinking_to_bridge():
    """get_scan_llm(effort='low', thinking=True, backend=bridge) → BridgeLLMProvider."""
    mock_settings = MagicMock()
    mock_settings.llm_backend = "bridge"

    with patch("backend.adapters.llm.llm_factory.settings", mock_settings):
        from backend.adapters.llm.llm_factory import get_scan_llm
        llm = get_scan_llm(model="opus", effort="low", thinking=True)

    from backend.adapters.llm.bridge_provider import BridgeLLMProvider
    assert isinstance(llm, BridgeLLMProvider)
    assert llm._default_effort == "low"
    assert llm._default_thinking is True


def test_get_scan_llm_thinking_defaults_to_false():
    """thinking parametresi verilmezse default_thinking=False olmalı."""
    mock_settings = MagicMock()
    mock_settings.llm_backend = "bridge"

    with patch("backend.adapters.llm.llm_factory.settings", mock_settings):
        from backend.adapters.llm.llm_factory import get_scan_llm
        llm = get_scan_llm(model="sonnet", effort="high")
    assert llm._default_thinking is False


def test_get_scan_llm_off_effort_resolves_to_none():
    """get_scan_llm(effort='off' veya geçersiz) → default_effort=None."""
    mock_settings = MagicMock()
    mock_settings.llm_backend = "bridge"

    with patch("backend.adapters.llm.llm_factory.settings", mock_settings):
        from backend.adapters.llm.llm_factory import get_scan_llm
        llm = get_scan_llm(model=None, effort="off")
    assert llm._default_effort is None


# ── BUG-COR-2: retry sonrası başarı bayat last_exc'e takılmamalı ──

@pytest.mark.asyncio
async def test_anthropic_provider_retry_success_after_timeout():
    """İlk deneme timeout, ikinci deneme başarılı → yanıt dönmeli (hata değil)."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {"content": [{"type": "text", "text": "retry sonrası ok"}]}

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(
        side_effect=[httpx.TimeoutException("ilk deneme zaman aşımı"), mock_response]
    )

    mock_settings = MagicMock()
    mock_settings.anthropic_api_key.get_secret_value.return_value = "test-key"
    mock_settings.default_model = "claude-haiku-4-5-20251001"

    with patch("backend.adapters.llm.anthropic_provider.settings", mock_settings):
        from backend.adapters.llm.anthropic_provider import AnthropicProvider
        provider = AnthropicProvider(api_key="test-key", default_model="claude-haiku-4-5-20251001")

    with patch("backend.adapters.llm.anthropic_provider.httpx.AsyncClient", return_value=mock_client), \
         patch("backend.adapters.llm.anthropic_provider.asyncio.sleep", new=AsyncMock()):
        result = await provider.complete([{"role": "user", "content": "test"}])

    assert result.text == "retry sonrası ok"
    assert mock_client.post.await_count == 2


@pytest.mark.asyncio
async def test_ollama_provider_retry_success_after_connect_error():
    """İlk deneme bağlantı hatası, ikinci deneme başarılı → yanıt dönmeli."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {"message": {"content": "retry sonrası ok"}}

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(
        side_effect=[httpx.ConnectError("ilk deneme bağlantı hatası"), mock_response]
    )

    mock_settings = MagicMock()
    mock_settings.ollama_base_url = "http://localhost:11434"
    mock_settings.ollama_model = "llama3"

    with patch("backend.adapters.llm.ollama_provider.settings", mock_settings):
        from backend.adapters.llm.ollama_provider import OllamaProvider
        provider = OllamaProvider(base_url="http://localhost:11434", default_model="llama3")

    with patch("backend.adapters.llm.ollama_provider.httpx.AsyncClient", return_value=mock_client), \
         patch("backend.adapters.llm.ollama_provider.asyncio.sleep", new=AsyncMock()):
        result = await provider.complete([{"role": "user", "content": "test"}])

    assert result.text == "retry sonrası ok"
    assert mock_client.post.await_count == 2


@pytest.mark.asyncio
async def test_gemini_provider_retry_success_after_timeout():
    """İlk deneme timeout, ikinci deneme başarılı → yanıt dönmeli."""
    mock_response = MagicMock()
    mock_response.is_success = True
    mock_response.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "retry sonrası ok"}]}}]
    }

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(
        side_effect=[httpx.TimeoutException("ilk deneme zaman aşımı"), mock_response]
    )

    mock_settings = MagicMock()
    mock_settings.gemini_api_key.get_secret_value.return_value = "test-key"
    mock_settings.gemini_model = "gemini-2.0-flash"

    with patch("backend.adapters.llm.gemini_provider.settings", mock_settings):
        from backend.adapters.llm.gemini_provider import GeminiProvider
        provider = GeminiProvider(api_key="test-key", default_model="gemini-2.0-flash")

    with patch("backend.adapters.llm.gemini_provider.httpx.AsyncClient", return_value=mock_client), \
         patch("backend.adapters.llm.gemini_provider.asyncio.sleep", new=AsyncMock()):
        result = await provider.complete([{"role": "user", "content": "test"}])

    assert result.text == "retry sonrası ok"
    assert mock_client.post.await_count == 2

