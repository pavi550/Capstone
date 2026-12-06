import logging
from urllib.parse import urlsplit

from coding_agent.config import settings
from coding_agent.core.logging_config import get_logger, log_event

logger = get_logger("coding_agent.service.llm")


def _resolve_model(provider: str, *, is_fallback: bool = False) -> str:
    per_provider = {
        "openai": settings.llm_openai_model,
        "gemini": settings.llm_gemini_model,
        "groq": settings.llm_groq_model,
        "ollama": settings.llm_ollama_model,
        "openai_compatible": settings.llm_openai_compatible_model,
    }.get(provider, "")
    if is_fallback:
        return per_provider.strip() or settings.llm_model
    return settings.llm_model or per_provider.strip()


def _ollama_root_url(base_url: str) -> str | None:
    parsed = urlsplit(base_url.strip())
    if parsed.hostname in {"localhost", "127.0.0.1", "::1"} and parsed.port == 11434:
        return f"{parsed.scheme}://{parsed.netloc}"
    return None


def _build_ollama(model: str, base_url: str):
    from langchain_ollama import ChatOllama

    kwargs: dict = {"model": model, "base_url": base_url}
    if model.lower().startswith("qwen3"):
        # Avoid runaway thinking tokens during constrained JSON-schema decoding on CPU.
        kwargs["reasoning"] = False
    return ChatOllama(**kwargs)


def _build_llm(provider: str, *, is_fallback: bool = False, has_fallbacks: bool = False):
    provider = provider.strip().lower()
    model = _resolve_model(provider, is_fallback=is_fallback)

    # Groq
    if provider == "groq":
        from langchain_groq import ChatGroq

        if not settings.groq_api_key:
            raise ValueError("GROQ_API_KEY is required")

        return ChatGroq(
            model=model,
            api_key=settings.groq_api_key,
            max_retries=0 if has_fallbacks else 2,
        )

    # Ollama
    if provider == "ollama":
        return _build_ollama(model, settings.ollama_base_url)

    # OpenAI
    if provider == "openai":
        from langchain_openai import ChatOpenAI

        if not settings.openai_api_key:
            raise ValueError("OPENAI_API_KEY is required")

        return ChatOpenAI(
            model=model,
            api_key=settings.openai_api_key,
            max_retries=0 if has_fallbacks else 2,
        )

    # Google Gemini
    if provider == "gemini":
        from langchain_google_genai import ChatGoogleGenerativeAI

        if not settings.google_api_key:
            raise ValueError("GOOGLE_API_KEY is required")

        return ChatGoogleGenerativeAI(
            model=model,
            google_api_key=settings.google_api_key,
        )

    # OpenAI-compatible (e.g. Ollama /v1, Groq, OpenRouter)
    if provider == "openai_compatible":
        base_url = (
            settings.llm_openai_compatible_base_url.strip()
            or settings.llm_base_url.strip()
        )
        api_key = (
            settings.llm_openai_compatible_api_key.strip()
            or settings.llm_api_key.strip()
        )
        if not base_url:
            raise ValueError("LLM_OPENAI_COMPATIBLE_BASE_URL or LLM_BASE_URL is required")
        if not api_key:
            raise ValueError("LLM_OPENAI_COMPATIBLE_API_KEY or LLM_API_KEY is required")

        ollama_root = _ollama_root_url(base_url)
        if ollama_root:
            return _build_ollama(model, ollama_root)

        from langchain_openai import ChatOpenAI

        return ChatOpenAI(
            model=model,
            api_key=api_key,
            base_url=base_url,
            max_retries=0 if has_fallbacks else 2,
        )

    raise ValueError(f"Unsupported LLM_PROVIDER: {provider}")


def _fallback_providers(primary: str) -> list[str]:
    if not settings.llm_fallback_providers.strip():
        return []
    seen = {primary}
    providers: list[str] = []
    for raw in settings.llm_fallback_providers.split(","):
        candidate = raw.strip().lower()
        if candidate and candidate not in seen:
            seen.add(candidate)
            providers.append(candidate)
    return providers


def get_llm():
    primary_name = settings.llm_provider.strip().lower()
    fallback_names = _fallback_providers(primary_name)
    log_event(
        logger,
        logging.DEBUG,
        f"Initializing LLM client (provider={primary_name}, model={_resolve_model(primary_name)}, fallbacks={fallback_names})",
        service="llm",
        event_type="llm_init",
        extra_data={"provider": primary_name, "model": _resolve_model(primary_name), "fallbacks": fallback_names},
    )
    primary = _build_llm(primary_name, is_fallback=False, has_fallbacks=bool(fallback_names))
    fallbacks = [
        _build_llm(name, is_fallback=True)
        for name in fallback_names
    ]
    return primary.with_fallbacks(fallbacks) if fallbacks else primary


def get_structured_llm(schema, *, method: str = "json_schema"):
    primary_name = settings.llm_provider.strip().lower()
    fallback_names = _fallback_providers(primary_name)
    log_event(
        logger,
        logging.DEBUG,
        f"Initializing structured LLM client (provider={primary_name}, schema={getattr(schema, '__name__', str(schema))})",
        service="llm",
        event_type="llm_structured_init",
        extra_data={
            "provider": primary_name,
            "model": _resolve_model(primary_name),
            "fallbacks": fallback_names,
            "schema": getattr(schema, "__name__", str(schema)),
        },
    )
    primary = _build_llm(
        primary_name,
        is_fallback=False,
        has_fallbacks=bool(fallback_names),
    ).with_structured_output(
        schema,
        method=method,
    )
    fallbacks = [
        _build_llm(name, is_fallback=True).with_structured_output(
            schema,
            method=method,
        )
        for name in fallback_names
    ]
    return primary.with_fallbacks(fallbacks) if fallbacks else primary
