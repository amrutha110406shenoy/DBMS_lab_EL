"""End-to-end API journeys against the running stack (DFD processes 1.0–7.0).

docker compose run --rm migrate pytest -q tests/test_api_e2e.py
Creates real data (approved entries, ledger blocks, a test employee) — the ledger is append-only.
"""
import os
import uuid
from datetime import date, datetime, timezone

import httpx
import pytest
from pymongo import MongoClient

BASE = os.environ.get("API_BASE", "http://api:8000")
PW = "chrono123"
TODAY = date.today().isoformat()


@pytest.fixture(scope="module")
def http():
    with httpx.Client(base_url=BASE, timeout=30) as c:
        yield c


@pytest.fixture(scope="module")
def mongo():
    return MongoClient(os.environ["MONGO_URI"])["chronoledger"]


def login(http, email, password=PW):
    r = http.post("/api/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


@pytest.fixture(scope="module")
def who(http):
    names = {"emp": "emp14", "mgr": "manager3", "other_mgr": "manager2", "pm": "pm1", "hr": "hr",
             "fin": "finance", "aud": "auditor", "admin": "admin"}  # manager3 = emp 10 = emp14's manager
    return {k: login(http, f"{v}@chronoledger.dev") for k, v in names.items()}


def ok(r, code=200):
    assert r.status_code == code, f"{r.request.method} {r.request.url} -> {r.status_code} {r.text[:300]}"
    return r.json() if r.content else None


# --- 1.0 access -------------------------------------------------------------------------

def test_health_and_timing_header(http):
    r = http.get("/api/health")
    assert ok(r) == {"ok": True, "postgres": True, "mongo": True}
    assert r.headers["server-timing"].startswith("app;dur=")


def test_login_rejects_bad_password_and_missing_token(http):
    assert http.post("/api/login", json={"email": "emp14@chronoledger.dev", "password": "nope"}).status_code == 401
    assert http.get("/api/me").status_code == 401
    assert http.get("/api/me", headers={"Authorization": "Bearer garbage"}).status_code == 401


def test_me(http, who):
    assert ok(http.get("/api/me", headers=who["emp"]))["emp_id"] == 14


# --- 3.0 → 4.0 → 5.0 → 6.0: the core journey ----------------------------------------------

@pytest.fixture(scope="module")
def journey(http, who):
    """Log 9.5h, edit to 7h, submit, approve. Shared by the tests that inspect each step."""
    task = ok(http.get("/api/my/tasks", headers=who["emp"]))[0]["task_id"]
    saved = ok(http.post("/api/timesheets", headers=who["emp"],
                         json={"task_id": task, "work_date": TODAY, "hours": 9.5, "is_billable": True}))
    entry = saved["entry"]["entry_id"]
    edited = ok(http.patch(f"/api/timesheets/{entry}", headers=who["emp"], json={"hours": 7}))
    ok(http.post(f"/api/timesheets/{entry}/submit", headers=who["emp"]))
    queue = ok(http.get("/api/approvals/queue", headers=who["mgr"]))
    other_queue = ok(http.get("/api/approvals/queue", headers=who["other_mgr"]))
    wrong = http.post("/api/approvals", headers=who["other_mgr"], json={"entry_id": entry, "decision": "approved"})
    approved = ok(http.post("/api/approvals", headers=who["mgr"], json={"entry_id": entry, "decision": "approved"}))
    return {"task": task, "entry": entry, "saved": saved, "edited": edited, "queue": queue,
            "other_queue": other_queue, "wrong": wrong, "approved": approved}


def test_save_returns_overtime_warning(journey):
    assert journey["saved"]["entry"]["status"] == "draft"
    assert any("over 9h" in w for w in journey["saved"]["warnings"])


def test_edit_is_logged_in_mongo(journey, mongo):
    assert float(journey["edited"]["entry"]["hours"]) == 7
    doc = mongo.edit_history.find_one({"entry_id": journey["entry"]})
    assert doc and doc["edited_by"] == 14 and float(doc["old"]["hours"]) == 9.5 and float(doc["new"]["hours"]) == 7


def test_queue_shows_only_direct_reports(journey):
    assert journey["entry"] in {e["entry_id"] for e in journey["queue"]}
    assert journey["entry"] not in {e["entry_id"] for e in journey["other_queue"]}


def test_other_manager_cannot_approve(journey):
    assert journey["wrong"].status_code == 403


def test_approval_creates_ledger_block(journey):
    assert journey["approved"]["block_id"] > 0


def test_approved_entry_is_locked(http, who, journey):
    e = journey["entry"]
    assert http.patch(f"/api/timesheets/{e}", headers=who["emp"], json={"hours": 1}).status_code == 403
    assert http.delete(f"/api/timesheets/{e}", headers=who["emp"]).status_code == 403
    again = http.post("/api/approvals", headers=who["mgr"], json={"entry_id": e, "decision": "rejected"})
    assert again.status_code in (409, 422)


def test_ledger_verifies_chain_entry_and_digest(http, who, journey):
    chain = ok(http.get("/api/ledger/verify", headers=who["aud"]))
    assert chain["ok"] and chain["blocks_checked"] > 10000
    one = ok(http.get(f"/api/ledger/verify/{journey['entry']}", headers=who["aud"]))
    assert one["matches"] and one["block_id"] == journey["approved"]["block_id"]
    digest = ok(http.get("/api/ledger/digest", headers=who["aud"]))
    assert digest["consistent"] is True and digest["current"]["block_count"] >= chain["blocks_checked"]


def test_invoice_csv_carries_the_ledger_hash(http, who, journey):
    one = ok(http.get(f"/api/ledger/verify/{journey['entry']}", headers=who["aud"]))
    project = next(t["project_id"] for t in ok(http.get("/api/my/tasks", headers=who["emp"])) if t["task_id"] == journey["task"])
    client = next(p["client_id"] for p in ok(http.get("/api/projects", headers=who["fin"])) if p["project_id"] == project)
    r = http.get("/api/reports/invoice-support", headers=who["fin"],
                 params={"format": "csv", "client_id": client, "limit": 10000})  # one client's invoice, as in real use
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert one["stored_hash"] in r.text


def test_adjustment_flow(http, who, journey, mongo):
    adj = ok(http.post(f"/api/timesheets/{journey['entry']}/adjust", headers=who["emp"],
                       json={"hours_delta": 0.5, "reason": "forgot the standup"}))["entry"]
    assert adj["adjusts_entry_id"] == journey["entry"] and adj["status"] == "draft"
    assert mongo.task_comments.find_one({"entry_id": adj["entry_id"], "body": {"$regex": "standup"}})
    ok(http.post(f"/api/timesheets/{adj['entry_id']}/submit", headers=who["emp"]))
    res = ok(http.post("/api/approvals", headers=who["mgr"], json={"entry_id": adj["entry_id"], "decision": "approved"}))
    assert res["block_id"] > journey["approved"]["block_id"]


def test_submitted_entry_cannot_be_edited_and_draft_can_be_deleted(http, who, journey):
    draft = ok(http.post("/api/timesheets", headers=who["emp"],
                         json={"task_id": journey["task"], "work_date": TODAY, "hours": 1, "is_billable": False}))["entry"]
    ok(http.delete(f"/api/timesheets/{draft['entry_id']}", headers=who["emp"]), 204)
    sub = ok(http.post("/api/timesheets", headers=who["emp"],
                       json={"task_id": journey["task"], "work_date": TODAY, "hours": 1, "is_billable": False}))["entry"]
    ok(http.post(f"/api/timesheets/{sub['entry_id']}/submit", headers=who["emp"]))
    assert http.patch(f"/api/timesheets/{sub['entry_id']}", headers=who["emp"], json={"hours": 2}).status_code == 403


def test_input_validation_at_the_boundary(http, who, journey):
    bad = [{"task_id": journey["task"], "work_date": TODAY, "hours": 25, "is_billable": True},
           {"task_id": journey["task"], "work_date": TODAY, "hours": 0, "is_billable": True},
           {"task_id": journey["task"], "work_date": "not-a-date", "hours": 1, "is_billable": True}]
    for body in bad:
        assert http.post("/api/timesheets", headers=who["emp"], json=body).status_code == 422, body


def test_employee_sees_only_own_timesheets(http, who):
    rows = ok(http.get("/api/timesheets", headers=who["emp"]))
    assert rows and {r["emp_id"] for r in rows} == {14}


# --- Mongo ingest (F5) ------------------------------------------------------------------

def test_timer_pings_are_idempotent(http, who, journey):
    now = datetime.now(timezone.utc).isoformat()
    a, b, c = (str(uuid.uuid4()) for _ in range(3))
    mk = lambda i, k: {"_id": i, "task_id": journey["task"], "kind": k, "ts": now}
    assert ok(http.post("/api/timer/pings", headers=who["emp"], json=[mk(a, "start"), mk(b, "heartbeat")])) == {"inserted": 2, "duplicates": 0}
    assert ok(http.post("/api/timer/pings", headers=who["emp"], json=[mk(b, "heartbeat"), mk(c, "stop")])) == {"inserted": 1, "duplicates": 1}
    assert http.post("/api/timer/pings", headers=who["emp"], json=[mk(str(uuid.uuid4()), "explode")]).status_code == 422


def test_comments_author_only_with_versions(http, who, journey):
    c = ok(http.post("/api/comments", headers=who["emp"], json={"task_id": journey["task"], "body": "first"}))
    edited = ok(http.patch(f"/api/comments/{c['_id']}", headers=who["emp"], json={"body": "second"}))
    assert edited["body"] == "second" and edited["versions"][-1]["body"] == "first"
    assert http.patch(f"/api/comments/{c['_id']}", headers=who["mgr"], json={"body": "hijack"}).status_code == 404
    ok(http.delete(f"/api/comments/{c['_id']}", headers=who["emp"]), 204)
    listed = ok(http.get("/api/comments", headers=who["emp"], params={"task_id": journey["task"]}))
    assert c["_id"] not in {x["_id"] for x in listed}


# --- 6.0 reporting and role boundaries ----------------------------------------------------

@pytest.mark.parametrize("name", ["cost-rollup", "cost-by-department", "invoice-support", "budget-burn",
                                  "budget-burn-weekly", "utilisation", "overtime-days", "overtime-weeks",
                                  "weekend-hours", "overtime-streaks", "daily-hours"])
def test_every_report_runs_for_finance(http, who, name):
    assert isinstance(ok(http.get(f"/api/reports/{name}", headers=who["fin"])), list)


def test_streaks_sorted_longest_first(http, who):
    rows = ok(http.get("/api/reports/overtime-streaks", headers=who["hr"]))
    days = [r["streak_days"] for r in rows]
    assert days == sorted(days, reverse=True)


@pytest.mark.parametrize("path", ["/api/reports/cost-rollup", "/api/reports/utilisation", "/api/risk/latest",
                                  "/api/ledger/verify", "/api/audit-log", "/api/admin/slow-queries",
                                  "/api/billing-rates", "/api/approvals/queue"])
def test_employee_is_forbidden(http, who, path):
    assert http.get(path, headers=who["emp"]).status_code == 403


def test_unknown_report_is_404(http, who):
    assert http.get("/api/reports/pg_shadow", headers=who["fin"]).status_code == 404


# --- 7.0 risk ---------------------------------------------------------------------------

def test_risk_visibility(http, who):
    hr_rows = ok(http.get("/api/risk/latest", headers=who["hr"]))
    mgr_rows = ok(http.get("/api/risk/latest", headers=who["mgr"]))
    assert {r["emp_id"] for r in hr_rows if r["emp_id"]} > {r["emp_id"] for r in mgr_rows if r["emp_id"]}
    reports = {e["emp_id"] for e in ok(http.get("/api/employees", headers=who["mgr"])) if e["manager_id"] == 10}
    assert {r["emp_id"] for r in mgr_rows if r["emp_id"]} <= reports | {10}  # direct reports + their own indicator
    assert ok(http.get("/api/risk/summary", headers=who["emp"]))  # aggregated view is open to all


def test_risk_alerts_explain_themselves(http, who):
    alerts = ok(http.get("/api/risk/alerts", headers=who["hr"]))
    assert alerts and all(a["risk_level"] == "high" for a in alerts)
    assert all(a["factors"] for a in alerts if a["emp_id"])
    assert {3, 6, 9} <= {a["project_id"] for a in alerts if a["project_id"]}  # the under-budgeted projects


def test_thresholds_hr_only(http, who):
    cur = {t["kind"]: t for t in ok(http.get("/api/risk/thresholds", headers=who["hr"]))}["burnout"]
    ok(http.put("/api/risk/thresholds/burnout", headers=who["hr"], json={"medium": cur["medium"], "high": cur["high"]}))
    assert http.put("/api/risk/thresholds/burnout", headers=who["mgr"], json={"medium": 0.1, "high": 0.2}).status_code == 403
    assert http.put("/api/risk/thresholds/burnout", headers=who["hr"], json={"medium": 0.8, "high": 0.5}).status_code == 422


# --- 2.0 master data, audit ---------------------------------------------------------------

def test_admin_creates_and_deactivates_employee(http, who):
    email = f"test{uuid.uuid4().hex[:8]}@chronoledger.dev"
    emp = ok(http.post("/api/employees", headers=who["admin"],
                       json={"name": "Test Person", "email": email, "dept_id": 1, "manager_id": 8, "password": "s3cret-pass"}))
    assert "password_hash" not in emp and "password" not in emp
    login(http, email, "s3cret-pass")
    ok(http.patch(f"/api/employees/{emp['emp_id']}", headers=who["admin"], json={"is_active": False, "reason": "left"}))
    assert http.post("/api/login", json={"email": email, "password": "s3cret-pass"}).status_code == 401
    assert http.post("/api/employees", headers=who["pm"], json={"name": "x", "email": "x@x.dev", "password": "p"}).status_code == 403


def test_deactivation_revokes_existing_token_immediately(http, who):
    email = f"test{uuid.uuid4().hex[:8]}@chronoledger.dev"
    emp = ok(http.post("/api/employees", headers=who["admin"],
                       json={"name": "Leaver", "email": email, "dept_id": 1, "manager_id": 8, "password": "s3cret-pass"}))
    token = login(http, email, "s3cret-pass")
    assert ok(http.get("/api/me", headers=token))["role"] == "employee"
    ok(http.patch(f"/api/employees/{emp['emp_id']}", headers=who["admin"], json={"is_active": False, "reason": "left"}))
    assert http.get("/api/me", headers=token).status_code == 401
    assert http.get("/api/timesheets", headers=token).status_code == 401


def test_entry_comments_follow_entry_visibility(http, who, journey):
    assert http.get("/api/comments", headers=who["other_mgr"], params={"entry_id": journey["entry"]}).status_code == 404
    assert http.post("/api/comments", headers=who["other_mgr"],
                     json={"task_id": journey["task"], "entry_id": journey["entry"], "body": "snoop"}).status_code == 404
    assert http.get("/api/comments", headers=who["emp"], params={"entry_id": journey["entry"]}).status_code == 200
    assert http.get("/api/comments", headers=who["mgr"], params={"entry_id": journey["entry"]}).status_code == 200


def test_manager_reports_are_scoped_to_their_team(http, who):
    team = {e["emp_id"] for e in ok(http.get("/api/employees", headers=who["mgr"])) if e["manager_id"] == 10} | {10}
    for name in ("utilisation", "overtime-streaks", "daily-hours"):
        rows = ok(http.get(f"/api/reports/{name}", headers=who["mgr"]))
        assert rows and {r["emp_id"] for r in rows} <= team, name


def test_budget_change_needs_reason_and_is_audited(http, who):
    proj = ok(http.get("/api/projects", headers=who["pm"]))[0]
    new = float(proj["budget_hours"]) + 1
    assert http.patch(f"/api/projects/{proj['project_id']}", headers=who["pm"], json={"budget_hours": new}).status_code == 422
    ok(http.patch(f"/api/projects/{proj['project_id']}", headers=who["pm"], json={"budget_hours": new, "reason": "e2e scope"}))
    log = ok(http.get("/api/audit-log", headers=who["admin"], params={"table": "projects"}))
    assert log[0]["reason"] == "e2e scope" and log[0]["changed_by"] == 5


def test_overlapping_rate_rejected_via_api(http, who):
    r = http.post("/api/billing-rates", headers=who["fin"], json={"emp_id": 15, "hourly_rate": 1000, "effective_from": "2026-01-15"})
    assert r.status_code == 422, r.text  # EXCLUDE constraint (23P01)


def test_reconciliation_and_slow_queries(http, who):
    rec = ok(http.get("/api/reconciliation", headers=who["aud"]))
    assert "orphans" in rec
    slow = ok(http.get("/api/admin/slow-queries", headers=who["admin"]))
    assert slow and "mean_exec_time" in slow[0]


def test_employee_sees_only_own_risk_indicator(http, who):
    mine = ok(http.get("/api/risk/mine", headers=who["emp"]))
    assert {r["emp_id"] for r in mine} <= {14}
    # the team-wide endpoints stay closed to employees
    assert http.get("/api/risk/latest", headers=who["emp"]).status_code == 403
    assert http.get("/api/risk/alerts", headers=who["emp"]).status_code == 403
