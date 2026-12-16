"""Run against a DEV database only: python -m scripts.verify_retention
Proves the sweeper removes idle threads from BOTH collections and keeps active ones."""
from datetime import datetime, timedelta, timezone

from bson import ObjectId

from src import store
from src.config import get_infra_cfg, get_security_cfg

assert get_security_cfg().env == "dev", "refuse to run outside dev"
d, hours = store.db(), get_infra_cfg().checkpoint_retention_hours
old = ObjectId.from_datetime(datetime.now(timezone.utc) - timedelta(hours=hours + 2))
for coll in (store.CHECKPOINTS, store.WRITES):
    d[coll].insert_one({"_id": old, "thread_id": "selftest_idle"})
    d[coll].insert_one({"thread_id": "selftest_active"})
removed = store.sweep_checkpoints()
assert d[store.CHECKPOINTS].count_documents({"thread_id": "selftest_idle"}) == 0
assert d[store.WRITES].count_documents({"thread_id": "selftest_idle"}) == 0
assert d[store.CHECKPOINTS].count_documents({"thread_id": "selftest_active"}) == 1
for coll in (store.CHECKPOINTS, store.WRITES):
    d[coll].delete_many({"thread_id": {"$regex": "^selftest_"}})
print(f"OK: sweeper removed {removed} idle docs and kept the active thread")
