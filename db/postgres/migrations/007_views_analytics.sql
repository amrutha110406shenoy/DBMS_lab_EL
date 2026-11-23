-- ChronoLedger — 007: costing and analytics (F15, F16, F17).
-- Overtime means more than 9 hours in a day or 45 in an ISO week (agreed with the team).
-- Plain views by design: materialize only what the load test shows is slow.

-- F15: cost per entry using the rate effective on work_date. The range predicate matches
-- the billing_rates EXCLUDE constraint's expression, so it can use that GiST index.
CREATE VIEW v_entry_cost AS
SELECT t.entry_id, t.emp_id, e.name AS emp_name, e.dept_id, d.dept_name,
       t.task_id, tk.title AS task_title, tk.project_id, p.project_name, p.client_id, c.client_name,
       t.work_date, t.hours, t.is_billable, t.status, t.adjusts_entry_id,
       r.hourly_rate, round(t.hours * r.hourly_rate, 2) AS cost
FROM timesheets t
JOIN employees e   ON e.emp_id = t.emp_id
LEFT JOIN departments d ON d.dept_id = e.dept_id
JOIN tasks tk      ON tk.task_id = t.task_id
JOIN projects p    ON p.project_id = tk.project_id
JOIN clients c     ON c.client_id = p.client_id
LEFT JOIN billing_rates r
       ON r.emp_id = t.emp_id
      AND daterange(r.effective_from, COALESCE(r.effective_to, 'infinity'::date), '[]') @> t.work_date;

CREATE OR REPLACE FUNCTION fn_compute_cost(p_entry_id BIGINT) RETURNS NUMERIC
LANGUAGE sql STABLE AS $$ SELECT cost FROM v_entry_cost WHERE entry_id = p_entry_id $$;

-- F15 roll-ups over approved hours: client → project → task (ROLLUP gives every subtotal),
-- and department separately. level is a GROUPING bitmask: 0 task, 1 project subtotal,
-- 3 client subtotal, 7 grand total.
CREATE VIEW v_cost_rollup AS
SELECT client_name, project_name, task_title,
       sum(hours) AS hours,
       sum(cost) FILTER (WHERE is_billable) AS billable_amount,
       sum(cost) AS total_cost,
       GROUPING(client_name, project_name, task_title) AS level
FROM v_entry_cost
WHERE status = 'approved'
GROUP BY ROLLUP (client_name, project_name, task_title);

CREATE VIEW v_cost_by_department AS
SELECT dept_name, sum(hours) AS hours, sum(cost) AS total_cost,
       sum(cost) FILTER (WHERE is_billable) AS billable_amount
FROM v_entry_cost
WHERE status = 'approved'
GROUP BY dept_name;

-- F16: only approved, ledger-confirmed billable hours, with the hash proving each one.
-- Adjustment entries appear as their own rows, so an invoice shows original + correction.
CREATE VIEW v_invoice_support AS
SELECT ec.client_id, ec.client_name, ec.project_id, ec.project_name, ec.entry_id,
       ec.adjusts_entry_id, ec.emp_name, ec.task_title, ec.work_date, ec.hours,
       ec.hourly_rate, ec.cost, a.approved_at, b.block_id, b.record_hash
FROM v_entry_cost ec
JOIN approvals a     ON a.entry_id = ec.entry_id AND a.decision = 'approved'
JOIN ledger_blocks b ON b.approval_id = a.approval_id
WHERE ec.is_billable;

-- F17 building block: hours per employee per day (submitted + approved; drafts are not real yet).
CREATE VIEW v_daily_hours AS
SELECT t.emp_id, e.name AS emp_name, t.work_date,
       sum(t.hours) AS hours,
       sum(t.hours) FILTER (WHERE t.is_billable) AS billable_hours,
       extract(isodow FROM t.work_date) IN (6, 7) AS is_weekend
FROM timesheets t
JOIN employees e ON e.emp_id = t.emp_id
WHERE t.status IN ('submitted', 'approved')
GROUP BY t.emp_id, e.name, t.work_date;

-- F17 utilisation: billable hours / (weekdays in month × 8h capacity).
CREATE VIEW v_utilisation AS
SELECT m.emp_id, m.emp_name, m.month, m.hours, m.billable_hours,
       round(100 * m.billable_hours / (8 * (
           SELECT count(*) FROM generate_series(m.month, m.month + interval '1 month - 1 day', interval '1 day') g
           WHERE extract(isodow FROM g) < 6)), 1) AS utilisation_pct
FROM (
    SELECT emp_id, emp_name, date_trunc('month', work_date)::date AS month,
           sum(hours) AS hours, coalesce(sum(billable_hours), 0) AS billable_hours
    FROM v_daily_hours
    GROUP BY emp_id, emp_name, date_trunc('month', work_date)
) m;

-- F17 overtime days and weeks, with a running weekly total (window function).
CREATE VIEW v_overtime_days AS
SELECT emp_id, emp_name, work_date, hours, hours - 9 AS overtime_hours, is_weekend
FROM v_daily_hours
WHERE hours > 9;

CREATE VIEW v_overtime_weeks AS
SELECT emp_id, emp_name, week_start, hours, hours - 45 AS overtime_hours
FROM (
    SELECT emp_id, emp_name, date_trunc('week', work_date)::date AS week_start, sum(hours) AS hours
    FROM v_daily_hours
    GROUP BY emp_id, emp_name, date_trunc('week', work_date)
) w
WHERE hours > 45;

CREATE VIEW v_weekend_hours AS
SELECT emp_id, emp_name, date_trunc('month', work_date)::date AS month,
       sum(hours) AS weekend_hours, count(*) AS weekend_days
FROM v_daily_hours
WHERE is_weekend
GROUP BY emp_id, emp_name, date_trunc('month', work_date);

-- F17 overtime streaks: consecutive calendar days over 9h (gaps-and-islands). Consecutive
-- dates minus their row_number collapse to the same anchor date, which names the island.
CREATE VIEW v_overtime_streaks AS
SELECT emp_id, emp_name, min(work_date) AS streak_start, max(work_date) AS streak_end,
       count(*) AS streak_days, sum(hours) AS streak_hours
FROM (
    SELECT emp_id, emp_name, work_date, hours,
           work_date - (row_number() OVER (PARTITION BY emp_id ORDER BY work_date))::int AS island
    FROM v_overtime_days
) s
GROUP BY emp_id, emp_name, island;

-- F17 budget burn per project: actuals vs budget vs time elapsed.
CREATE VIEW v_budget_burn AS
SELECT p.project_id, p.project_name, c.client_name, p.status, p.start_date, p.end_date,
       p.budget_hours, p.budget_amount,
       coalesce(sum(ec.hours), 0) AS hours_used,
       coalesce(sum(ec.cost), 0)  AS cost_used,
       round(100 * coalesce(sum(ec.hours), 0) / nullif(p.budget_hours, 0), 1)  AS pct_hours_used,
       round(100 * coalesce(sum(ec.cost), 0)  / nullif(p.budget_amount, 0), 1) AS pct_budget_used,
       round(100 * least(greatest(CURRENT_DATE - p.start_date, 0), p.end_date - p.start_date)
             / nullif(p.end_date - p.start_date, 0)::numeric, 1)                AS pct_time_elapsed
FROM projects p
JOIN clients c ON c.client_id = p.client_id
LEFT JOIN v_entry_cost ec ON ec.project_id = p.project_id AND ec.status = 'approved'
GROUP BY p.project_id, c.client_name;

-- F17 burn curve: cumulative approved cost per project by week (running SUM window).
CREATE VIEW v_budget_burn_weekly AS
SELECT project_id, project_name, week_start, week_cost,
       sum(week_cost) OVER (PARTITION BY project_id ORDER BY week_start) AS cumulative_cost,
       budget_amount
FROM (
    SELECT ec.project_id, ec.project_name, date_trunc('week', ec.work_date)::date AS week_start,
           sum(ec.cost) AS week_cost, p.budget_amount
    FROM v_entry_cost ec
    JOIN projects p ON p.project_id = ec.project_id
    WHERE ec.status = 'approved'
    GROUP BY ec.project_id, ec.project_name, date_trunc('week', ec.work_date), p.budget_amount
) w;
