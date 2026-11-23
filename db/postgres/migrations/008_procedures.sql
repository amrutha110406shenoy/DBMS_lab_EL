-- ChronoLedger — 008: stored procedures the API calls.
-- SECURITY DEFINER ones do privileged steps (status changes, adjustments, login) that the
-- caller's role is deliberately not granted directly, and check ownership themselves.

-- F7: totals for the warning shown after a save (drafts count — the employee is logging them).
CREATE OR REPLACE FUNCTION fn_hours_totals(p_emp_id INTEGER, p_date DATE)
RETURNS TABLE (day_total NUMERIC, week_total NUMERIC)
LANGUAGE sql STABLE AS $$
    SELECT coalesce(sum(hours) FILTER (WHERE work_date = p_date), 0),
           coalesce(sum(hours), 0)
    FROM timesheets
    WHERE emp_id = p_emp_id
      AND status <> 'rejected'
      AND work_date >= date_trunc('week', p_date)::date
      AND work_date <  date_trunc('week', p_date)::date + 7
$$;

-- F4 / DFD 3.4: draft or rejected → submitted, own entries only.
CREATE OR REPLACE FUNCTION fn_submit_timesheet(p_entry_id BIGINT) RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    UPDATE timesheets SET status = 'submitted'
    WHERE entry_id = p_entry_id
      AND status IN ('draft', 'rejected')
      AND (app_emp_id() IS NULL OR emp_id = app_emp_id());
    IF NOT FOUND THEN
        RAISE EXCEPTION 'entry % is not one of your draft or rejected entries', p_entry_id
            USING ERRCODE = 'no_data_found';
    END IF;
END $$;

-- F10 / §5.2: corrections to approved hours are new entries that go through approval and
-- get their own ledger block. The original is never touched.
CREATE OR REPLACE FUNCTION fn_create_adjustment(p_original_id BIGINT, p_hours_delta NUMERIC)
RETURNS BIGINT
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_orig timesheets;
    v_net  NUMERIC;
    v_id   BIGINT;
BEGIN
    SELECT * INTO v_orig FROM timesheets WHERE entry_id = p_original_id;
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

-- F2 / §5.1: a new rate closes the open period the day before and starts a new one.
-- Overlaps are still rejected by the EXCLUDE constraint.
CREATE OR REPLACE FUNCTION fn_set_billing_rate(p_emp_id INTEGER, p_rate NUMERIC, p_from DATE)
RETURNS INTEGER
LANGUAGE plpgsql AS $$
DECLARE
    v_id INTEGER;
BEGIN
    UPDATE billing_rates SET effective_to = p_from - 1
    WHERE emp_id = p_emp_id AND effective_to IS NULL AND effective_from < p_from;
    INSERT INTO billing_rates (emp_id, hourly_rate, effective_from)
    VALUES (p_emp_id, p_rate, p_from)
    RETURNING rate_id INTO v_id;
    RETURN v_id;
END $$;

-- Login matches email case-insensitively, so uniqueness must be case-insensitive too.
CREATE UNIQUE INDEX uq_employees_email_lower ON employees (lower(email));

-- DFD 1.1: password check happens in the database; the hash never leaves it.
CREATE OR REPLACE FUNCTION fn_login(p_email TEXT, p_password TEXT)
RETURNS TABLE (emp_id INTEGER, name TEXT, role employee_role)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT e.emp_id, e.name, e.role
    FROM employees e
    WHERE lower(e.email) = lower(p_email)
      AND e.is_active
      AND e.password_hash = crypt(p_password, e.password_hash)
$$;
