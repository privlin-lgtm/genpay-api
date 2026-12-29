"""
Production must refuse a blank secret, not only the public change-me defaults.
With WEBHOOK_SIGNING_SECRET blank the app used to start, and a webhook signed
with an empty key passed the signature check, so anyone could forge one.
"""

import pytest

from app import main
from app.config import Settings, settings
from tests.helpers import use_real_secrets

SECRETS = (
    "secret_key",
    "webhook_signing_secret",
    "internal_api_key",
    "mcp_agent_api_key",
    "mcp_agent_writer_api_key",
)


@pytest.fixture()
def production(monkeypatch):
    """Production with MCP writes on, so all five secrets are checked and valid."""
    use_real_secrets(monkeypatch)
    monkeypatch.setattr(settings, "env", "production")
    monkeypatch.setattr(settings, "enable_mcp_writes", True)
    monkeypatch.setattr(settings, "mcp_agent_writer_api_key", "real-writer-key")
    main._check_secrets_are_not_defaults()


@pytest.mark.parametrize("blank", ["", " \t\n"], ids=["empty", "whitespace"])
@pytest.mark.parametrize("name", SECRETS)
def test_production_refuses_a_blank_secret(production, monkeypatch, name, blank):
    monkeypatch.setattr(settings, name, blank)

    with pytest.raises(RuntimeError, match=name):
        main._check_secrets_are_not_defaults()


def test_production_refuses_a_public_default_with_whitespace_around_it(production, monkeypatch):
    """A secret file often ends in a newline; the default is no less public for it."""
    monkeypatch.setattr(settings, "webhook_signing_secret", "change-me\n")

    with pytest.raises(RuntimeError, match="webhook_signing_secret"):
        main._check_secrets_are_not_defaults()


@pytest.mark.parametrize("env", ["development", "Development"])
def test_development_still_starts_with_a_blank_secret(monkeypatch, env):
    monkeypatch.setattr(settings, "env", env)
    monkeypatch.setattr(settings, "webhook_signing_secret", "")

    main._check_secrets_are_not_defaults()


@pytest.mark.parametrize("env", ["Production", " production\n", "prod", "staging", ""])
def test_any_environment_but_development_refuses_unsafe_secrets(production, monkeypatch, env):
    """The check used to run only for exactly "production", so ENV=prod skipped it silently."""
    monkeypatch.setattr(settings, "env", env)
    monkeypatch.setattr(settings, "webhook_signing_secret", "")

    with pytest.raises(RuntimeError, match="webhook_signing_secret"):
        main._check_secrets_are_not_defaults()


@pytest.mark.parametrize(
    ("database_url", "refused"),
    [("postgresql+psycopg://db.example/genpay", True), ("sqlite:///./genpay.db", False)],
    ids=["postgres", "sqlite"],
)
def test_unset_env_counts_as_development_only_on_sqlite(monkeypatch, database_url, refused):
    """A deployment that forgot ENV used to start with the public secrets."""
    monkeypatch.delenv("ENV")
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setattr(main, "settings", Settings(_env_file=None))

    if refused:
        with pytest.raises(RuntimeError, match="webhook_signing_secret"):
            main._check_secrets_are_not_defaults()
    else:
        main._check_secrets_are_not_defaults()
