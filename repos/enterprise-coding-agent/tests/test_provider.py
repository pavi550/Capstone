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
