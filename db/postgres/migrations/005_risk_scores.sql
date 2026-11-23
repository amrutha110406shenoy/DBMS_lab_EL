-- ChronoLedger — 005: ML risk scores (F19, F20, §5.1, §5.4).
-- One row per employee (burnout) or per project (drift) per scoring run. Rows are never
-- updated; each run appends. risk_level is derived from HR-owned thresholds (DFD 7.6).

CREATE TABLE risk_thresholds (
    kind   TEXT PRIMARY KEY CHECK (kind IN ('burnout', 'drift')),
    medium NUMERIC(4, 3) NOT NULL,
    high   NUMERIC(4, 3) NOT NULL,
    CHECK (0 < medium AND medium < high AND high <= 1)
);
INSERT INTO risk_thresholds VALUES ('burnout', 0.40, 0.70), ('drift', 0.40, 0.70);

CREATE TABLE risk_scores (
    score_id          BIGSERIAL PRIMARY KEY,
    emp_id            INTEGER REFERENCES employees(emp_id),
    project_id        INTEGER REFERENCES projects(project_id),
    burnout_score     NUMERIC(5, 4) CHECK (burnout_score BETWEEN 0 AND 1),
    drift_score       NUMERIC(5, 4) CHECK (drift_score BETWEEN 0 AND 1),
    risk_level        risk_level NOT NULL,
    factors           JSONB NOT NULL DEFAULT '[]',  -- F20: top contributing features
    model_version     TEXT NOT NULL,                -- §5.4
    data_window_start DATE NOT NULL,                -- §5.4
    data_window_end   DATE NOT NULL,
    computed_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (
        (emp_id IS NOT NULL AND burnout_score IS NOT NULL AND project_id IS NULL AND drift_score IS NULL)
        OR (project_id IS NOT NULL AND drift_score IS NOT NULL AND emp_id IS NULL AND burnout_score IS NULL)
    ),
    CHECK (data_window_end >= data_window_start)
);

CREATE INDEX idx_risk_scores_emp     ON risk_scores(emp_id, computed_at DESC) WHERE emp_id IS NOT NULL;
CREATE INDEX idx_risk_scores_project ON risk_scores(project_id, computed_at DESC) WHERE project_id IS NOT NULL;

CREATE TABLE risk_scores_archive (LIKE risk_scores INCLUDING ALL);

CREATE OR REPLACE FUNCTION trg_risk_level() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_score NUMERIC := coalesce(NEW.burnout_score, NEW.drift_score);
    v_t     risk_thresholds;
BEGIN
    SELECT * INTO v_t FROM risk_thresholds
    WHERE kind = CASE WHEN NEW.emp_id IS NOT NULL THEN 'burnout' ELSE 'drift' END;
    NEW.risk_level := CASE WHEN v_score >= v_t.high THEN 'high'
                           WHEN v_score >= v_t.medium THEN 'medium'
                           ELSE 'low' END;
    RETURN NEW;
END $$;

CREATE TRIGGER risk_scores_level
    BEFORE INSERT ON risk_scores
    FOR EACH ROW EXECUTE FUNCTION trg_risk_level();

CREATE TRIGGER risk_scores_no_update
    BEFORE UPDATE ON risk_scores
    FOR EACH ROW EXECUTE FUNCTION trg_block_change();

-- Latest score per employee and per project. security_invoker so the RLS in 009 applies.
CREATE VIEW v_risk_latest WITH (security_invoker = true) AS
SELECT DISTINCT ON (coalesce(r.emp_id, -r.project_id))
       r.score_id, r.emp_id, e.name AS emp_name, r.project_id, p.project_name,
       r.burnout_score, r.drift_score, r.risk_level, r.factors, r.model_version,
       r.data_window_start, r.data_window_end, r.computed_at
FROM risk_scores r
LEFT JOIN employees e ON e.emp_id = r.emp_id
LEFT JOIN projects p  ON p.project_id = r.project_id
ORDER BY coalesce(r.emp_id, -r.project_id), r.computed_at DESC, r.score_id DESC;

-- Privacy NFR: everyone else sees only department-level counts, never individual scores.
CREATE VIEW v_risk_summary AS
SELECT d.dept_name, l.risk_level, count(*) AS employees
FROM (
    SELECT DISTINCT ON (emp_id) emp_id, risk_level
    FROM risk_scores WHERE emp_id IS NOT NULL
    ORDER BY emp_id, computed_at DESC, score_id DESC
) l
JOIN employees e   ON e.emp_id = l.emp_id
JOIN departments d ON d.dept_id = e.dept_id
GROUP BY d.dept_name, l.risk_level;

-- §5.3 quarterly archival: move scores older than the cutoff out of the hot table.
CREATE OR REPLACE FUNCTION fn_archive_risk_scores(p_cutoff TIMESTAMPTZ) RETURNS BIGINT
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    WITH moved AS (DELETE FROM risk_scores WHERE computed_at < p_cutoff RETURNING *),
         ins   AS (INSERT INTO risk_scores_archive SELECT * FROM moved RETURNING 1)
    SELECT count(*) FROM ins
$$;
