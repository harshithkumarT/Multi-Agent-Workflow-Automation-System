"""Application settings, read from the environment and backend/.env."""

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]
DEV_JWT_SECRET = "dev-insecure-secret-change-me"
MIN_JWT_SECRET_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Values (database URLs with passwords, API keys) never appear in errors.
        hide_input_in_errors=True,
    )

    app_env: Literal["development", "test", "production"] = "development"
    database_url: str = Field(
        "postgresql+psycopg://agentflow:agentflow@localhost:5433/agentflow", repr=False
    )
    redis_url: str = Field("redis://localhost:6380/0", repr=False)
    frontend_origin: str = "http://localhost:3000"
    # Where users open the app; links in emails start with it.
    public_app_url: str = "http://localhost:8080"
    # Reverse proxies in front of the API that append to X-Forwarded-For. At 0 the
    # header is ignored, because anyone can send it.
    trusted_proxy_count: int = Field(0, ge=0)

    jwt_secret: str = Field(DEV_JWT_SECRET, repr=False)
    jwt_ttl_minutes: int = 60

    groq_api_key: str = Field("", repr=False)
    groq_model: str = "openai/gpt-oss-120b"
    # Also embeds long-term memories, whichever provider runs the agents.
    gemini_api_key: str = Field("", repr=False)
    gemini_model: str = "gemini-3.5-flash-lite"
    # Who runs the agents. auto: Groq if its key is set, else Gemini.
    llm_provider: Literal["auto", "groq", "gemini"] = "auto"
    # Characters of tool results one researcher request may carry; the oldest results
    # are shortened beyond it. Per result, the text kept from a page or a search.
    llm_context_char_budget: int = Field(60_000, ge=6_000)
    tool_result_max_chars: int = Field(8_000, ge=500)
    tavily_api_key: str = Field("", repr=False)

    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_from: str = "agentflow@localhost"
    # For a real provider: upgrade the connection with STARTTLS (certificate and host
    # name verified), then log in when a username is set.
    smtp_starttls: bool = False
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")

    @field_validator("public_app_url")
    @classmethod
    def require_web_url(cls, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("PUBLIC_APP_URL must be an http:// or https:// address")
        return url.rstrip("/")

    @field_validator("database_url")
    @classmethod
    def use_psycopg_driver(cls, url: str) -> str:
        """Hosted providers hand out postgres:// URLs; we only ship psycopg 3."""
        scheme, separator, rest = url.partition("://")
        if scheme in ("postgres", "postgresql"):
            url = f"postgresql+psycopg{separator}{rest}"
        return url

    @field_validator("database_url")
    @classmethod
    def refuse_pooled_endpoints(cls, url: str) -> str:
        """Refuse a pooler host, such as Neon's `-pooler` endpoint.

        Those run PgBouncer in transaction mode, which hands each transaction to
        any server connection: the session advisory lock that keeps two jobs off one
        task, and the checkpointer's connection, would silently stop working.
        """
        host = (urlsplit(url).hostname or "").lower()
        if "-pooler" in host:
            raise ValueError(
                "DATABASE_URL points at a connection pooler (its host contains "
                "'-pooler'). Use the direct connection string instead: in Neon, turn "
                "off 'Connection pooling' when copying it."
            )
        return url

    @model_validator(mode="after")
    def require_strong_secret_in_production(self) -> "Settings":
        if self.app_env == "production" and (
            self.jwt_secret == DEV_JWT_SECRET or len(self.jwt_secret) < MIN_JWT_SECRET_LENGTH
        ):
            raise ValueError(
                f"JWT_SECRET must be a private value of at least {MIN_JWT_SECRET_LENGTH} "
                "characters when APP_ENV=production"
            )
        return self

    @property
    def active_llm_provider(self) -> Literal["groq", "gemini"] | None:
        """The provider that runs the agents; None if the chosen one has no key."""
        if self.llm_provider != "gemini" and self.groq_api_key.strip():
            return "groq"
        if self.llm_provider != "groq" and self.gemini_api_key.strip():
            return "gemini"
        return None


@lru_cache
def get_settings() -> Settings:
    return Settings()
