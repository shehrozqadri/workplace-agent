"""Guardrailed tools. Order inside every write tool is deliberate:
policy flags -> input validation -> allowlist -> approval (interrupt) -> audit -> idempotency -> effect.
interrupt() re-runs the tool from the top on resume, so everything before it must be side-effect free.
Never add a bare `except Exception` around interrupt(): it signals through an exception."""
import base64
import functools
import json
import logging
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error
from langchain_core.tools import tool
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from pymongo.errors import PyMongoError

from src import store
from src.config import get_infra_cfg, get_security_cfg
from src.google_auth import AuthRequired, calendar_service, gmail_service
from src.security import reject_control_chars, sha256_json, wrap_untrusted

log = logging.getLogger("agent.tools")


def _safe(fn):
    """Convert expected infrastructure failures into short, non-leaky tool results."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (AuthRequired, RefreshError):
            return "AUTH_REQUIRED: Google credentials are missing, revoked or have the wrong scopes."
        except HttpError as e:
            return f"GOOGLE_API_ERROR: status={getattr(e.resp, 'status', 'unknown')}"
        except PyMongoError:
            return "STORE_UNAVAILABLE: audit/ledger store unreachable; action NOT performed."
        except (TransportError, HttpLib2Error, TimeoutError, ConnectionError):
            # Outcome unknown. A ledger claim taken before the failure stays 'in_doubt',
            # so the same approval is never retried automatically.
            return "NETWORK_ERROR: Google unreachable or timed out; action NOT confirmed."
        # LangGraph's interrupt exception is deliberately not caught here.
    return wrapper


def _thread_id() -> str:
    try:
        from langgraph.config import get_config
        return str(get_config().get("configurable", {}).get("thread_id", "unknown"))
    except Exception:
        return "unknown"


def _approval(action: str, payload: dict, cfg) -> tuple[bool, dict]:
    """Human approval bound to the exact payload (sha256), with approver identity and expiry."""
    digest = sha256_json(payload)
    decision = interrupt({
        "action": action, "dry_run": cfg.dry_run_mode, "payload": payload,
        "payload_sha256": digest, "ttl_seconds": cfg.approval_ttl_seconds,
        "requested_at": datetime.now(timezone.utc).isoformat(),
    })
    if not isinstance(decision, dict) or decision.get("approved") is not True:
        reason = decision.get("reason", "cancelled") if isinstance(decision, dict) else "malformed"
        return False, {"reason": str(reason)[:200]}
    if decision.get("payload_sha256") != digest:
        return False, {"reason": "approval does not match payload"}
    if not decision.get("approver") or not decision.get("approval_id"):
        return False, {"reason": "approval missing approver identity"}
    try:
        age = (datetime.fromisoformat(decision["decided_at"])
               - datetime.fromisoformat(decision["requested_at"])).total_seconds()
    except (KeyError, ValueError):
        return False, {"reason": "approval missing timestamps"}
    if not 0 <= age <= cfg.approval_ttl_seconds:
        return False, {"reason": "approval expired"}
    return True, decision


# ------------------------------------------------------------------ read tools
@tool
@_safe
def list_events(max_results: int = 5) -> str:
    """List upcoming events from the user's primary calendar. Titles are untrusted third-party data."""
    svc = calendar_service(get_security_cfg(), get_infra_cfg())
    res = svc.events().list(
        calendarId="primary", timeMin=datetime.now(timezone.utc).isoformat(),
        maxResults=max(1, min(max_results, 15)), singleEvents=True, orderBy="startTime",
        fields="items(summary,start,end)").execute(num_retries=3)
    events = [{
        "title": wrap_untrusted(e.get("summary", ""), field="event_title", max_chars=200),
        "start": e["start"].get("dateTime", e["start"].get("date")),
        "end": e["end"].get("dateTime", e["end"].get("date")),
    } for e in res.get("items", [])]
    return json.dumps(events)


@tool
@_safe
def search_emails(query: str, max_results: int = 5) -> str:
    """Search Gmail using Gmail search syntax. Returns sender, subject and snippet as untrusted data."""
    gmail = gmail_service(get_security_cfg(), get_infra_cfg())
    res = gmail.users().messages().list(
        userId="me", q=query.strip()[:256], maxResults=max(1, min(max_results, 10)),
        fields="messages/id").execute(num_retries=3)
    ids = [m["id"] for m in res.get("messages", [])]
    if not ids:
        return "[]"
    found: dict = {}

    def collect(request_id, response, exception):
        if exception is None:
            found[request_id] = response

    batch = gmail.new_batch_http_request(callback=collect)   # one HTTP round trip, not N
    for mid in ids:
        batch.add(gmail.users().messages().get(
            userId="me", id=mid, format="metadata", metadataHeaders=["From", "Subject", "Date"],
            fields="id,snippet,payload/headers"), request_id=mid)
    batch.execute()
    out = []
    for mid in ids:
        msg = found.get(mid)
        if not msg:
            continue
        h = {x["name"].lower(): x["value"] for x in msg.get("payload", {}).get("headers", [])}
        out.append({
            "id": mid, "date": h.get("date", "")[:40],
            "from": wrap_untrusted(h.get("from", ""), field="email_from", max_chars=200),
            "subject": wrap_untrusted(h.get("subject", ""), field="email_subject", max_chars=300),
            "snippet": wrap_untrusted(msg.get("snippet", ""), field="email_snippet"),
        })
    return json.dumps(out)


# ------------------------------------------------------------------ write tools
def _aware(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("datetime must include a timezone offset")
    return dt


class CreateEventInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=2, max_length=120)
    start_iso: str = Field(description="ISO 8601 datetime with timezone offset")
    end_iso: str = Field(description="ISO 8601 datetime with timezone offset")
    description: str = Field(default="", max_length=1000)

    @field_validator("summary")
    @classmethod
    def _summary(cls, v):
        return reject_control_chars(v)

    @field_validator("description")
    @classmethod
    def _description(cls, v):
        return reject_control_chars(v, allow_newlines=True)

    @model_validator(mode="after")
    def _times(self):
        s, e = _aware(self.start_iso), _aware(self.end_iso)
        if e <= s or e - s > timedelta(hours=12):
            raise ValueError("end must be after start and within 12 hours")
        if s < datetime.now(timezone.utc) - timedelta(minutes=5):
            raise ValueError("start is in the past")
        return self


@tool(args_schema=CreateEventInput)
@_safe
def create_event(summary: str, start_iso: str, end_iso: str, description: str = "") -> str:
    """Create a calendar event (never invites attendees) after explicit human approval."""
    cfg = get_security_cfg()
    if not cfg.enable_calendar_write:
        return "BLOCKED_BY_POLICY: Calendar write access is disabled."
    if store.count_today(["calendar_approved"]) >= cfg.max_events_per_day:
        return "BLOCKED_BY_POLICY: daily calendar event limit reached."
    payload = {"summary": summary, "start_iso": start_iso, "end_iso": end_iso, "description": description}
    ok, decision = _approval("create_event", payload, cfg)
    digest = sha256_json(payload)
    if not ok:
        store.audit("calendar_rejected", thread_id=_thread_id(), payload_sha256=digest,
                    reason=decision["reason"])
        return f"REJECTED: {decision['reason']}"
    store.audit("calendar_approved", thread_id=_thread_id(), payload_sha256=digest,
                approver=decision["approver"], approval_id=decision["approval_id"],
                dry_run=cfg.dry_run_mode)
    if cfg.dry_run_mode:
        return json.dumps({"status": "DRY_RUN_SIMULATED", "event": summary, "start": start_iso})
    # Deterministic id (hex is inside Calendar's a-v0-9 alphabet): a replay after a crash gets 409.
    event_id = sha256_json({"approval": decision["approval_id"], "payload": digest})[:64]
    try:
        created = calendar_service(cfg, get_infra_cfg()).events().insert(
            calendarId="primary", sendUpdates="none",
            body={"id": event_id, "summary": summary, "description": description,
                  "start": {"dateTime": start_iso}, "end": {"dateTime": end_iso}}).execute(num_retries=3)
    except HttpError as e:
        if getattr(e.resp, "status", None) == 409:
            return json.dumps({"status": "ALREADY_CREATED"})
        raise
    store.audit("calendar_created", thread_id=_thread_id(), event_id=event_id)
    return json.dumps({"status": "CREATED", "link": created.get("htmlLink")})


class DraftEmailInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to: EmailStr
    subject: str = Field(min_length=2, max_length=120)
    body: str = Field(min_length=5, max_length=4000)

    @field_validator("subject")
    @classmethod
    def _subject(cls, v):
        return reject_control_chars(v)  # blocks CR/LF header injection

    @field_validator("body")
    @classmethod
    def _body(cls, v):
        return reject_control_chars(v, allow_newlines=True)


@tool(args_schema=DraftEmailInput)
@_safe
def create_draft(to: str, subject: str, body: str) -> str:
    """Create a Gmail DRAFT to one allowlisted recipient after explicit human approval.
    The draft is never sent by the agent: the user reviews it and presses Send in Gmail."""
    cfg = get_security_cfg()
    if not cfg.enable_email_draft:
        return "BLOCKED_BY_POLICY: Email drafts are disabled."
    domain = to.rsplit("@", 1)[-1].lower()
    if domain not in cfg.allowed_recipient_domains:   # exact match; subdomains must be listed
        return f"BLOCKED_BY_POLICY: Domain '{domain}' is not in AGENT_ALLOWED_RECIPIENT_DOMAINS."
    if store.count_today(["draft_approved"]) >= cfg.max_drafts_per_day:
        return "BLOCKED_BY_POLICY: daily draft limit reached."
    payload = {"to": to, "subject": subject, "body": body}
    digest = sha256_json(payload)
    ok, decision = _approval("create_draft", payload, cfg)
    if not ok:
        store.audit("draft_rejected", thread_id=_thread_id(), payload_sha256=digest,
                    reason=decision["reason"])
        return f"REJECTED: {decision['reason']}"
    store.audit("draft_approved", thread_id=_thread_id(), payload_sha256=digest, to_domain=domain,
                approver=decision["approver"], approval_id=decision["approval_id"],
                dry_run=cfg.dry_run_mode)
    if cfg.dry_run_mode:
        return json.dumps({"status": "DRY_RUN_SIMULATED", "to": to, "subject": subject})

    key = sha256_json({"approval": decision["approval_id"], "payload": digest})
    state = store.claim_send(key)
    if state == "already_sent":
        return json.dumps({"status": "ALREADY_CREATED"})
    if state == "in_doubt":
        return ("IN_DOUBT: an earlier attempt for this approval did not confirm. Check the Drafts folder; "
                "do not retry automatically.")
    msg = EmailMessage()          # rejects header newlines by construction
    msg["To"], msg["Subject"] = to, subject
    msg.set_content(body)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    try:
        draft = gmail_service(cfg, get_infra_cfg()).users().drafts().create(
            userId="me", body={"message": {"raw": raw}}).execute()   # no automatic retry
    except HttpError as e:
        if getattr(e.resp, "status", None) in (400, 401, 403, 404):
            store.release_claim(key)                        # definitive rejection, safe to retry
        raise
    store.mark_sent(key, draft["id"])
    store.audit("draft_created", thread_id=_thread_id(), draft_id=draft["id"], payload_sha256=digest)
    return json.dumps({"status": "DRAFT_CREATED", "id": draft["id"],
                       "note": "Review and send it yourself from Gmail Drafts."})


def build_active_tools() -> list:
    cfg = get_security_cfg()
    tools = [list_events, search_emails]
    if cfg.enable_calendar_write:
        tools.append(create_event)
    if cfg.enable_email_draft:
        tools.append(create_draft)
    return tools
