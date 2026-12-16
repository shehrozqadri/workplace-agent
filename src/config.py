"""Validated, fail-closed configuration. Nothing is read or connected at import time."""
import os
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SYNTHETIC_DOMAIN = "example.invalid"
LIVE_WRITE_PHRASE = "ENABLE_LIVE_WRITES_IN_PROD"
LEGACY_EMAIL_FLAG = "AGENT_ENABLE_EMAIL_SEND"

# Path of the dotenv file read by get_*_cfg(). tests/conftest.py sets this to None so the
# test suite never reads a developer's real .env (values or secrets).
ENV_FILE: str | None = ".env"


class _DotenvFirst(BaseSettings):
    """Source order: explicit init args, then the .env file, then shell environment variables.
    The project's .env wins over shell exports, so a variable exported for another tool
    (for example a read-only MONGODB_URI in ~/.zshrc) cannot silently redirect the agent.
    Variables missing from .env still fall back to the shell environment."""

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings,
                                   dotenv_settings, file_secret_settings):
        return init_settings, dotenv_settings, env_settings, file_secret_settings


def shell_overrides(env_file: str | None = None) -> list[str]:
    """Names (never values) of variables set both in the shell and in .env with different values."""
    env_file = ENV_FILE if env_file is None else env_file
    if not env_file or not Path(env_file).is_file():
        return []
    from dotenv import dotenv_values
    file_vals = dotenv_values(env_file)
    return sorted(k for k, v in file_vals.items()
                  if k in os.environ and v is not None and os.environ[k] != v)


class AgentSecurityConfig(_DotenvFirst):
    model_config = SettingsConfigDict(env_prefix="AGENT_", env_file=".env", extra="ignore")

    env: Literal["dev", "qa", "prod"] = "dev"
    enable_calendar_write: bool = False
    enable_email_draft: bool = False   # creates Gmail drafts only; the agent never sends email
    dry_run_mode: bool = True
    allowed_recipient_domains: list[str] = Field(default_factory=lambda: [SYNTHETIC_DOMAIN])
    user_timezone: str = "UTC"
    prod_live_write_confirm: str = ""
    approval_ttl_seconds: int = Field(default=120, ge=10, le=900)
    max_graph_steps: int = Field(default=20, ge=4, le=60)
    max_history_messages: int = Field(default=30, ge=6, le=200)
    max_drafts_per_day: int = Field(default=10, ge=1, le=100)
    max_events_per_day: int = Field(default=10, ge=1, le=100)

    @field_validator("allowed_recipient_domains")
    @classmethod
    def _normalise_domains(cls, v: list[str]) -> list[str]:
        out = set()
        for raw in v:
            d = raw.strip().lower().lstrip("@")
            if not d or "." not in d or any(c in d for c in "*/ ,;<>"):
                raise ValueError(f"Invalid allowlist entry: {raw!r} (exact domains only, no wildcards)")
            out.add(d)
        return sorted(out)

    @field_validator("user_timezone")
    @classmethod
    def _check_timezone(cls, v: str) -> str:
        ZoneInfo(v)  # raises for unknown zones
        return v

    @model_validator(mode="after")
    def _enforce_invariants(self):
        live = not self.dry_run_mode
        has_real_domain = any(d != SYNTHETIC_DOMAIN for d in self.allowed_recipient_domains)
        if live and self.env in {"dev", "qa"}:
            raise ValueError("SECURITY: dev/qa must run with AGENT_DRY_RUN_MODE=true")
        if live and self.env == "prod":
            if self.prod_live_write_confirm != LIVE_WRITE_PHRASE:
                raise ValueError(
                    "SECURITY: live writes in prod need AGENT_PROD_LIVE_WRITE_CONFIRM="
                    + LIVE_WRITE_PHRASE
                )
            if self.enable_email_draft and not has_real_domain:
                raise ValueError("SECURITY: live email drafts in prod need a real allowlisted domain")
        return self


class InfraConfig(_DotenvFirst):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    llm_base_url: str
    llm_api_key: SecretStr
    llm_allowed_hosts: list[str]
    primary_model: str
    fallback_model: str
    fallback_base_url: str | None = None
    fallback_api_key: SecretStr | None = None
    llm_deny_data_collection: bool = True   # OpenRouter provider.data_collection=deny
    mongodb_uri: SecretStr
    mongodb_db_name: str = "workspace_agent"
    checkpoint_retention_hours: int = Field(default=24, ge=1, le=720)
    audit_retention_days: int = Field(default=365, ge=30, le=3650)
    ledger_retention_days: int = Field(default=7, ge=1, le=90)
    google_credentials_path: str = ".secrets/credentials.json"
    google_token_path: str = ".secrets/token.json"

    @model_validator(mode="after")
    def _llm_egress_allowlist(self):
        allowed = {h.strip().lower() for h in self.llm_allowed_hosts}
        for url in filter(None, [self.llm_base_url, self.fallback_base_url]):
            u = urlparse(url)
            local = u.hostname in {"localhost", "127.0.0.1"}
            if u.scheme != "https" and not local:
                raise ValueError(f"LLM endpoint must use https: {url}")
            if (u.hostname or "").lower() not in allowed:
                raise ValueError(f"LLM host {u.hostname!r} is not in LLM_ALLOWED_HOSTS")
        return self

    @model_validator(mode="after")
    def _ledger_outlives_checkpoints(self):
        # A resumed thread must never find its idempotency record already expired.
        if self.ledger_retention_days * 24 <= self.checkpoint_retention_hours:
            raise ValueError("LEDGER_RETENTION_DAYS must be longer than CHECKPOINT_RETENTION_HOURS")
        return self


def check_legacy_flags(env_file: str | None) -> None:
    """Fail loudly if the pre-drafts flag name is still configured, instead of silently ignoring it."""
    present = LEGACY_EMAIL_FLAG in os.environ
    if not present and env_file and Path(env_file).is_file():
        from dotenv import dotenv_values
        present = LEGACY_EMAIL_FLAG in dotenv_values(env_file)
    if present:
        raise ValueError(f"{LEGACY_EMAIL_FLAG} is no longer supported: rename it to AGENT_ENABLE_EMAIL_DRAFT")


@lru_cache(maxsize=1)
def get_security_cfg() -> AgentSecurityConfig:
    check_legacy_flags(ENV_FILE)
    return AgentSecurityConfig(_env_file=ENV_FILE)


@lru_cache(maxsize=1)
def get_infra_cfg() -> InfraConfig:
    return InfraConfig(_env_file=ENV_FILE)
