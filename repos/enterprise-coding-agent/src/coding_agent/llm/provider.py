from coding_agent.config import settings


def get_llm():

    provider = settings.llm_provider.lower()

    # Groq
    if provider == "groq":
        from langchain_groq import ChatGroq

        if not settings.groq_api_key:
            raise ValueError("GROQ_API_KEY is required")

        return ChatGroq(
            model=settings.llm_model,
            api_key=settings.groq_api_key
        )

    # Ollama
    if provider == "ollama":
        from langchain_ollama import ChatOllama

        return ChatOllama(
            model=settings.llm_model,
            base_url=settings.ollama_base_url
        )

    # OpenAI
    if provider == "openai":
        from langchain_openai import ChatOpenAI

        if not settings.openai_api_key:
            raise ValueError("OPENAI_API_KEY is required")

        return ChatOpenAI(
            model=settings.llm_model,
            api_key=settings.openai_api_key
        )

    # Google Gemini
    if provider == "gemini":
        from langchain_google_genai import ChatGoogleGenerativeAI

        if not settings.google_api_key:
            raise ValueError("GOOGLE_API_KEY is required")

        return ChatGoogleGenerativeAI(
            model=settings.llm_model,
            google_api_key=settings.google_api_key
        )

    raise ValueError(f"Unsupported LLM_PROVIDER: {provider}")