"""Google credentials. Lazy, least-privilege, exact-scope. No browser flow at runtime."""
import json
import os
import threading
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

CAL_RO = "https://www.googleapis.com/auth/calendar.readonly"
GMAIL_RO = "https://www.googleapis.com/auth/gmail.readonly"
CAL_WRITE = "https://www.googleapis.com/auth/calendar.events"
# Drafts only. gmail.compose technically also allows drafts.send; no code path calls it
# (asserted by tests/test_tools_policy.py). gmail.send is never requested.
GMAIL_COMPOSE = "https://www.googleapis.com/auth/gmail.compose"

_lock = threading.Lock()
_creds = None


class AuthRequired(RuntimeError):
    pass


def required_scopes(cfg) -> list[str]:
    scopes = [CAL_RO, GMAIL_RO]
    if cfg.enable_calendar_write:
        scopes.append(CAL_WRITE)
    if cfg.enable_email_draft:
        scopes.append(GMAIL_COMPOSE)
    return sorted(scopes)


def write_private(path: str, data: str) -> None:
    """Atomic write with 0600 permissions inside a 0700 directory."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)
    os.replace(tmp, p)
    os.chmod(p, 0o600)


def _load(cfg, infra):
    p = Path(infra.google_token_path)
    if not p.exists():
        return None
    info = json.loads(p.read_text())
    if set(info.get("scopes") or []) != set(required_scopes(cfg)):
        return None  # drift in either direction: widened OR narrowed -> force re-consent
    return Credentials.from_authorized_user_info(info, scopes=required_scopes(cfg))


def get_credentials(cfg, infra) -> Credentials:
    global _creds
    with _lock:
        creds = _creds or _load(cfg, infra)
        if creds is None:
            raise AuthRequired("Missing token or scope mismatch. Run: python -m src.bootstrap_auth")
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                creds.refresh(Request())  # RefreshError propagates if the grant was revoked
                write_private(infra.google_token_path, creds.to_json())
            else:
                raise AuthRequired("Token invalid. Run: python -m src.bootstrap_auth")
        _creds = creds
        return creds


# googleapiclient services wrap httplib2, which is NOT thread-safe: build one per call.
def calendar_service(cfg, infra):
    return build("calendar", "v3", credentials=get_credentials(cfg, infra), cache_discovery=False)


def gmail_service(cfg, infra):
    return build("gmail", "v1", credentials=get_credentials(cfg, infra), cache_discovery=False)
