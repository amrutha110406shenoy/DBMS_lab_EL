-- ChronoLedger — 009: least-privilege roles, grants and row-level security (Security and
-- Privacy NFRs, F12, F21).
--
-- The API connects as login_app, which has NO table privileges of its own (NOINHERIT).
-- Each request runs `set_config('role', 'role_<employee.role>', true)` plus app.emp_id
-- inside its transaction, so PostgreSQL itself enforces what each user can touch.
-- migrate.py sets login_app's password from the environment.

DO $$
DECLARE r TEXT;
BEGIN
    FOREACH r IN ARRAY ARRAY['role_employee', 'role_manager', 'role_project_manager',
                             'role_hr', 'role_finance', 'role_admin', 'role_auditor'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('CREATE ROLE %I NOLOGIN', r);
        END IF;
    END LOOP;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'login_app') THEN
        CREATE ROLE login_app LOGIN NOINHERIT;
    END IF;
END $$;

-- Managers and project managers also log their own time.
GRANT role_employee TO role_manager, role_project_manager;
GRANT role_employee, role_manager, role_project_manager, role_hr, role_finance, role_admin, role_auditor
    TO login_app;

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION fn_submit_timesheet(BIGINT), fn_create_adjustment(BIGINT, NUMERIC),
    fn_verify_ledger(), fn_verify_entry(BIGINT), fn_ledger_digest(), fn_login(TEXT, TEXT),
    fn_archive_risk_scores(TIMESTAMPTZ), fn_set_billing_rate(INTEGER, NUMERIC, DATE) FROM PUBLIC;

GRANT USAGE ON SCHEMA public TO role_employee, role_hr, role_finance, role_admin, role_auditor;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO role_employee, role_hr, role_finance, role_admin;
GRANT EXECUTE ON FUNCTION fn_login(TEXT, TEXT) TO login_app;

-- Everyone: reference data (never password_hash).
GRANT SELECT ON departments, clients, projects, tasks, assignments
    TO role_employee, role_hr, role_finance, role_admin, role_auditor;
GRANT SELECT (emp_id, dept_id, manager_id, name, email, role, joined_at, is_active) ON employees
    TO role_employee, role_hr, role_finance, role_admin, role_auditor;
GRANT SELECT ON v_risk_summary TO role_employee, role_hr, role_finance, role_admin, role_auditor;

-- Employee: own timesheets only (RLS below). Status is never writable directly.
GRANT SELECT, DELETE ON timesheets TO role_employee;
GRANT INSERT (emp_id, task_id, work_date, hours, is_billable) ON timesheets TO role_employee;
GRANT UPDATE (task_id, work_date, hours, is_billable) ON timesheets TO role_employee;
GRANT EXECUTE ON FUNCTION fn_submit_timesheet(BIGINT), fn_create_adjustment(BIGINT, NUMERIC) TO role_employee;

-- Manager: decide direct reports' entries, see their risk, see analytics.
GRANT SELECT, INSERT ON approvals TO role_manager, role_admin;
GRANT SELECT ON risk_scores, v_risk_latest TO role_manager, role_project_manager, role_hr, role_admin;

-- Project manager: owns projects, tasks and assignments (§5.1).
GRANT INSERT, UPDATE ON projects, tasks, assignments TO role_project_manager;

-- HR: thresholds for alerts (DFD 7.6) and wellbeing analytics.
GRANT SELECT ON timesheets TO role_hr, role_finance, role_admin, role_auditor;
GRANT SELECT, UPDATE ON risk_thresholds TO role_hr, role_admin;

-- Finance: rates (insert + close only; guard trigger forbids the rest) and billing.
GRANT SELECT, INSERT, UPDATE (effective_to) ON billing_rates TO role_finance;
GRANT SELECT ON billing_rates TO role_admin, role_auditor;
GRANT EXECUTE ON FUNCTION fn_set_billing_rate(INTEGER, NUMERIC, DATE) TO role_finance;
GRANT SELECT ON v_entry_cost, v_cost_rollup, v_cost_by_department, v_invoice_support
    TO role_finance, role_admin, role_auditor;

-- Admin: master data (F1). Employees are soft-deleted, so no DELETE there.
GRANT INSERT, UPDATE ON departments, employees, clients, projects, tasks, assignments TO role_admin;
GRANT DELETE ON departments, clients, assignments TO role_admin;  -- FKs still block referenced rows
GRANT SELECT (password_hash) ON employees TO role_admin;

-- Auditor: the ledger, decisions and audit trail.
GRANT SELECT ON ledger_blocks, approvals TO role_finance, role_admin, role_auditor;
GRANT SELECT ON ledger_blocks TO role_manager;  -- hashes are not secret; approver sees the new block
GRANT pg_read_all_stats TO role_admin;          -- /api/admin/slow-queries reads pg_stat_statements
GRANT SELECT ON audit_log TO role_admin, role_auditor;
GRANT EXECUTE ON FUNCTION fn_verify_ledger(), fn_verify_entry(BIGINT), fn_ledger_digest()
    TO role_admin, role_auditor, role_finance;

-- Analytics (F17) for the roles whose dashboards show them.
GRANT SELECT ON v_daily_hours, v_utilisation, v_overtime_days, v_overtime_weeks, v_weekend_hours,
    v_overtime_streaks, v_budget_burn, v_budget_burn_weekly
    TO role_manager, role_project_manager, role_hr, role_finance, role_admin, role_auditor;

-- F12: no role may change the ledger, decisions or audit trail — on top of the triggers.
REVOKE UPDATE, DELETE, TRUNCATE ON ledger_blocks, approvals, audit_log
    FROM role_employee, role_manager, role_project_manager, role_hr, role_finance, role_admin, role_auditor, login_app;

-- Row-level security ---------------------------------------------------------------------
ALTER TABLE timesheets ENABLE ROW LEVEL SECURITY;

CREATE POLICY ts_own ON timesheets FOR ALL TO role_employee
    USING (emp_id = app_emp_id()) WITH CHECK (emp_id = app_emp_id());
CREATE POLICY ts_direct_reports ON timesheets FOR SELECT TO role_manager
    USING (emp_id IN (SELECT emp_id FROM employees WHERE manager_id = app_emp_id()));
CREATE POLICY ts_read_all ON timesheets FOR SELECT TO role_hr, role_finance, role_admin, role_auditor
    USING (true);

-- Privacy NFR: individual risk scores only for authorised roles.
ALTER TABLE risk_scores ENABLE ROW LEVEL SECURITY;

CREATE POLICY rs_hr_admin ON risk_scores FOR SELECT TO role_hr, role_admin USING (true);
CREATE POLICY rs_manager ON risk_scores FOR SELECT TO role_manager
    USING (project_id IS NOT NULL
           OR emp_id IN (SELECT emp_id FROM employees WHERE manager_id = app_emp_id()));
CREATE POLICY rs_project_manager ON risk_scores FOR SELECT TO role_project_manager
    USING (project_id IS NOT NULL);
