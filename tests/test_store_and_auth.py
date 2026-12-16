import json
from types import SimpleNamespace

import mongomock
import pytest

from src import google_auth, store


@pytest.fixture
def fake_db(monkeypatch):
    d = mongomock.MongoClient().db
    d.send_ledger.create_index("key", unique=True)
    monkeypatch.setattr(store, "db", lambda: d)
    return d


def test_send_ledger_is_at_most_once(fake_db):
    assert store.claim_send("k") == "claimed"
    assert store.claim_send("k") == "in_doubt"        # crashed mid-send: never auto-resend
    store.mark_sent("k", "m1")
    assert store.claim_send("k") == "already_sent"


def test_ledger_outlives_checkpoint_retention(fake_db):
    from datetime import timedelta
    store.claim_send("k2")
    doc = fake_db.send_ledger.find_one({"key": "k2"})
    assert doc["expire_at"] - doc["ts"] >= timedelta(days=7) - timedelta(seconds=5)


def test_count_today_only_counts_today(fake_db):
    from datetime import timedelta
    fake_db.audit_log.insert_one({"event": "draft_approved", "ts": store._now()})
    fake_db.audit_log.insert_one({"event": "draft_approved", "ts": store._now() - timedelta(days=2)})
    fake_db.audit_log.insert_one({"event": "calendar_approved", "ts": store._now()})
    assert store.count_today(["draft_approved"]) == 1


def test_required_scopes_never_include_send():
    cfg = SimpleNamespace(enable_calendar_write=True, enable_email_draft=True)
    scopes = google_auth.required_scopes(cfg)
    assert google_auth.GMAIL_COMPOSE in scopes and len(scopes) == 4
    assert not any(s.endswith("gmail.send") for s in scopes)


def test_scope_drift_forces_reauth(tmp_path):
    token = tmp_path / "token.json"
    token.write_text(json.dumps({"scopes": [google_auth.CAL_RO, google_auth.GMAIL_RO,
                                                    google_auth.GMAIL_COMPOSE]}))
    infra = SimpleNamespace(google_token_path=str(token))
    cfg = SimpleNamespace(enable_calendar_write=False, enable_email_draft=False)
    assert google_auth._load(cfg, infra) is None      # token is broader than needed
