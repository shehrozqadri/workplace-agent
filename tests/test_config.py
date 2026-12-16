import pytest
from pydantic import ValidationError

from src.config import LIVE_WRITE_PHRASE, AgentSecurityConfig


def make(monkeypatch, **env):
    for k, v in env.items():
        monkeypatch.setenv(f"AGENT_{k}", v)
    return AgentSecurityConfig(_env_file=None)


def test_defaults_are_read_only_dry_run(monkeypatch):
    c = make(monkeypatch)
    assert c.dry_run_mode and not c.enable_email_draft and not c.enable_calendar_write


def test_dev_cannot_go_live(monkeypatch):
    with pytest.raises(ValidationError):
        make(monkeypatch, ENV="dev", DRY_RUN_MODE="false")


def test_prod_live_needs_phrase_and_real_domain(monkeypatch):
    with pytest.raises(ValidationError):
        make(monkeypatch, ENV="prod", DRY_RUN_MODE="false")
    with pytest.raises(ValidationError):
        make(monkeypatch, ENV="prod", DRY_RUN_MODE="false", ENABLE_EMAIL_DRAFT="true",
             PROD_LIVE_WRITE_CONFIRM=LIVE_WRITE_PHRASE)
    c = make(monkeypatch, ENV="prod", DRY_RUN_MODE="false", ENABLE_EMAIL_DRAFT="true",
             PROD_LIVE_WRITE_CONFIRM=LIVE_WRITE_PHRASE, ALLOWED_RECIPIENT_DOMAINS='["Company.com"]')
    assert c.allowed_recipient_domains == ["company.com"]


def test_wildcard_domains_rejected(monkeypatch):
    with pytest.raises(ValidationError):
        make(monkeypatch, ALLOWED_RECIPIENT_DOMAINS='["*.com"]')


def test_legacy_send_flag_is_rejected(monkeypatch, tmp_path):
    from src.config import check_legacy_flags
    env = tmp_path / ".env"
    env.write_text("AGENT_ENABLE_EMAIL_SEND=true\n")
    with pytest.raises(ValueError, match="AGENT_ENABLE_EMAIL_DRAFT"):
        check_legacy_flags(str(env))
    env.write_text("AGENT_ENABLE_EMAIL_DRAFT=true\n")
    check_legacy_flags(str(env))   # no error


def test_ledger_must_outlive_checkpoints(monkeypatch):
    from src.config import InfraConfig
    monkeypatch.setenv("CHECKPOINT_RETENTION_HOURS", "48")
    monkeypatch.setenv("LEDGER_RETENTION_DAYS", "2")
    with pytest.raises(ValidationError):
        InfraConfig(_env_file=None)


def test_tests_do_not_read_dotenv():
    from src import config
    assert config.ENV_FILE is None


def test_dotenv_wins_over_shell_and_conflict_is_reported(monkeypatch, tmp_path):
    from src.config import InfraConfig, shell_overrides
    env = tmp_path / ".env"
    env.write_text("MONGODB_URI=mongodb://app:x@127.0.0.1:1/db\n")
    monkeypatch.setenv("MONGODB_URI", "mongodb://readonly:y@127.0.0.1:1/db")
    cfg = InfraConfig(_env_file=str(env))
    assert cfg.mongodb_uri.get_secret_value().startswith("mongodb://app:")
    assert shell_overrides(str(env)) == ["MONGODB_URI"]


def test_shell_used_when_missing_from_dotenv(monkeypatch, tmp_path):
    from src.config import InfraConfig
    env = tmp_path / ".env"
    env.write_text("MONGODB_DB_NAME=from_file\n")
    cfg = InfraConfig(_env_file=str(env))
    assert cfg.mongodb_db_name == "from_file"
    assert cfg.llm_api_key.get_secret_value() == "test-dummy-key"   # only in the shell
