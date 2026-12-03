"""Typed, validated configuration. Every knob is an env var prefixed AGENT_.

Rule: production must refuse to start with insecure defaults (fail closed).
"""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlparse

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_SECRET = "dev-only-secret-change-me-32-bytes-min!!"  # noqa: S105


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AGENT_", env_file=".env", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    # Where the process runs. "local" = your machine / docker compose (Ollama, Postgres, Redis).
    # "aws" = ECS/Fargate (Bedrock, RDS, ElastiCache). It changes what prod insists on, nothing else.
    runtime: Literal["local", "aws"] = "local"
    # How many copies of the API run. More than one means limits and approvals MUST be shared.
    replicas: int = 1

    # --- model -------------------------------------------------------------
    # "fake" = deterministic offline model. Otherwise "provider:model", e.g.
    #   "ollama:llama3.1"                      local, free, no data leaves the machine
    #   "bedrock:anthropic.claude-3-5-sonnet-20241022-v2:0"   AWS Bedrock (optional)
    #   "anthropic:claude-sonnet-5-5" or "openai:gpt-4o"      direct provider APIs
    llm_model: str = "fake"
    llm_timeout_seconds: float = 30.0
    ollama_base_url: str = "http://localhost:11434"
    aws_region: str | None = (
        None  # Bedrock only. Credentials come from the AWS default chain (IAM role), never from here.
    )
    bedrock_endpoint_url: str | None = None  # optional VPC endpoint / test endpoint

    # --- authn / authz -----------------------------------------------------
    jwt_secret: SecretStr = SecretStr(DEV_SECRET)
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = "ent-idp"
    jwt_audience: str = "ent-agent"
    jwt_ttl_seconds: int = 900  # short-lived tokens (15 min)

    # --- input / output guardrails ----------------------------------------
    max_input_chars: int = 8_000
    max_output_chars: int = 6_000
    max_tool_result_chars: int = 4_000
    max_output_retries: int = 1
    max_tool_calls_per_step: int = 5

    # --- runaway / cost controls (OWASP LLM10) ----------------------------
    max_agent_steps: int = 6
    max_tokens_per_request: int = 8_000
    daily_token_budget_per_user: int = 200_000
    rate_limit_per_minute: int = 30
    breaker_failure_threshold: int = 5
    breaker_reset_seconds: float = 30.0
    # Shared (multi-replica) limits live in Redis. None => in-process limits (one replica only).
    redis_url: str | None = None
    # If Redis is down: False = refuse requests (fail closed, safe); True = let them through.
    limits_fail_open: bool = False

    # --- human-in-the-loop -------------------------------------------------
    approval_timeout_seconds: int = 300
    refund_hard_limit: float = 500.0  # above this the policy denies outright

    # --- persistence / audit ----------------------------------------------
    checkpoint_url: str | None = None  # postgres URL; None => in-memory (dev/test only)
    # Postgres for approvals + structured audit. Falls back to checkpoint_url, so one database is enough.
    database_url: str | None = None
    audit_backend: Literal["file", "postgres", "both"] = "file"
    audit_log_path: str = "audit.log.jsonl"
    kill_switch_file: str = ".kill_switch"
    kill_switch: bool = False

    # --- network egress ----------------------------------------------------
    allowed_fetch_domains: list[str] = []

    @property
    def db_url(self) -> str | None:
        return self.database_url or self.checkpoint_url

    @field_validator("ollama_base_url", "bedrock_endpoint_url", "redis_url", "database_url", "checkpoint_url")
    @classmethod
    def _urls_must_parse(cls, v: str | None, info) -> str | None:
        if v is None:
            return v
        schemes = {
            "ollama_base_url": {"http", "https"},
            "bedrock_endpoint_url": {"http", "https"},
            "redis_url": {"redis", "rediss"},
            "database_url": {"postgresql", "postgres"},
            "checkpoint_url": {"postgresql", "postgres"},
        }[info.field_name]
        parsed = urlparse(v)
        if parsed.scheme not in schemes or not parsed.hostname:
            raise ValueError(f"{info.field_name.upper()} must be a {'/'.join(sorted(schemes))} URL with a host")
        return v

    @model_validator(mode="after")
    def _provider_settings(self) -> Settings:
        provider, _, model = self.llm_model.partition(":")
        if provider in {"ollama", "bedrock"} and not model:
            raise ValueError(f"AGENT_LLM_MODEL '{provider}:<model>' needs a model name")
        if provider == "bedrock" and not self.aws_region:
            raise ValueError("AGENT_AWS_REGION is required for a bedrock model")
        if self.audit_backend != "file" and not self.db_url:
            raise ValueError("AGENT_AUDIT_BACKEND postgres/both needs AGENT_DATABASE_URL (or AGENT_CHECKPOINT_URL)")
        return self

    @model_validator(mode="after")
    def _prod_must_be_hardened(self) -> Settings:
        if self.env != "prod":
            return self
        problems = []
        secret = self.jwt_secret.get_secret_value()
        if secret == DEV_SECRET or len(secret) < 32:
            problems.append("AGENT_JWT_SECRET must be set to a random value of >= 32 chars")
        if self.llm_model == "fake":
            problems.append("AGENT_LLM_MODEL must be a real provider model in prod")
        if not self.checkpoint_url:
            problems.append("AGENT_CHECKPOINT_URL (durable checkpointer) is required in prod")
        if self.replicas > 1 and not self.redis_url:
            problems.append("AGENT_REDIS_URL is required when AGENT_REPLICAS > 1 (limits must be shared)")
        if self.replicas > 1 and not self.db_url:
            problems.append("a Postgres URL is required when AGENT_REPLICAS > 1 (approvals must be shared)")
        if self.runtime == "aws" and self.audit_backend == "file":
            problems.append("AGENT_AUDIT_BACKEND must be postgres or both on aws (container disks are ephemeral)")
        if problems:
            raise ValueError("Refusing to start in prod: " + "; ".join(problems))
        return self
