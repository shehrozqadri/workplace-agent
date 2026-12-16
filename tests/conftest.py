"""Test isolation: the suite never reads a developer's real .env and never touches live services."""
import os

import pytest

from src import config, google_auth

_PREFIXES = ("AGENT_", "LLM_", "MONGODB_", "GOOGLE_", "PRIMARY_MODEL", "FALLBACK_MODEL",
             "FALLBACK_", "CHECKPOINT_", "AUDIT_", "LEDGER_")

# Safe dummy values. Nothing here is a real credential or a reachable host.
_SAFE_ENV = {
    "AGENT_ENV": "dev",
    "AGENT_DRY_RUN_MODE": "true",
    "AGENT_ENABLE_CALENDAR_WRITE": "false",
    "AGENT_ENABLE_EMAIL_DRAFT": "false",
    "AGENT_ALLOWED_RECIPIENT_DOMAINS": '["example.invalid"]',
    "AGENT_USER_TIMEZONE": "UTC",
    "LLM_BASE_URL": "https://openrouter.ai/api/v1",
    "LLM_ALLOWED_HOSTS": '["openrouter.ai"]',
    "LLM_API_KEY": "test-dummy-key",
    "PRIMARY_MODEL": "test/primary",
    "FALLBACK_MODEL": "test/fallback",
    "MONGODB_URI": "mongodb://test:test@127.0.0.1:1/test",
    "MONGODB_DB_NAME": "test_db",
}


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ENV_FILE", None)          # .env is never read
    for key in list(os.environ):
        if key.startswith(_PREFIXES):
            monkeypatch.delenv(key, raising=False)
    for key, value in _SAFE_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GOOGLE_CREDENTIALS_PATH", str(tmp_path / "credentials.json"))
    monkeypatch.setenv("GOOGLE_TOKEN_PATH", str(tmp_path / "token.json"))
    monkeypatch.setattr(google_auth, "_creds", None)
    config.get_security_cfg.cache_clear()
    config.get_infra_cfg.cache_clear()
    yield
    config.get_security_cfg.cache_clear()
    config.get_infra_cfg.cache_clear()
