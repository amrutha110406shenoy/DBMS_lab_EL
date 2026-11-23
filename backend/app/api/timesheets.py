import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal, Optional

from bson import ObjectId
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from psycopg import sql
from pydantic import BaseModel, Field, field_validator
from pymongo.errors import BulkWriteError, PyMongoError

from ..auth import current_user, require
from ..db import mdb, tx

log = logging.getLogger("chronoledger")
router = APIRouter()
LOGGERS = ("employee", "manager", "project_manager")


def utc(d: datetime):
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)


def bson_safe(v):  # BSON has no Decimal or date type
    return float(v) if isinstance(v, Decimal) else v.isoformat() if isinstance(v, date) else v


def mongo_after_commit(coll, doc):
    try:
        mdb[coll].insert_one(doc)
    except Exception:
        log.exception("mongo write to %s failed; left for reconciliation", coll)


def event(user, type_, row):
    mongo_after_commit("activity_events", {"emp_id": user["emp_id"], "type": type_,
                                           "ts": datetime.now(timezone.utc), "entry_id": row["entry_id"],
                                           "task_id": row["task_id"]})


def warnings(c, emp_id, d):
    t = c.execute("SELECT * FROM fn_hours_totals(%s, %s)", (emp_id, d)).fetchone()
    w = []
    if t["day_total"] is not None and t["day_total"] > 9:
        w.append(f"Day total is {t['day_total']}h (over 9h)")
    if t["week_total"] is not None and t["week_total"] > 45:
        w.append(f"Week total is {t['week_total']}h (over 45h)")
    return w


class EntryIn(BaseModel):
    task_id: int = Field(ge=1, lt=2**31)
    work_date: date
    hours: Decimal = Field(gt=0, le=24, decimal_places=2)
    is_billable: bool = True


class EntryPatch(BaseModel):
    task_id: Optional[int] = Field(None, ge=1, lt=2**31)
    work_date: Optional[date] = None
    hours: Optional[Decimal] = Field(None, gt=0, le=24, decimal_places=2)
    is_billable: Optional[bool] = None


@router.get("/timesheets")
def list_entries(from_: Optional[date] = Query(None, alias="from"), to: Optional[date] = None,
                 status: Optional[Literal["draft", "submitted", "approved", "rejected"]] = None,
                 emp_id: Optional[int] = None, user=Depends(current_user)):
    with tx(user) as c:
        return c.execute(
            "SELECT * FROM timesheets WHERE (%(f)s::date IS NULL OR work_date >= %(f)s) "
            "AND (%(t)s::date IS NULL OR work_date <= %(t)s) "
            "AND (%(s)s::text IS NULL OR status::text = %(s)s) "
            "AND (%(e)s::int IS NULL OR emp_id = %(e)s) "
            "ORDER BY work_date DESC, entry_id DESC LIMIT 500",
            {"f": from_, "t": to, "s": status, "e": emp_id}).fetchall()


@router.post("/timesheets")
def create_entry(body: EntryIn, user=Depends(require(*LOGGERS))):
    with tx(user) as c:
        row = c.execute(
            "INSERT INTO timesheets (emp_id, task_id, work_date, hours, is_billable) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING *",
            (user["emp_id"], body.task_id, body.work_date, body.hours, body.is_billable)).fetchone()
        w = warnings(c, user["emp_id"], row["work_date"])
    event(user, "entry_saved", row)
    return {"entry": row, "warnings": w}


@router.patch("/timesheets/{entry_id}")
def patch_entry(entry_id: int, body: EntryPatch, user=Depends(require(*LOGGERS))):
    d = body.model_dump(exclude_unset=True)
    if not d or None in d.values():
        raise HTTPException(400, "Provide at least one field to change; null is not allowed")
    q = sql.SQL(
        "UPDATE timesheets t SET {} FROM (SELECT * FROM timesheets WHERE entry_id = %s FOR UPDATE) o "
        "WHERE t.entry_id = o.entry_id RETURNING o.task_id AS old_task_id, o.work_date AS old_work_date, "
        "o.hours AS old_hours, o.is_billable AS old_is_billable, t.*").format(
        sql.SQL(", ").join(sql.Identifier(k) + sql.SQL(" = %s") for k in d))
    with tx(user) as c:
        # %s for the SET values come first in text order, entry_id last
        r = c.execute(q, [*d.values(), entry_id]).fetchone()
        if not r:
            raise HTTPException(404, "Not found")
        w = warnings(c, r["emp_id"], r["work_date"])
    old = {k: bson_safe(r.pop("old_" + k)) for k in ("task_id", "work_date", "hours", "is_billable")}
    new = {k: bson_safe(r[k]) for k in old}
    mongo_after_commit("edit_history", {"entry_id": entry_id, "emp_id": r["emp_id"],
                                        "edited_by": user["emp_id"], "old": old, "new": new,
                                        "ts": datetime.now(timezone.utc)})
    event(user, "entry_saved", r)
    return {"entry": r, "warnings": w}


@router.delete("/timesheets/{entry_id}", status_code=204)
def delete_entry(entry_id: int, user=Depends(require(*LOGGERS))):
    with tx(user) as c:
        if not c.execute("DELETE FROM timesheets WHERE entry_id = %s", (entry_id,)).rowcount:
            raise HTTPException(404, "Not found")
    return Response(status_code=204)


@router.post("/timesheets/{entry_id}/submit")
def submit_entry(entry_id: int, user=Depends(require(*LOGGERS))):
    with tx(user) as c:
        c.execute("SELECT fn_submit_timesheet(%s)", (entry_id,))
        row = c.execute("SELECT * FROM timesheets WHERE entry_id = %s", (entry_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Not found")
    event(user, "entry_submitted", row)
    return {"entry": row}


class Adjust(BaseModel):
    hours_delta: Decimal = Field(ge=-24, le=24, decimal_places=2)
    reason: str = Field(min_length=1, max_length=4000)

    @field_validator("hours_delta")
    @classmethod
    def nonzero(cls, v):
        if v == 0:
            raise ValueError("hours_delta must not be zero")
        return v


@router.post("/timesheets/{entry_id}/adjust")
def adjust_entry(entry_id: int, body: Adjust, user=Depends(require(*LOGGERS))):
    with tx(user) as c:
        new_id = c.execute("SELECT fn_create_adjustment(%s, %s) AS id",
                           (entry_id, body.hours_delta)).fetchone()["id"]
        row = c.execute("SELECT * FROM timesheets WHERE entry_id = %s", (new_id,)).fetchone()
    mongo_after_commit("task_comments", {
        "task_id": row["task_id"], "entry_id": new_id, "emp_id": user["emp_id"], "body": body.reason,
        "versions": [], "deleted": False, "created_at": datetime.now(timezone.utc)})
    return {"entry": row}


# Mongo-only endpoints: nothing was committed in Postgres, so a Mongo failure is a 503.

class Ping(BaseModel):
    id: str = Field(alias="_id", min_length=1, max_length=64)
    task_id: int = Field(ge=1, lt=2**31)
    kind: Literal["start", "heartbeat", "stop"]
    ts: datetime


@router.post("/timer/pings")
def pings(body: list[Ping] = Body(max_length=500), user=Depends(require(*LOGGERS))):
    if not body:
        return {"inserted": 0, "duplicates": 0}
    docs = [{"_id": p.id, "emp_id": user["emp_id"], "task_id": p.task_id, "kind": p.kind,
             "ts": utc(p.ts)} for p in body]
    dup = 0
    try:
        mdb.timer_pings.insert_many(docs, ordered=False)
    except BulkWriteError as e:
        errs = e.details.get("writeErrors", [])
        dup = sum(1 for x in errs if x.get("code") == 11000)
        if dup != len(errs):
            log.error("timer ping insert errors: %s", errs)
            raise HTTPException(503, "Could not store pings")
    except PyMongoError:
        log.exception("timer ping insert failed")
        raise HTTPException(503, "Could not store pings")
    return {"inserted": len(docs) - dup, "duplicates": dup}


class Ev(BaseModel):
    type: str = Field(min_length=1, max_length=50)
    ts: datetime
    entry_id: Optional[int] = Field(None, ge=1)
    task_id: Optional[int] = Field(None, ge=1, lt=2**31)
    payload: Optional[dict[str, Any]] = None

    @field_validator("payload")
    @classmethod
    def small(cls, v):
        if v is not None and len(str(v)) > 4000:
            raise ValueError("payload too large")
        return v


@router.post("/events")
def events(body: list[Ev] = Body(max_length=500), user=Depends(current_user)):
    if not body:
        return {"inserted": 0}
    docs = [{"emp_id": user["emp_id"], **e.model_dump(exclude_none=True), "ts": utc(e.ts)} for e in body]
    try:
        mdb.activity_events.insert_many(docs, ordered=False)
    except PyMongoError:
        log.exception("event insert failed")
        raise HTTPException(503, "Could not store events")
    return {"inserted": len(docs)}


class CommentIn(BaseModel):
    task_id: int = Field(ge=1, lt=2**31)
    entry_id: Optional[int] = Field(None, ge=1)
    body: str = Field(min_length=1, max_length=4000)


class CommentPatch(BaseModel):
    body: str = Field(min_length=1, max_length=4000)


def out(d):
    d["_id"] = str(d["_id"])
    return d


def oid(s):
    if not ObjectId.is_valid(s):
        raise HTTPException(404, "Not found")
    return ObjectId(s)


def mongo_or_503(fn):
    try:
        return fn()
    except PyMongoError:
        log.exception("mongo comment operation failed")
        raise HTTPException(503, "Comment store unavailable")


def require_visible_entry(user, entry_id):
    """Entry comments follow the entry's row-level security (own / direct reports / all-seeing roles)."""
    with tx(user) as c:
        if not c.execute("SELECT 1 FROM timesheets WHERE entry_id = %s", (entry_id,)).fetchone():
            raise HTTPException(404, "Entry not found")


@router.get("/comments")
def list_comments(task_id: Optional[int] = None, entry_id: Optional[int] = None,
                  user=Depends(current_user)):
    if task_id is None and entry_id is None:
        raise HTTPException(400, "task_id or entry_id required")
    if entry_id is not None:
        require_visible_entry(user, entry_id)
    q = {"deleted": False}
    if task_id is not None:
        q["task_id"] = task_id
    if entry_id is not None:
        q["entry_id"] = entry_id
    docs = mongo_or_503(lambda: list(mdb.task_comments.find(q).sort("created_at", 1).limit(500)))
    return [out(d) for d in docs]


@router.post("/comments")
def add_comment(body: CommentIn, user=Depends(current_user)):
    if body.entry_id is not None:
        require_visible_entry(user, body.entry_id)
    doc = {**body.model_dump(exclude_none=True), "emp_id": user["emp_id"], "versions": [],
           "deleted": False, "created_at": datetime.now(timezone.utc)}
    mongo_or_503(lambda: mdb.task_comments.insert_one(doc))
    return out(doc)


@router.patch("/comments/{cid}")
def edit_comment(cid: str, body: CommentPatch, user=Depends(current_user)):
    now = datetime.now(timezone.utc)
    # pipeline update: "$body" is read before the same stage overwrites it
    d = mongo_or_503(lambda: mdb.task_comments.find_one_and_update(
        {"_id": oid(cid), "emp_id": user["emp_id"], "deleted": False},
        [{"$set": {"versions": {"$concatArrays": ["$versions", [{"body": "$body", "ts": {"$literal": now}}]]},
                   "body": {"$literal": body.body}}}],
        return_document=True))
    if not d:
        raise HTTPException(404, "Not found")
    return out(d)


@router.delete("/comments/{cid}", status_code=204)
def delete_comment(cid: str, user=Depends(current_user)):
    r = mongo_or_503(lambda: mdb.task_comments.update_one(
        {"_id": oid(cid), "emp_id": user["emp_id"], "deleted": False}, {"$set": {"deleted": True}}))
    if not r.matched_count:
        raise HTTPException(404, "Not found")
    return Response(status_code=204)
