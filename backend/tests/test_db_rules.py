"""Database rule tests: triggers, RLS, ledger hashing, tamper detection, concurrency.

Run against the seeded stack: docker compose run --rm migrate pytest -q tests/test_db_rules.py
Most tests roll back. The concurrency tests must commit, so they leave a few approved
entries and ledger blocks behind (the ledger is append-only by design).
"""
import os
import threading
from datetime import date

import psycopg
import pytest
from psycopg.rows import dict_row

ADMIN_DSN = os.environ["PG_ADMIN_DSN"]
APP_DSN = os.environ["PG_APP_DSN"]
EMP, MANAGER, OTHER_MANAGER = 14, 10, 9  # seed: manager of emp n is 8 + n % 6


def connect(dsn):
    return psycopg.connect(dsn, row_factory=dict_row)


def act_as(conn, emp_id, role, reason=""):
    conn.execute("SELECT set_config('role', %s, true), set_config('app.emp_id', %s, true),"
                 " set_config('app.reason', %s, true)", (f"role_{role}", str(emp_id), reason))


@pytest.fixture
def admin():
    with connect(ADMIN_DSN) as c:
        yield c
        c.rollback()


@pytest.fixture
def app():
    with connect(APP_DSN) as c:
        yield c
        c.rollback()


def task_of(conn, emp_id):
    return conn.execute(
        "SELECT a.task_id FROM assignments a JOIN tasks t USING (task_id) JOIN projects p USING (project_id)"
        " WHERE a.emp_id = %s AND p.status = 'active' ORDER BY a.task_id LIMIT 1", (emp_id,)).fetchone()["task_id"]


def log_and_submit(conn, emp_id, hours=8, day=None):
    """As the employee: insert a draft and submit it. Leaves the role set to employee."""
    act_as(conn, emp_id, "employee")
    entry = conn.execute(
        "INSERT INTO timesheets (emp_id, task_id, work_date, hours, is_billable)"
        " VALUES (%s, %s, %s, %s, true) RETURNING entry_id",
        (emp_id, task_of(conn, emp_id), day or date.today(), hours)).fetchone()["entry_id"]
    conn.execute("SELECT fn_submit_timesheet(%s)", (entry,))
    return entry


def approve(conn, entry, approver=MANAGER, decision="approved"):
    act_as(conn, approver, "manager")
    return conn.execute("INSERT INTO approvals (entry_id, approver_id, decision) VALUES (%s, %s, %s)"
                        " RETURNING approval_id", (entry, approver, decision)).fetchone()["approval_id"]


def verify(conn):
    return conn.execute("SELECT * FROM fn_verify_ledger()").fetchone()


# --- Approval workflow and ledger (F8–F13) ---------------------------------------------

def test_approval_appends_block_linked_to_previous_head(app, admin):
    head = admin.execute("SELECT record_hash FROM ledger_blocks ORDER BY block_id DESC LIMIT 1").fetchone()
    entry = log_and_submit(app, EMP)
    approval = approve(app, entry)
    block = app.execute("SELECT * FROM ledger_blocks WHERE approval_id = %s", (approval,)).fetchone()
    assert block["prev_hash"] == (head["record_hash"] if head else "0" * 64)
    assert len(block["record_hash"]) == 64
    assert app.execute("SELECT status FROM timesheets WHERE entry_id = %s", (entry,)).fetchone()["status"] == "approved"


def test_approver_cannot_decide_own_entry(app):
    # manager 10 logs own time; their manager is a PM, so approving it as themselves must fail
    entry = log_and_submit(app, MANAGER)
    with pytest.raises(psycopg.errors.CheckViolation, match="own entry"):
        approve(app, entry, approver=MANAGER)


def test_only_direct_manager_can_decide(app):
    entry = log_and_submit(app, EMP)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="direct reports"):
        approve(app, entry, approver=OTHER_MANAGER)


def test_employee_cannot_insert_approvals(app):
    entry = log_and_submit(app, EMP)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute("INSERT INTO approvals (entry_id, approver_id, decision) VALUES (%s, %s, 'approved')", (entry, EMP))


def test_approver_must_be_logged_in_user(app):
    entry = log_and_submit(app, EMP)
    act_as(app, OTHER_MANAGER, "manager")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute("INSERT INTO approvals (entry_id, approver_id, decision) VALUES (%s, %s, 'approved')", (entry, MANAGER))


def test_reject_edit_resubmit_approve(app):
    entry = log_and_submit(app, EMP)
    approve(app, entry, decision="rejected")
    act_as(app, EMP, "employee")
    app.execute("UPDATE timesheets SET hours = 6 WHERE entry_id = %s", (entry,))
    app.execute("SELECT fn_submit_timesheet(%s)", (entry,))
    approve(app, entry)
    rows = app.execute("SELECT decision FROM approvals WHERE entry_id = %s ORDER BY approval_id", (entry,)).fetchall()
    assert [r["decision"] for r in rows] == ["rejected", "approved"]


def test_draft_cannot_be_decided(app):
    act_as(app, EMP, "employee")
    entry = app.execute("INSERT INTO timesheets (emp_id, task_id, work_date, hours) VALUES (%s, %s, CURRENT_DATE, 2)"
                        " RETURNING entry_id", (EMP, task_of(app, EMP))).fetchone()["entry_id"]
    with pytest.raises(psycopg.errors.CheckViolation, match="only submitted"):
        approve(app, entry)


# --- Immutability (F9, F12) -------------------------------------------------------------

def approved_entry(admin):
    return admin.execute("SELECT entry_id FROM timesheets WHERE status = 'approved' ORDER BY entry_id LIMIT 1").fetchone()["entry_id"]


@pytest.mark.parametrize("sql", ["UPDATE timesheets SET hours = hours + 1 WHERE entry_id = %s",
                                 "DELETE FROM timesheets WHERE entry_id = %s"])
def test_approved_entry_locked_even_for_superuser(admin, sql):
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="approved and locked"):
        admin.execute(sql, (approved_entry(admin),))


@pytest.mark.parametrize("sql", ["UPDATE ledger_blocks SET prev_hash = repeat('f', 64)",
                                 "DELETE FROM ledger_blocks",
                                 "TRUNCATE ledger_blocks CASCADE",
                                 "UPDATE approvals SET decision = 'rejected'",
                                 "DELETE FROM audit_log"])
def test_append_only_tables_even_for_superuser(admin, sql):
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
        admin.execute(sql)


def test_status_cannot_jump_to_approved(admin):
    draft = admin.execute("SELECT entry_id FROM timesheets WHERE status = 'draft' LIMIT 1").fetchone()
    if draft is None:
        pytest.skip("no draft in seed data")
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="illegal status change"):
        admin.execute("UPDATE timesheets SET status = 'approved' WHERE entry_id = %s", (draft["entry_id"],))


def test_employee_cannot_write_status_column(app):
    entry = log_and_submit(app, EMP)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute("UPDATE timesheets SET status = 'approved' WHERE entry_id = %s", (entry,))


# --- Tamper detection (F13, F14) --------------------------------------------------------

def test_seeded_chain_verifies(admin):
    result = verify(admin)
    assert result["ok"], result
    assert result["blocks_checked"] > 0


def test_tampered_hours_detected_at_its_block(admin):
    entry = approved_entry(admin)
    block = admin.execute("SELECT b.block_id FROM ledger_blocks b JOIN approvals a USING (approval_id)"
                          " WHERE a.entry_id = %s", (entry,)).fetchone()["block_id"]
    admin.execute("ALTER TABLE timesheets DISABLE TRIGGER timesheets_lock")  # what a rogue superuser could do
    admin.execute("UPDATE timesheets SET hours = hours + 1 WHERE entry_id = %s", (entry,))
    result = verify(admin)
    assert not result["ok"]
    assert result["first_broken_block"] == block
    assert result["reason"] == "record_hash does not match approved data"
    assert admin.execute("SELECT matches FROM fn_verify_entry(%s)", (entry,)).fetchone()["matches"] is False


def test_broken_link_detected(admin):
    second = admin.execute("SELECT block_id FROM ledger_blocks ORDER BY block_id OFFSET 1 LIMIT 1").fetchone()["block_id"]
    admin.execute("ALTER TABLE ledger_blocks DISABLE TRIGGER ledger_append_only")
    admin.execute("UPDATE ledger_blocks SET prev_hash = repeat('a', 64) WHERE block_id = %s", (second,))
    result = verify(admin)
    assert (result["ok"], result["first_broken_block"]) == (False, second)
    assert "prev_hash" in result["reason"] or "record_hash" in result["reason"]


def test_digest_matches_head(admin):
    digest = admin.execute("SELECT * FROM fn_ledger_digest()").fetchone()
    head = admin.execute("SELECT block_id, record_hash, (SELECT count(*) FROM ledger_blocks) AS n"
                         " FROM ledger_blocks ORDER BY block_id DESC LIMIT 1").fetchone()
    assert (digest["latest_block_id"], digest["latest_hash"], digest["block_count"]) == (head["block_id"], head["record_hash"], head["n"])


# --- Concurrency: the advisory lock keeps the chain linear ------------------------------

def test_concurrent_approvals_keep_chain_linear():
    entries = []
    with connect(APP_DSN) as c:
        for emp in (14, 20, 26, 32):  # all report to manager 10
            entries.append(log_and_submit(c, emp, hours=1))
            c.commit()
    barrier, errors = threading.Barrier(len(entries)), []

    def worker(entry):
        try:
            with connect(APP_DSN) as c:
                barrier.wait()
                approve(c, entry)
                c.commit()
        except Exception as e:  # collected and asserted below
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(e,)) for e in entries]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    with connect(ADMIN_DSN) as c:
        assert verify(c)["ok"]
        prevs = c.execute("SELECT prev_hash, count(*) AS n FROM ledger_blocks GROUP BY prev_hash HAVING count(*) > 1").fetchall()
        assert prevs == []  # no two blocks share a parent: no fork


def test_double_approval_of_same_entry_only_one_wins():
    with connect(APP_DSN) as c:
        entry = log_and_submit(c, 38, hours=1)  # manager of 38 is 10
        c.commit()
    barrier, outcomes = threading.Barrier(2), []

    def worker(decision):
        try:
            with connect(APP_DSN) as c:
                barrier.wait()
                approve(c, entry, decision=decision)
                c.commit()
                outcomes.append("ok")
        except psycopg.Error as e:
            outcomes.append(type(e).__name__)

    threads = [threading.Thread(target=worker, args=(d,)) for d in ("approved", "rejected")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert outcomes.count("ok") == 1, outcomes
    with connect(ADMIN_DSN) as c:
        status = c.execute("SELECT status FROM timesheets WHERE entry_id = %s", (entry,)).fetchone()["status"]
        decisions = c.execute("SELECT decision FROM approvals WHERE entry_id = %s", (entry,)).fetchall()
    assert len(decisions) == 1 and decisions[0]["decision"] == status


# --- Entry rules (F3, F7, F10) ----------------------------------------------------------

def test_unassigned_task_rejected(app):
    act_as(app, EMP, "employee")
    other = app.execute("SELECT min(task_id) AS t FROM tasks WHERE task_id NOT IN"
                        " (SELECT task_id FROM assignments WHERE emp_id = %s)", (EMP,)).fetchone()["t"]
    with pytest.raises(psycopg.errors.CheckViolation, match="not assigned"):
        app.execute("INSERT INTO timesheets (emp_id, task_id, work_date, hours) VALUES (%s, %s, CURRENT_DATE, 2)", (EMP, other))


@pytest.mark.parametrize("hours", [0, -1, 24.5])
def test_hours_bounds(app, hours):
    act_as(app, EMP, "employee")
    with pytest.raises(psycopg.errors.CheckViolation):
        app.execute("INSERT INTO timesheets (emp_id, task_id, work_date, hours) VALUES (%s, %s, CURRENT_DATE, %s)",
                    (EMP, task_of(app, EMP), hours))


def test_employee_cannot_log_for_someone_else(app):
    act_as(app, EMP, "employee")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # RLS WITH CHECK
        app.execute("INSERT INTO timesheets (emp_id, task_id, work_date, hours) VALUES (20, %s, CURRENT_DATE, 2)",
                    (task_of(app, 20),))


def test_adjustment_is_a_new_draft_entry(app):
    entry = log_and_submit(app, EMP, hours=8)
    approve(app, entry)
    act_as(app, EMP, "employee")
    adj = app.execute("SELECT fn_create_adjustment(%s, -1.5) AS id", (entry,)).fetchone()["id"]
    row = app.execute("SELECT hours, status, adjusts_entry_id FROM timesheets WHERE entry_id = %s", (adj,)).fetchone()
    assert (float(row["hours"]), row["status"], row["adjusts_entry_id"]) == (-1.5, "draft", entry)
    with pytest.raises(psycopg.errors.CheckViolation, match="0–24"):
        app.execute("SELECT fn_create_adjustment(%s, -7)", (entry,))  # 8 - 1.5 - 7 < 0


def test_adjustment_requires_approved_original(app):
    entry = log_and_submit(app, EMP)
    act_as(app, EMP, "employee")
    with pytest.raises(psycopg.errors.CheckViolation, match="only approved"):
        app.execute("SELECT fn_create_adjustment(%s, 1)", (entry,))


def test_hours_totals(app):
    day = date(2026, 1, 5)  # outside the seeded window, so totals start at zero
    act_as(app, EMP, "employee")
    before = app.execute("SELECT * FROM fn_hours_totals(%s, %s)", (EMP, day)).fetchone()
    assert before == {"day_total": 0, "week_total": 0}


# --- Billing rates (F2, F15) ------------------------------------------------------------

def test_overlapping_rate_rejected(admin):
    with pytest.raises(psycopg.errors.ExclusionViolation):
        # far future: no approved hours there, so only the EXCLUDE constraint can reject it
        admin.execute("INSERT INTO billing_rates (emp_id, hourly_rate, effective_from) VALUES (%s, 1000, '2030-06-01')", (EMP,))


def test_set_billing_rate_closes_open_period(app):
    act_as(app, 3, "finance")
    app.execute("SELECT fn_set_billing_rate(%s, 2500, '2030-01-01')", (EMP,))
    rows = app.execute("SELECT effective_from, effective_to FROM billing_rates WHERE emp_id = %s ORDER BY effective_from DESC LIMIT 2", (EMP,)).fetchall()
    assert rows[0]["effective_to"] is None and rows[1]["effective_to"] == date(2029, 12, 31)


def test_rate_rows_never_rewritten(admin):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        admin.execute("UPDATE billing_rates SET hourly_rate = 1 WHERE emp_id = %s", (EMP,))


def test_cost_uses_rate_effective_on_work_date(admin):
    row = admin.execute(
        "SELECT ec.cost, ec.hours, r.hourly_rate FROM v_entry_cost ec JOIN billing_rates r ON r.emp_id = ec.emp_id"
        " AND ec.work_date BETWEEN r.effective_from AND coalesce(r.effective_to, 'infinity') LIMIT 1").fetchone()
    assert row["cost"] == round(row["hours"] * row["hourly_rate"], 2)


@pytest.mark.parametrize("mv,view", [("mv_utilisation", "v_utilisation"), ("mv_budget_burn", "v_budget_burn"),
                                     ("mv_overtime_streaks", "v_overtime_streaks")])
def test_analytics_snapshot_matches_live_view_after_refresh(admin, mv, view):
    admin.execute("SELECT fn_refresh_analytics()")
    diff = admin.execute(f"SELECT count(*) AS n FROM ((TABLE {mv} EXCEPT ALL TABLE {view})"
                         f" UNION ALL (TABLE {view} EXCEPT ALL TABLE {mv})) d").fetchone()["n"]
    assert diff == 0


# --- RLS and privacy --------------------------------------------------------------------

def test_employee_sees_only_own_entries(app):
    act_as(app, EMP, "employee")
    assert app.execute("SELECT count(DISTINCT emp_id) AS n, min(emp_id) AS e FROM timesheets").fetchone() == {"n": 1, "e": EMP}


def test_manager_sees_self_and_direct_reports_only(app, admin):
    reports = {r["emp_id"] for r in admin.execute("SELECT emp_id FROM employees WHERE manager_id = %s", (MANAGER,))}
    act_as(app, MANAGER, "manager")
    seen = {r["emp_id"] for r in app.execute("SELECT DISTINCT emp_id FROM timesheets")}
    assert seen <= reports | {MANAGER} and seen & reports


def test_employee_reads_only_own_risk_and_no_password_hash(app):
    act_as(app, EMP, "employee")
    # employees may read their own indicator, and only that
    assert {r["emp_id"] for r in app.execute("SELECT DISTINCT emp_id FROM risk_scores WHERE emp_id IS NOT NULL")} <= {EMP}
    assert app.execute("SELECT count(*) AS n FROM risk_scores WHERE project_id IS NOT NULL").fetchone()["n"] == 0
    app.rollback()
    act_as(app, EMP, "employee")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute("SELECT password_hash FROM employees")


def test_login_app_alone_has_no_table_access(app):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute("SELECT * FROM timesheets")


# --- Review hardening (migration 013) ---------------------------------------------------

def test_task_with_approved_hours_cannot_change_project(admin):
    t = admin.execute("SELECT k.task_id, k.project_id FROM timesheets t JOIN tasks k USING (task_id)"
                      " WHERE t.status = 'approved' LIMIT 1").fetchone()
    with pytest.raises(psycopg.errors.CheckViolation, match="another project"):
        admin.execute("UPDATE tasks SET project_id = %s WHERE task_id = %s", (t["project_id"] % 10 + 1, t["task_id"]))


def test_project_with_approved_hours_cannot_change_client(admin):
    with pytest.raises(psycopg.errors.CheckViolation, match="another client"):
        admin.execute("UPDATE projects SET client_id = client_id % 5 + 1 WHERE project_id = 1")


def test_rate_change_cannot_reprice_approved_hours(app):
    act_as(app, 3, "finance")
    with pytest.raises(psycopg.errors.CheckViolation, match="re-price"):
        app.execute("SELECT fn_set_billing_rate(%s, 5000, CURRENT_DATE - 30)", (EMP,))


def test_adjustment_is_immutable_once_created(app):
    entry = log_and_submit(app, EMP, hours=8)
    approve(app, entry)
    act_as(app, EMP, "employee")
    adj = app.execute("SELECT fn_create_adjustment(%s, -1) AS id", (entry,)).fetchone()["id"]
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="only its status"):
        app.execute("UPDATE timesheets SET hours = 24 WHERE entry_id = %s", (adj,))


def test_manager_analytics_and_approvals_are_scoped(app, admin):
    reports = {r["emp_id"] for r in admin.execute("SELECT emp_id FROM employees WHERE manager_id = %s", (MANAGER,))}
    total = admin.execute("SELECT count(*) AS n FROM approvals").fetchone()["n"]
    act_as(app, MANAGER, "manager")
    assert {r["emp_id"] for r in app.execute("SELECT DISTINCT emp_id FROM v_daily_hours")} <= reports | {MANAGER}
    assert {r["emp_id"] for r in app.execute("SELECT DISTINCT emp_id FROM v_overtime_streaks")} <= reports | {MANAGER}
    visible = app.execute("SELECT a.approver_id, t.emp_id FROM approvals a LEFT JOIN timesheets t USING (entry_id)").fetchall()
    assert 0 < len(visible) < total
    assert all(r["approver_id"] == MANAGER or r["emp_id"] in reports | {MANAGER} for r in visible)  # own entries too
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute("SELECT * FROM mv_utilisation")


def test_approval_without_block_fails_verification(admin):
    sub = admin.execute("SELECT t.entry_id, e.manager_id FROM timesheets t JOIN employees e USING (emp_id)"
                        " WHERE t.status = 'submitted' LIMIT 1").fetchone()
    admin.execute("ALTER TABLE approvals DISABLE TRIGGER approvals_apply")  # a rogue superuser skipping the ledger
    admin.execute("INSERT INTO approvals (entry_id, approver_id, decision) VALUES (%s, %s, 'approved')",
                  (sub["entry_id"], sub["manager_id"]))
    result = verify(admin)
    assert not result["ok"] and "no ledger block" in result["reason"]


def test_session_role_comes_from_database(admin):
    assert admin.execute("SELECT * FROM fn_session(%s)", (EMP,)).fetchone() == {"role": "employee"}
    admin.execute("UPDATE employees SET is_active = false WHERE emp_id = %s", (EMP,))
    assert admin.execute("SELECT * FROM fn_session(%s)", (EMP,)).fetchone() is None


def test_risk_summary_never_shows_tiny_groups(admin):
    assert all(r["employees"] >= 3 for r in admin.execute("SELECT * FROM v_risk_summary"))


# --- Audit and login (Security NFR, §5.4) -----------------------------------------------

def test_budget_change_requires_reason_and_is_audited(app):
    act_as(app, 5, "project_manager")
    with pytest.raises(psycopg.errors.CheckViolation, match="reason"):
        app.execute("UPDATE projects SET budget_hours = budget_hours + 1 WHERE project_id = 3")
    app.rollback()
    act_as(app, 5, "project_manager", reason="scope change")
    app.execute("UPDATE projects SET budget_hours = budget_hours + 1 WHERE project_id = 3")
    act_as(app, 1, "admin")
    log = app.execute("SELECT changed_by, reason, row_pk FROM audit_log WHERE table_name = 'projects' ORDER BY audit_id DESC LIMIT 1").fetchone()
    assert log == {"changed_by": 5, "reason": "scope change", "row_pk": "3"}


def test_login(app):
    ok = app.execute("SELECT * FROM fn_login('EMP14@chronoledger.dev', 'chrono123')").fetchall()
    assert [(r["emp_id"], r["role"]) for r in ok] == [(EMP, "employee")]
    assert app.execute("SELECT * FROM fn_login('emp14@chronoledger.dev', 'wrong')").fetchall() == []
