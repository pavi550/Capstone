import pytest

from coding_agent.llm import provider


def test_unsupported_provider(monkeypatch):
    monkeypatch.setattr(provider.settings, "llm_provider", "unsupported")

    with pytest.raises(ValueError, match="Unsupported LLM_PROVIDER"):
        provider.get_llm()


@pytest.mark.parametrize(
    ("provider_name", "key_name"),
    [
        ("groq", "groq_api_key"),
        ("openai", "openai_api_key"),
        ("gemini", "google_api_key"),
    ],
)
def test_cloud_provider_requires_api_key(monkeypatch, provider_name, key_name):
    monkeypatch.setattr(provider.settings, "llm_provider", provider_name)
    monkeypatch.setattr(provider.settings, key_name, "")

    with pytest.raises(ValueError, match="is required"):
        provider.get_llm()


def test_openai_compatible_requires_base_url_and_key(monkeypatch):
    monkeypatch.setattr(provider.settings, "llm_provider", "openai_compatible")
    monkeypatch.setattr(provider.settings, "llm_fallback_providers", "")
    monkeypatch.setattr(provider.settings, "llm_openai_compatible_base_url", "")
    monkeypatch.setattr(provider.settings, "llm_base_url", "")
    monkeypatch.setattr(provider.settings, "llm_openai_compatible_api_key", "")
    monkeypatch.setattr(provider.settings, "llm_api_key", "")

    with pytest.raises(ValueError, match="BASE_URL is required"):
        provider.get_llm()

    monkeypatch.setattr(provider.settings, "llm_base_url", "http://127.0.0.1:11434/v1")
    with pytest.raises(ValueError, match="API_KEY is required"):
        provider.get_llm()


def test_fallback_provider_attaches_runnable_fallbacks(monkeypatch):
    monkeypatch.setattr(provider.settings, "llm_provider", "openai")
    monkeypatch.setattr(provider.settings, "openai_api_key", "sk-test")
    monkeypatch.setattr(provider.settings, "llm_fallback_providers", "openai_compatible")
    monkeypatch.setattr(provider.settings, "llm_openai_compatible_model", "qwen3:8b")
    monkeypatch.setattr(
        provider.settings,
        "llm_openai_compatible_base_url",
        "http://127.0.0.1:11434/v1",
    )
    monkeypatch.setattr(provider.settings, "llm_openai_compatible_api_key", "ollama")

    llm = provider.get_llm()
    assert hasattr(llm, "fallbacks")
    assert len(llm.fallbacks) == 1

