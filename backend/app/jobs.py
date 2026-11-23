"""Maintenance jobs (ARCHITECTURE section 7). `python -m app.jobs [--loop SECONDS]`."""
import argparse
import json
import logging
import os
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import psycopg
from psycopg.rows import dict_row
from pymongo import MongoClient

log = logging.getLogger("jobs")

# Mongo collection -> keys that must point at a PostgreSQL row.
MONGO_KEYS = {
    "timer_pings": ["emp_id", "task_id"],
    "activity_events": ["emp_id", "task_id", "entry_id"],
    "edit_history": ["entry_id", "emp_id", "edited_by"],
    "task_comments": ["task_id", "entry_id", "emp_id"],
}
PG_TARGET = {"emp_id": ("employees", "emp_id"), "edited_by": ("employees", "emp_id"),
             "task_id": ("tasks", "task_id"), "entry_id": ("timesheets", "entry_id")}


def _ser(o):
    if isinstance(o, Decimal):
        return float(o)
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    return str(o)


def write_json(name, obj):
    path = os.path.join(os.environ.get("EXPORT_DIR", "/exports"), name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(obj, f, default=_ser, indent=2)
    os.replace(path + ".tmp", path)  # the API never reads a half-written file


def pg():
    return psycopg.connect(os.environ["PG_ADMIN_DSN"], autocommit=True, row_factory=dict_row)


def verify():
    with pg() as conn:
        row = conn.execute("SELECT * FROM fn_verify_ledger()").fetchone()
    if not row["ok"]:
        log.error("LEDGER VERIFICATION FAILED: %s", row)
    return row


def digest():
    latest = os.path.join(os.environ.get("EXPORT_DIR", "/exports"), "ledger_digest_latest.json")
    prev = None
    if os.path.exists(latest):
        with open(latest) as f:
            prev = json.load(f)
    with pg() as conn:
        row = conn.execute("SELECT * FROM fn_ledger_digest()").fetchone()
        kept = prev and prev.get("latest_block_id") and conn.execute(
            "SELECT record_hash FROM ledger_blocks WHERE block_id = %s", (prev["latest_block_id"],)).fetchone()
    row["latest_hash"] = row["latest_hash"].strip() if row["latest_hash"] else None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    write_json(f"digests/ledger_digest_{stamp}.json", row)
    # Never overwrite the evidence: if the chain lost or changed the last exported block,
    # keep the previous digest as "latest" so the API keeps reporting the inconsistency.
    if prev and prev.get("latest_block_id") and (
            not kept or kept["record_hash"].strip() != prev["latest_hash"] or row["block_count"] < prev["block_count"]):
        log.error("LEDGER DIGEST MISMATCH: previous export %s, now %s", prev, row)
        raise RuntimeError("ledger lost or changed blocks since the last exported digest")
    write_json("ledger_digest_latest.json", row)
    return row


def reconcile():
    db = MongoClient(os.environ["MONGO_URI"])["chronoledger"]
    orphans = {}
    with pg() as conn:
        for coll, keys in MONGO_KEYS.items():
            for key in keys:
                # shortcut: distinct() must fit one 16MB reply, ~1M ids; upgrade to a $group cursor beyond that
                ids = [i for i in db[coll].distinct(key) if i is not None]
                table, col = PG_TARGET[key]
                known = {r[col] for r in conn.execute(f"SELECT {col} FROM {table} WHERE {col} = ANY(%s)", (ids,))}
                orphans.setdefault(coll, {})[key] = sorted(set(ids) - known)
        tracked = set(db.timer_pings.distinct("emp_id", {"ts": {"$gte": datetime.now(timezone.utc) - timedelta(days=7)}}))
        gaps = [r for r in conn.execute(
            "SELECT t.emp_id, e.name, count(*) AS entries, sum(t.hours) AS hours FROM timesheets t "
            "JOIN employees e USING (emp_id) WHERE t.status IN ('submitted','approved') "
            "AND t.work_date >= current_date - 7 GROUP BY t.emp_id, e.name ORDER BY t.emp_id")
            if r["emp_id"] not in tracked]
    result = {"checked_at": datetime.now(timezone.utc), "orphans": orphans, "tracking_gaps": gaps}
    write_json("reconciliation_latest.json", result)
    return {"orphan_ids": sum(len(v) for c in orphans.values() for v in c.values()), "tracking_gaps": len(gaps)}


def score():
    from app import ml
    return ml.score()


def archive():
    today = date.today()
    if today.day != 1 or today.month not in (1, 4, 7, 10):
        return {"skipped": "not the first day of a quarter"}
    with pg() as conn:
        return {"archived": conn.execute("SELECT fn_archive_risk_scores(now() - interval '180 days') AS n").fetchone()["n"]}


def refresh_analytics():
    with pg() as conn:
        conn.execute("SELECT fn_refresh_analytics()")
    return {"refreshed": True}


def run_all():
    summary = {"started_at": datetime.now(timezone.utc), "steps": {}}
    for fn in (verify, digest, reconcile, score, archive, refresh_analytics):
        try:
            summary["steps"][fn.__name__] = {"ok": True, "result": fn()}
        except Exception as e:
            log.exception("job %s failed", fn.__name__)
            summary["steps"][fn.__name__] = {"ok": False, "error": repr(e)}
    summary["finished_at"] = datetime.now(timezone.utc)
    write_json("jobs_latest.json", summary)
    return summary


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", type=int, default=0, help="repeat every N seconds")
    ap.add_argument("--refresh", type=int, default=60, help="analytics snapshot refresh interval in --loop mode")
    args = ap.parse_args()
    last = None
    while True:
        if last is None or time.monotonic() - last >= args.loop:
            last = time.monotonic()
            s = run_all()
            log.info("jobs done: %s", {k: v["ok"] for k, v in s["steps"].items()})
        else:
            try:
                refresh_analytics()
            except Exception:
                log.exception("analytics refresh failed")
        if not args.loop:
            break
        time.sleep(args.refresh)
