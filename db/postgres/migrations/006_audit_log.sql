-- ChronoLedger — 006: audit log of master-data and admin changes
-- (Security NFR "audit log of admin actions"; §5.4 "logged with user, timestamp and reason").
-- The API sets app.emp_id and, when given, app.reason for the transaction.

CREATE TABLE audit_log (
    audit_id   BIGSERIAL PRIMARY KEY,
    table_name TEXT NOT NULL,
    op         TEXT NOT NULL,
    row_pk     TEXT NOT NULL,
    old_row    JSONB,
    new_row    JSONB,
    changed_by INTEGER,          -- NULL = maintenance session (migration, seed, job)
    reason     TEXT,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_audit_log_table_time ON audit_log(table_name, changed_at DESC);

-- TG_ARGV[0] names the primary-key column. password_hash never reaches the log.
CREATE OR REPLACE FUNCTION trg_audit() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_old JSONB := CASE WHEN TG_OP <> 'INSERT' THEN to_jsonb(OLD) - 'password_hash' END;
    v_new JSONB := CASE WHEN TG_OP <> 'DELETE' THEN to_jsonb(NEW) - 'password_hash' END;
BEGIN
    IF TG_OP = 'UPDATE' AND v_old = v_new THEN
        RETURN NULL;  -- password-only change: nothing loggable
    END IF;
    INSERT INTO audit_log (table_name, op, row_pk, old_row, new_row, changed_by, reason)
    VALUES (TG_TABLE_NAME, TG_OP, coalesce(v_new, v_old) ->> TG_ARGV[0], v_old, v_new,
            app_emp_id(), nullif(current_setting('app.reason', true), ''));
    RETURN NULL;
END $$;

CREATE TRIGGER audit_departments     AFTER INSERT OR UPDATE OR DELETE ON departments     FOR EACH ROW EXECUTE FUNCTION trg_audit('dept_id');
CREATE TRIGGER audit_employees       AFTER INSERT OR UPDATE OR DELETE ON employees       FOR EACH ROW EXECUTE FUNCTION trg_audit('emp_id');
CREATE TRIGGER audit_clients         AFTER INSERT OR UPDATE OR DELETE ON clients         FOR EACH ROW EXECUTE FUNCTION trg_audit('client_id');
CREATE TRIGGER audit_projects        AFTER INSERT OR UPDATE OR DELETE ON projects        FOR EACH ROW EXECUTE FUNCTION trg_audit('project_id');
CREATE TRIGGER audit_tasks           AFTER INSERT OR UPDATE OR DELETE ON tasks           FOR EACH ROW EXECUTE FUNCTION trg_audit('task_id');
CREATE TRIGGER audit_assignments     AFTER INSERT OR UPDATE OR DELETE ON assignments     FOR EACH ROW EXECUTE FUNCTION trg_audit('assign_id');
CREATE TRIGGER audit_billing_rates   AFTER INSERT OR UPDATE OR DELETE ON billing_rates   FOR EACH ROW EXECUTE FUNCTION trg_audit('rate_id');
CREATE TRIGGER audit_risk_thresholds AFTER INSERT OR UPDATE OR DELETE ON risk_thresholds FOR EACH ROW EXECUTE FUNCTION trg_audit('kind');

CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION trg_block_change();
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION trg_block_change();

-- §5.1: a budget change must carry a reason. Maintenance sessions (no app.emp_id) are exempt.
CREATE OR REPLACE FUNCTION trg_projects_budget_reason() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF app_emp_id() IS NOT NULL
       AND (NEW.budget_hours, NEW.budget_amount) IS DISTINCT FROM (OLD.budget_hours, OLD.budget_amount)
       AND nullif(current_setting('app.reason', true), '') IS NULL THEN
        RAISE EXCEPTION 'a reason is required to change a project budget' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER projects_budget_reason
    BEFORE UPDATE OF budget_hours, budget_amount ON projects
    FOR EACH ROW EXECUTE FUNCTION trg_projects_budget_reason();

-- §5.1: billing rates are never overwritten — only an open period may be closed.
CREATE OR REPLACE FUNCTION trg_billing_rates_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'billing rates are never deleted' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF (NEW.emp_id, NEW.hourly_rate, NEW.effective_from) IS DISTINCT FROM (OLD.emp_id, OLD.hourly_rate, OLD.effective_from)
       OR OLD.effective_to IS NOT NULL THEN
        RAISE EXCEPTION 'billing rate % can only have its open effective_to set', OLD.rate_id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER billing_rates_guard
    BEFORE UPDATE OR DELETE ON billing_rates
    FOR EACH ROW EXECUTE FUNCTION trg_billing_rates_guard();
