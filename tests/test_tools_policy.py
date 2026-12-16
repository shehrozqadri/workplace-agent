import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from src import tools


def _no_interrupt(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("interrupt reached for a request that policy must block")
    monkeypatch.setattr(tools, "interrupt", boom)


def test_domain_block_happens_before_interrupt(monkeypatch):
    monkeypatch.setenv("AGENT_ENABLE_EMAIL_DRAFT", "true")
    _no_interrupt(monkeypatch)
    out = tools.create_draft.invoke({"to": "x@outlook.com", "subject": "hello", "body": "hello world"})
    assert out.startswith("BLOCKED_BY_POLICY")


def test_draft_disabled_by_default(monkeypatch):
    _no_interrupt(monkeypatch)
    out = tools.create_draft.invoke({"to": "a@acme-test.org", "subject": "hello", "body": "hello world"})
    assert out == "BLOCKED_BY_POLICY: Email drafts are disabled."


def test_daily_draft_cap_blocks_before_interrupt(monkeypatch):
    monkeypatch.setenv("AGENT_ENABLE_EMAIL_DRAFT", "true")
    monkeypatch.setenv("AGENT_MAX_DRAFTS_PER_DAY", "2")
    monkeypatch.setenv("AGENT_ALLOWED_RECIPIENT_DOMAINS", '["acme-test.org"]')
    monkeypatch.setattr(tools.store, "count_today", lambda events: 2)
    _no_interrupt(monkeypatch)
    out = tools.create_draft.invoke({"to": "a@acme-test.org", "subject": "hello", "body": "hello world"})
    assert out == "BLOCKED_BY_POLICY: daily draft limit reached."


def test_daily_event_cap_blocks_before_interrupt(monkeypatch):
    monkeypatch.setenv("AGENT_ENABLE_CALENDAR_WRITE", "true")
    monkeypatch.setattr(tools.store, "count_today", lambda events: 10)
    _no_interrupt(monkeypatch)
    out = tools.create_event.invoke({"summary": "Sync", "start_iso": "2099-01-01T10:00:00+00:00",
                                     "end_iso": "2099-01-01T11:00:00+00:00"})
    assert out == "BLOCKED_BY_POLICY: daily calendar event limit reached."


@pytest.mark.parametrize("exc", [TimeoutError("t"), ConnectionError("c")])
def test_network_errors_become_safe_results(exc):
    @tools._safe
    def flaky():
        raise exc
    assert flaky().startswith("NETWORK_ERROR")


def test_interrupt_signal_is_not_swallowed():
    from langgraph.errors import GraphInterrupt

    @tools._safe
    def pauses():
        raise GraphInterrupt(())
    with pytest.raises(GraphInterrupt):
        pauses()


def test_no_send_call_exists():
    """R9: gmail.compose would permit drafts.send; the code must never call any send method."""
    src = Path(tools.__file__).read_text()
    assert not re.search(r"\.send\s*\(", src)
    assert "gmail.send" not in src


def test_subject_header_injection_rejected():
    with pytest.raises(ValidationError):
        tools.DraftEmailInput(to="a@example.invalid", subject="hi\nBcc: evil@x.com", body="hello world")


def test_event_end_before_start_rejected():
    with pytest.raises(ValidationError):
        tools.CreateEventInput(summary="Sync", start_iso="2099-01-01T10:00:00+00:00",
                               end_iso="2099-01-01T09:00:00+00:00")
