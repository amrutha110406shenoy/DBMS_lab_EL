-- Employees may read their own burnout indicator (and nobody else's). The report's role table
-- gives employees "own indicators"; the privacy NFR still holds because RLS limits the rows.
GRANT SELECT ON risk_scores, v_risk_latest TO role_employee;
CREATE POLICY rs_employee ON risk_scores FOR SELECT TO role_employee
    USING (emp_id = app_emp_id());
