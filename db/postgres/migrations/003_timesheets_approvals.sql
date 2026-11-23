-- ChronoLedger — 003: timesheets and approvals, plus the rules that guard them
-- (F3 assigned-task check, F4 statuses, F7 hour limits, F8 approver rules,
--  F9 approved-row lock, F10 adjustment entries).

-- The API sets app.emp_id per transaction; NULL means a maintenance/superuser session.
CREATE OR REPLACE FUNCTION app_emp_id() RETURNS INTEGER
LANGUAGE sql STABLE AS $$ SELECT nullif(current_setting('app.emp_id', true), '')::int $$;

CREATE TABLE timesheets (
    entry_id         BIGSERIAL PRIMARY KEY,
    emp_id           INTEGER NOT NULL REFERENCES employees(emp_id),
    task_id          INTEGER NOT NULL REFERENCES tasks(task_id),
    work_date        DATE NOT NULL,
    hours            NUMERIC(5, 2) NOT NULL,
    is_billable      BOOLEAN NOT NULL DEFAULT TRUE,
    status           timesheet_status NOT NULL DEFAULT 'draft',
    adjusts_entry_id BIGINT REFERENCES timesheets(entry_id),  -- F10: correction of an approved entry
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- F7: normal entries are (0, 24]; adjustments may be negative but never zero.
    CHECK (
        (adjusts_entry_id IS NULL AND hours > 0 AND hours <= 24)
        OR (adjusts_entry_id IS NOT NULL AND hours <> 0 AND hours BETWEEN -24 AND 24)
    )
);

CREATE TABLE approvals (
    approval_id BIGSERIAL PRIMARY KEY,
    entry_id    BIGINT NOT NULL REFERENCES timesheets(entry_id),
    approver_id INTEGER NOT NULL REFERENCES employees(emp_id),
    decision    approval_decision NOT NULL,
    remark      TEXT,
    approved_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_timesheets_emp_date  ON timesheets(emp_id, work_date);
CREATE INDEX idx_timesheets_task      ON timesheets(task_id);
CREATE INDEX idx_timesheets_adjusts   ON timesheets(adjusts_entry_id) WHERE adjusts_entry_id IS NOT NULL;
-- Approval queue reads only submitted rows; a partial index keeps it small.
CREATE INDEX idx_timesheets_submitted ON timesheets(emp_id, work_date) WHERE status = 'submitted';
CREATE INDEX idx_approvals_approver   ON approvals(approver_id);
-- F9: exactly one approval per entry. Rejections can repeat (reject → edit → resubmit).
CREATE UNIQUE INDEX uq_approvals_one_approved ON approvals(entry_id) WHERE decision = 'approved';
CREATE INDEX idx_approvals_entry      ON approvals(entry_id);

-- F3: an entry must be on a task assigned to the employee (assignment live on work_date),
-- the task must not be closed, and its project must be active.
CREATE OR REPLACE FUNCTION trg_timesheets_check_assignment() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM assignments a
        JOIN tasks t    ON t.task_id = a.task_id
        JOIN projects p ON p.project_id = t.project_id
        WHERE a.emp_id = NEW.emp_id
          AND a.task_id = NEW.task_id
          AND a.assigned_on <= NEW.work_date
          AND (a.ended_on IS NULL OR a.ended_on >= NEW.work_date)
          AND t.status <> 'closed'
          AND p.status = 'active'
    ) THEN
        RAISE EXCEPTION 'employee % is not assigned to task % on an active project for %',
            NEW.emp_id, NEW.task_id, NEW.work_date
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER timesheets_check_assignment
    BEFORE INSERT OR UPDATE OF emp_id, task_id, work_date ON timesheets
    FOR EACH ROW EXECUTE FUNCTION trg_timesheets_check_assignment();

-- F9 + §5.1: approved rows are immutable; submitted rows only change status;
-- only drafts can be deleted.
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
    IF OLD.status = 'submitted' AND (NEW.emp_id, NEW.task_id, NEW.work_date, NEW.hours, NEW.is_billable, NEW.adjusts_entry_id)
            IS DISTINCT FROM (OLD.emp_id, OLD.task_id, OLD.work_date, OLD.hours, OLD.is_billable, OLD.adjusts_entry_id) THEN
        RAISE EXCEPTION 'entry % is submitted; only its status can change', OLD.entry_id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- Legal moves only: draft/rejected → submitted → approved/rejected.
    IF NEW.status <> OLD.status AND NOT (
           (OLD.status IN ('draft', 'rejected') AND NEW.status = 'submitted')
        OR (OLD.status = 'submitted' AND NEW.status IN ('approved', 'rejected'))) THEN
        RAISE EXCEPTION 'illegal status change % → % on entry %', OLD.status, NEW.status, OLD.entry_id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER timesheets_lock
    BEFORE UPDATE OR DELETE ON timesheets
    FOR EACH ROW EXECUTE FUNCTION trg_timesheets_lock();

-- F8: only submitted entries, never your own, only your direct reports (admins may approve
-- anyone's but their own), and the approver must be the logged-in user.
CREATE OR REPLACE FUNCTION trg_approvals_validate() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_owner   INTEGER;
    v_manager INTEGER;
    v_status  timesheet_status;
    v_role    employee_role;
BEGIN
    -- No row lock needed: a racing second decision fails on uq_approvals_one_approved or on
    -- the timesheets lock trigger once the first decision commits.
    SELECT t.emp_id, e.manager_id, t.status INTO v_owner, v_manager, v_status
    FROM timesheets t JOIN employees e ON e.emp_id = t.emp_id
    WHERE t.entry_id = NEW.entry_id;

    IF v_owner IS NULL THEN  -- missing, or hidden by row-level security (not your report)
        RAISE EXCEPTION 'entry % not found among your direct reports', NEW.entry_id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF v_status IS DISTINCT FROM 'submitted' THEN
        RAISE EXCEPTION 'entry % is % — only submitted entries can be decided', NEW.entry_id, v_status
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.approver_id = v_owner THEN
        RAISE EXCEPTION 'an approver cannot decide their own entry' USING ERRCODE = 'check_violation';
    END IF;
    IF app_emp_id() IS NOT NULL AND NEW.approver_id <> app_emp_id() THEN
        RAISE EXCEPTION 'approver_id must be the logged-in user' USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT role INTO v_role FROM employees WHERE emp_id = NEW.approver_id;
    IF v_role <> 'admin' AND v_manager IS DISTINCT FROM NEW.approver_id THEN
        RAISE EXCEPTION 'employee % is not the manager of the entry owner', NEW.approver_id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.approved_at := now();
    RETURN NEW;
END $$;

CREATE TRIGGER approvals_validate
    BEFORE INSERT ON approvals
    FOR EACH ROW EXECUTE FUNCTION trg_approvals_validate();

-- APPROVALS rows are permanent (§5.1).
CREATE OR REPLACE FUNCTION trg_block_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'insufficient_privilege';
END $$;

CREATE TRIGGER approvals_append_only
    BEFORE UPDATE OR DELETE ON approvals
    FOR EACH ROW EXECUTE FUNCTION trg_block_change();
CREATE TRIGGER approvals_no_truncate
    BEFORE TRUNCATE ON approvals
    FOR EACH STATEMENT EXECUTE FUNCTION trg_block_change();
