-- ChronoLedger — 013: fixes from the independent code review.

-- 1. Approved hours must not be re-attributed or re-priced behind the ledger's back.
--    The hash covers the time record; who pays for it (task → project → client) and at
--    what rate are looked up live, so those links freeze once approved hours depend on them.
CREATE OR REPLACE FUNCTION trg_tasks_project_frozen() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.project_id IS DISTINCT FROM OLD.project_id
       AND EXISTS (SELECT 1 FROM timesheets WHERE task_id = OLD.task_id AND status = 'approved') THEN
        RAISE EXCEPTION 'task % has approved hours; it cannot move to another project', OLD.task_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER tasks_project_frozen BEFORE UPDATE OF project_id ON tasks
    FOR EACH ROW EXECUTE FUNCTION trg_tasks_project_frozen();

CREATE OR REPLACE FUNCTION trg_projects_client_frozen() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.client_id IS DISTINCT FROM OLD.client_id AND EXISTS (
        SELECT 1 FROM timesheets t JOIN tasks k ON k.task_id = t.task_id
        WHERE k.project_id = OLD.project_id AND t.status = 'approved') THEN
        RAISE EXCEPTION 'project % has approved hours; it cannot move to another client', OLD.project_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER projects_client_frozen BEFORE UPDATE OF client_id ON projects
    FOR EACH ROW EXECUTE FUNCTION trg_projects_client_frozen();

-- A new period, or closing an open one early, must not change the rate of any approved day.
CREATE OR REPLACE FUNCTION trg_billing_rates_no_reprice() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_from DATE := CASE WHEN TG_OP = 'INSERT' THEN NEW.effective_from ELSE NEW.effective_to + 1 END;
    v_to   DATE := CASE WHEN TG_OP = 'INSERT' THEN NEW.effective_to ELSE OLD.effective_to END;
BEGIN
    IF v_from IS NOT NULL AND EXISTS (
        SELECT 1 FROM timesheets
        WHERE emp_id = NEW.emp_id AND status = 'approved'
          AND work_date >= v_from AND (v_to IS NULL OR work_date <= v_to)) THEN
        RAISE EXCEPTION 'rate change from % would re-price approved hours of employee %; start it after the last approved day',
            v_from, NEW.emp_id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER billing_rates_no_reprice BEFORE INSERT OR UPDATE OF effective_to ON billing_rates
    FOR EACH ROW EXECUTE FUNCTION trg_billing_rates_no_reprice();

-- 2. Per-person analytics follow the caller's row-level security instead of the view
--    owner's. Snapshots can't do that, so per-person ones are only for all-seeing roles;
--    managers and PMs get the live (RLS-filtered) views.
ALTER VIEW v_daily_hours      SET (security_invoker = true);
ALTER VIEW v_overtime_days    SET (security_invoker = true);
ALTER VIEW v_overtime_weeks   SET (security_invoker = true);
ALTER VIEW v_weekend_hours    SET (security_invoker = true);
ALTER VIEW v_overtime_streaks SET (security_invoker = true);
REVOKE SELECT ON mv_utilisation, mv_overtime_streaks FROM role_manager, role_project_manager;

-- 9b. Utilisation denominator: only weekdays the person could have worked
--     (from joining, up to today), not the whole calendar month.
CREATE OR REPLACE VIEW v_utilisation WITH (security_invoker = true) AS
SELECT m.emp_id, m.emp_name, m.month, m.hours, m.billable_hours,
       round(100 * m.billable_hours / nullif(8 * (
           SELECT count(*) FROM generate_series(greatest(m.month, m.joined_at),
                                                least(m.month + interval '1 month - 1 day', CURRENT_DATE),
                                                interval '1 day') g
           WHERE extract(isodow FROM g) < 6), 0), 1) AS utilisation_pct
FROM (
    SELECT d.emp_id, d.emp_name, date_trunc('month', d.work_date)::date AS month, e.joined_at,
           sum(d.hours) AS hours, coalesce(sum(d.billable_hours), 0) AS billable_hours
    FROM v_daily_hours d JOIN employees e ON e.emp_id = d.emp_id
    GROUP BY d.emp_id, d.emp_name, date_trunc('month', d.work_date), e.joined_at
) m;
REFRESH MATERIALIZED VIEW mv_utilisation;

-- Approvals: managers see decisions on entries they can see (their reports) or made themselves.
ALTER TABLE approvals ENABLE ROW LEVEL SECURITY;
CREATE POLICY ap_read_all ON approvals FOR SELECT TO role_finance, role_admin, role_auditor USING (true);
CREATE POLICY ap_manager_read ON approvals FOR SELECT TO role_manager
    USING (approver_id = app_emp_id() OR entry_id IN (SELECT entry_id FROM timesheets));
CREATE POLICY ap_insert ON approvals FOR INSERT TO role_manager, role_admin
    WITH CHECK (approver_id = app_emp_id());

-- 4. The API resolves role and active status from the database on every request, so a
--    deactivation or role change takes effect immediately, not when the token expires.
CREATE OR REPLACE FUNCTION fn_session(p_emp_id INTEGER) RETURNS TABLE (role employee_role)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT e.role FROM employees e WHERE e.emp_id = p_emp_id AND e.is_active
$$;
REVOKE EXECUTE ON FUNCTION fn_session(INTEGER) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fn_session(INTEGER) TO login_app;

-- 5. Adjustments are fixed once created (their net-hours check ran at creation); only
--    status may change. The original is locked while the net check runs.
CREATE OR REPLACE FUNCTION trg_timesheets_lock() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'approved' THEN
        RAISE EXCEPTION 'timesheet entry % is approved and locked', OLD.entry_id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP = 'DELETE' THEN
        IF OLD.status <> 'draft' THEN
            RAISE EXCEPTION 'only draft entries can be deleted (entry % is %)', OLD.entry_id, OLD.status
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN OLD;
    END IF;
    IF (OLD.status = 'submitted' OR OLD.adjusts_entry_id IS NOT NULL)
       AND (NEW.emp_id, NEW.task_id, NEW.work_date, NEW.hours, NEW.is_billable, NEW.adjusts_entry_id)
           IS DISTINCT FROM (OLD.emp_id, OLD.task_id, OLD.work_date, OLD.hours, OLD.is_billable, OLD.adjusts_entry_id) THEN
        RAISE EXCEPTION 'entry % is % — only its status can change (delete a draft adjustment and create a new one)',
            OLD.entry_id, CASE WHEN OLD.adjusts_entry_id IS NOT NULL THEN 'an adjustment' ELSE 'submitted' END
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.status <> OLD.status AND NOT (
           (OLD.status IN ('draft', 'rejected') AND NEW.status = 'submitted')
        OR (OLD.status = 'submitted' AND NEW.status IN ('approved', 'rejected'))) THEN
        RAISE EXCEPTION 'illegal status change % → % on entry %', OLD.status, NEW.status, OLD.entry_id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION fn_create_adjustment(p_original_id BIGINT, p_hours_delta NUMERIC)
RETURNS BIGINT
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_orig timesheets;
    v_net  NUMERIC;
    v_id   BIGINT;
BEGIN
    -- FOR UPDATE: two concurrent adjustments of one entry can't both pass the net check.
    SELECT * INTO v_orig FROM timesheets WHERE entry_id = p_original_id FOR UPDATE;
    IF NOT FOUND OR (app_emp_id() IS NOT NULL AND v_orig.emp_id <> app_emp_id()) THEN
        RAISE EXCEPTION 'entry % is not one of your entries', p_original_id USING ERRCODE = 'no_data_found';
    END IF;
    IF v_orig.status <> 'approved' THEN
        RAISE EXCEPTION 'only approved entries need adjustments; edit entry % directly', p_original_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF v_orig.adjusts_entry_id IS NOT NULL THEN
        RAISE EXCEPTION 'adjust the original entry %, not an adjustment', v_orig.adjusts_entry_id
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT v_orig.hours + coalesce(sum(hours), 0) + p_hours_delta INTO v_net
    FROM timesheets WHERE adjusts_entry_id = p_original_id AND status <> 'rejected';
    IF v_net < 0 OR v_net > 24 THEN
        RAISE EXCEPTION 'adjusted total for entry % would be % hours (must stay within 0–24)', p_original_id, v_net
            USING ERRCODE = 'check_violation';
    END IF;
    INSERT INTO timesheets (emp_id, task_id, work_date, hours, is_billable, adjusts_entry_id)
    VALUES (v_orig.emp_id, v_orig.task_id, v_orig.work_date, p_hours_delta, v_orig.is_billable, p_original_id)
    RETURNING entry_id INTO v_id;
    RETURN v_id;
END $$;

-- 6. Verification also proves completeness: every approved decision must have its block.
--    Approvals are append-only, so this also exposes deleted newest blocks.
CREATE OR REPLACE FUNCTION fn_verify_ledger()
RETURNS TABLE (ok BOOLEAN, blocks_checked BIGINT, first_broken_block BIGINT, reason TEXT)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    WITH chain AS (
        SELECT b.block_id, b.record_hash, b.prev_hash,
               row_number() OVER w AS rn,
               lag(b.record_hash) OVER w AS expected_prev,
               CASE WHEN a.approval_id IS NULL OR t.entry_id IS NULL THEN NULL
                    ELSE ledger_record_hash(t, a, b.prev_hash) END AS recomputed
        FROM ledger_blocks b
        LEFT JOIN approvals a  ON a.approval_id = b.approval_id
        LEFT JOIN timesheets t ON t.entry_id = a.entry_id
        WINDOW w AS (ORDER BY b.block_id)
    ), broken AS (
        SELECT block_id,
               CASE
                   WHEN rn = 1 AND prev_hash <> repeat('0', 64) THEN 'genesis prev_hash is not zero'
                   WHEN rn > 1 AND prev_hash <> expected_prev   THEN 'prev_hash does not match previous block'
                   WHEN recomputed IS NULL                      THEN 'approved record is missing'
                   WHEN recomputed <> record_hash               THEN 'record_hash does not match approved data'
               END AS reason
        FROM chain
    ), first_bad AS (
        SELECT block_id, reason FROM broken WHERE reason IS NOT NULL ORDER BY block_id LIMIT 1
    ), unchained AS (
        SELECT count(*) AS n, min(a.approval_id) AS first_id
        FROM approvals a
        WHERE a.decision = 'approved'
          AND NOT EXISTS (SELECT 1 FROM ledger_blocks b WHERE b.approval_id = a.approval_id)
    )
    SELECT (SELECT count(*) = 0 FROM first_bad) AND u.n = 0,
           (SELECT count(*) FROM ledger_blocks),
           (SELECT block_id FROM first_bad),
           coalesce((SELECT reason FROM first_bad),
                    CASE WHEN u.n > 0 THEN u.n || ' approved decision(s) have no ledger block (first approval_id '
                                           || u.first_id || ')' END)
    FROM unchained u
$$;

-- 9a. Privacy: department summaries never show groups small enough to identify a person.
CREATE OR REPLACE VIEW v_risk_summary AS
SELECT d.dept_name, l.risk_level, count(*) AS employees
FROM (
    SELECT DISTINCT ON (emp_id) emp_id, risk_level
    FROM risk_scores WHERE emp_id IS NOT NULL
    ORDER BY emp_id, computed_at DESC, score_id DESC
) l
JOIN employees e   ON e.emp_id = l.emp_id
JOIN departments d ON d.dept_id = e.dept_id
GROUP BY d.dept_name, l.risk_level
HAVING count(*) >= 3;
