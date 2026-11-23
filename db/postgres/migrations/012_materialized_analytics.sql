-- ChronoLedger — 012: materialize the analytics the load test measured as slow.
-- At 200 concurrent users these three views took ~5 Postgres cores (22–54 ms of window
-- functions over the whole history per request; p95 1.5–2.7 s). Dashboards read the
-- snapshots instead; the scheduler refreshes them CONCURRENTLY (readers never block)
-- every minute, so figures are at most ~60 s old. The plain v_* views stay as the
-- always-fresh definitions.

CREATE MATERIALIZED VIEW mv_utilisation AS SELECT * FROM v_utilisation;
CREATE UNIQUE INDEX uq_mv_utilisation ON mv_utilisation (emp_id, month);  -- CONCURRENTLY needs one
CREATE INDEX idx_mv_utilisation_order ON mv_utilisation (month DESC, emp_id);

CREATE MATERIALIZED VIEW mv_budget_burn AS SELECT * FROM v_budget_burn;
CREATE UNIQUE INDEX uq_mv_budget_burn ON mv_budget_burn (project_id);

CREATE MATERIALIZED VIEW mv_overtime_streaks AS SELECT * FROM v_overtime_streaks;
CREATE UNIQUE INDEX uq_mv_overtime_streaks ON mv_overtime_streaks (emp_id, streak_start);
CREATE INDEX idx_mv_overtime_streaks_order ON mv_overtime_streaks (streak_days DESC, streak_hours DESC);

GRANT SELECT ON mv_utilisation, mv_budget_burn, mv_overtime_streaks
    TO role_manager, role_project_manager, role_hr, role_finance, role_admin, role_auditor;

CREATE OR REPLACE FUNCTION fn_refresh_analytics() RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    REFRESH MATERIALIZED VIEW CONCURRENTLY mv_utilisation;
    REFRESH MATERIALIZED VIEW CONCURRENTLY mv_budget_burn;
    REFRESH MATERIALIZED VIEW CONCURRENTLY mv_overtime_streaks;
END $$;
REVOKE EXECUTE ON FUNCTION fn_refresh_analytics() FROM PUBLIC;
