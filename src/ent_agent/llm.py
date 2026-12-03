"""Model factory. Swap providers with one env var; keep the rest of the system unchanged.

AGENT_LLM_MODEL is "<provider>:<model>":

  fake                          offline test model (refused in prod)
  ollama:<model>                local model served by Ollama. Free, no data leaves the machine.
  bedrock:<model id>            AWS Bedrock (optional). Uses the AWS default credential chain.
  anthropic:<model> / openai:<model> / ...   anything langchain's init_chat_model understands

The optional providers import their package lazily, so a plain install never needs them:
  pip install ".[ollama]"   or   pip install ".[bedrock]"
"""

from __future__ import annotations

from langchain_core.language_models.chat_models import BaseChatModel

from .config import Settings


def _missing(provider: str, extra: str, exc: ImportError) -> RuntimeError:
    return RuntimeError(f"{provider} support is not installed; run: pip install '.[{extra}]'")


def _ollama(settings: Settings, model: str) -> BaseChatModel:
    try:
        from langchain_ollama import ChatOllama
    except ImportError as exc:
        raise _missing("Ollama", "ollama", exc) from exc
    return ChatOllama(
        model=model,
        base_url=settings.ollama_base_url,
        temperature=0,
        # The ollama client passes these straight to httpx; without a timeout a hung model hangs the request.
        client_kwargs={"timeout": settings.llm_timeout_seconds},
    )


def _bedrock(settings: Settings, model: str) -> BaseChatModel:
    try:
        from botocore.config import Config
        from langchain_aws import ChatBedrockConverse
    except ImportError as exc:
        raise _missing("Bedrock", "bedrock", exc) from exc
    # No access keys here on purpose: boto3 finds the ECS task role / SSO profile / env on its own.
    return ChatBedrockConverse(
        model=model,
        region_name=settings.aws_region,
        endpoint_url=settings.bedrock_endpoint_url,
        temperature=0,
        config=Config(
            connect_timeout=5,
            read_timeout=settings.llm_timeout_seconds,
            retries={"max_attempts": 2, "mode": "standard"},
        ),
    )


def get_llm(settings: Settings, canary: str = "") -> BaseChatModel:
    if settings.llm_model == "fake":
        if settings.env == "prod":  # belt and braces; Settings already refuses this
            raise RuntimeError("fake model is not allowed in prod")
        from .testing import FakeAgentModel

        return FakeAgentModel(canary=canary)

    provider, _, model = settings.llm_model.partition(":")
    if provider == "ollama":
        return _ollama(settings, model)
    if provider == "bedrock":
        return _bedrock(settings, model)

    from langchain.chat_models import init_chat_model

    # temperature 0: deterministic-ish behaviour is easier to test, audit and reproduce.
    return init_chat_model(settings.llm_model, temperature=0, timeout=settings.llm_timeout_seconds, max_retries=2)
