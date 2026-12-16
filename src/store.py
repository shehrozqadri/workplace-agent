"""MongoDB access: client, indexes, audit log, send ledger and the checkpoint retention sweeper."""
import logging
import threading
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from bson import ObjectId
from pymongo import ASCENDING, MongoClient
from pymongo.errors import DuplicateKeyError

from src.config import get_infra_cfg

log = logging.getLogger("agent.store")
CHECKPOINTS = "checkpoints"
WRITES = "checkpoint_writes"


@lru_cache(maxsize=1)
def client() -> MongoClient:
    return MongoClient(get_infra_cfg().mongodb_uri.get_secret_value(), tz_aware=True,
                       serverSelectionTimeoutMS=5000, connectTimeoutMS=5000,
                       socketTimeoutMS=20000, retryWrites=True, appname="workspace-agent")


def db():
    return client()[get_infra_cfg().mongodb_db_name]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_indexes() -> None:
    d, infra = db(), get_infra_cfg()
    d.send_ledger.create_index("key", unique=True)
    d.send_ledger.create_index("expire_at", expireAfterSeconds=0)
    d.audit_log.create_index([("ts", ASCENDING)], expireAfterSeconds=infra.audit_retention_days * 86400)
    d.audit_log.create_index("thread_id")
    d.audit_log.create_index([("event", ASCENDING), ("ts", ASCENDING)])   # daily caps


def count_today(events: list[str]) -> int:
    """Number of audit rows with one of `events` since 00:00 UTC today. Raises if the store is
    down, so the daily cap fails closed."""
    start = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    return db().audit_log.count_documents({"event": {"$in": events}, "ts": {"$gte": start}})


def audit(event: str, **fields) -> None:
    """Metadata and hashes only, never message bodies. Raises if the store is down, so callers
    performing writes fail closed (no audit record, no action)."""
    db().audit_log.insert_one({"ts": _now(), "event": event, **fields})


# ---- action ledger: at-most-once effects across crashes and resumes ------------------------
# Expiry is LEDGER_RETENTION_DAYS, which config forces to outlive checkpoint retention.
def claim_send(key: str) -> str:
    """Return 'claimed', 'already_sent' or 'in_doubt'."""
    days = get_infra_cfg().ledger_retention_days
    try:
        db().send_ledger.insert_one({"key": key, "status": "pending", "ts": _now(),
                                     "expire_at": _now() + timedelta(days=days)})
        return "claimed"
    except DuplicateKeyError:
        doc = db().send_ledger.find_one({"key": key}) or {}
        return "already_sent" if doc.get("status") == "sent" else "in_doubt"


def mark_sent(key: str, message_id: str) -> None:
    db().send_ledger.update_one({"key": key}, {"$set": {"status": "sent", "message_id": message_id}})


def release_claim(key: str) -> None:
    """Only for definitive pre-send failures (4xx). Never release when the outcome is unknown."""
    db().send_ledger.delete_one({"key": key, "status": "pending"})


# ---- checkpoint retention --------------------------------------------------------------------
def sweep_checkpoints(now: datetime | None = None) -> int:
    """Delete every checkpoint and pending write of threads idle longer than the retention window.
    Idle time comes from the newest document's ObjectId timestamp, which does not depend on any
    field the checkpointer library may or may not write. Whole threads go together, so an active
    thread (including one awaiting approval) is never cut in half."""
    now = now or _now()
    cutoff = ObjectId.from_datetime(now - timedelta(hours=get_infra_cfg().checkpoint_retention_hours))
    d = db()
    newest: dict = {}
    for coll in (CHECKPOINTS, WRITES):
        for g in d[coll].aggregate([{"$group": {"_id": "$thread_id", "last": {"$max": "$_id"}}}]):
            newest[g["_id"]] = max(newest.get(g["_id"], g["last"]), g["last"])
    stale = [t for t, oid in newest.items() if oid < cutoff]
    removed = 0
    for coll in (CHECKPOINTS, WRITES):
        removed += d[coll].delete_many({"thread_id": {"$in": stale}}).deleted_count
    return removed


def start_sweeper(interval_seconds: int = 900) -> threading.Event:
    stop = threading.Event()

    def loop() -> None:
        while not stop.is_set():
            try:
                n = sweep_checkpoints()
                if n:
                    log.info("sweeper removed_docs=%d", n)
            except Exception:  # keep the daemon alive; exc type is logged by the formatter
                log.exception("sweeper_failed")
            stop.wait(interval_seconds)

    threading.Thread(target=loop, name="checkpoint-sweeper", daemon=True).start()
    return stop
