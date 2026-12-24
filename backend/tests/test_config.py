import os

import pytest
from pydantic import ValidationError

from app.config import Settings


@pytest.fixture
def clean_env(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    assert "DATABASE_URL" not in os.environ


def test_defaults_work_for_local_development(clean_env):
    settings = Settings(_env_file=None)

    assert settings.app_env == "development"
    assert settings.database_url == (
        "postgresql+psycopg://agentflow:agentflow@localhost:5433/agentflow"
    )
    assert settings.redis_url == "redis://localhost:6380/0"
    assert settings.frontend_origin == "http://localhost:3000"
    assert settings.jwt_secret == "dev-insecure-secret-change-me"
    assert settings.jwt_ttl_minutes == 60
    assert (settings.groq_api_key, settings.gemini_api_key, settings.tavily_api_key) == ("", "", "")
    assert settings.groq_model == "llama-3.3-70b-versatile"
    assert (settings.smtp_host, settings.smtp_port) == ("localhost", 1025)
    assert settings.smtp_from == "agentflow@localhost"
    assert settings.smtp_starttls is False
    assert settings.smtp_username == ""
    assert settings.smtp_password.get_secret_value() == ""
    assert not hasattr(settings, "embedding_dim")


@pytest.mark.parametrize("scheme", ["postgres", "postgresql"])
def test_hosted_postgres_urls_are_pointed_at_psycopg(clean_env, scheme):
    settings = Settings(_env_file=None, database_url=f"{scheme}://u:p%40ss@db.example:5432/app")

    assert settings.database_url == "postgresql+psycopg://u:p%40ss@db.example:5432/app"


NEON_DIRECT = "ep-cool-name-a1b2c3d4.us-east-2.aws.neon.tech"


@pytest.mark.parametrize("scheme", ["postgres", "postgresql"])
def test_managed_postgres_urls_keep_their_tls_parameters(clean_env, scheme):
    url = f"{scheme}://u:p@{NEON_DIRECT}/neondb?sslmode=require&channel_binding=require"

    settings = Settings(_env_file=None, database_url=url)

    assert settings.database_url == (
        f"postgresql+psycopg://u:p@{NEON_DIRECT}/neondb?sslmode=require&channel_binding=require"
    )


@pytest.mark.parametrize(
    "host", ["ep-cool-name-a1b2c3d4-pooler.us-east-2.aws.neon.tech", "EP-X-POOLER.example.com"]
)
def test_a_pooled_connection_string_is_refused(clean_env, host):
    # Transaction-mode PgBouncer breaks session advisory locks and the checkpointer.
    with pytest.raises(ValidationError, match="direct") as error:
        Settings(_env_file=None, database_url=f"postgresql://u:secret-pw@{host}/neondb")

    assert "secret-pw" not in str(error.value)


@pytest.mark.parametrize("secret", ["dev-insecure-secret-change-me", "too-short"])
def test_production_refuses_a_weak_jwt_secret(clean_env, secret):
    with pytest.raises(ValidationError, match="JWT_SECRET"):
        Settings(_env_file=None, app_env="production", jwt_secret=secret)


def test_secrets_are_not_shown_in_repr(clean_env):
    settings = Settings(_env_file=None, groq_api_key="gsk-very-secret")

    assert "gsk-very-secret" not in repr(settings)
    assert settings.jwt_secret not in repr(settings)


def test_smtp_credentials_come_from_the_environment_and_stay_hidden(clean_env, monkeypatch):
    monkeypatch.setenv("SMTP_STARTTLS", "true")
    monkeypatch.setenv("SMTP_USERNAME", "mailer@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "smtp-very-secret")

    settings = Settings(_env_file=None)

    assert settings.smtp_starttls is True
    assert settings.smtp_username == "mailer@example.com"
    assert settings.smtp_password.get_secret_value() == "smtp-very-secret"
    assert "smtp-very-secret" not in repr(settings)
    assert "smtp-very-secret" not in str(settings.model_dump())


def test_the_test_suite_never_reads_the_env_file():
    assert Settings.model_config["env_file"] is None


def test_a_misspelled_app_env_is_rejected(clean_env, monkeypatch):
    monkeypatch.setenv("APP_ENV", "prod")

    with pytest.raises(ValidationError, match="app_env"):
        Settings(_env_file=None)
