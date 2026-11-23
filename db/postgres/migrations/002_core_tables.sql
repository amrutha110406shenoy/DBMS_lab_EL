-- ChronoLedger — 002: master data (departments, employees, clients, projects, tasks,
-- assignments, billing_rates). Mirrors the ERD; see README for the two columns added
-- beyond the ERD (employees.password_hash, employees.is_active) and why.

CREATE TABLE IF NOT EXISTS departments (
    dept_id      SERIAL PRIMARY KEY,
    dept_name    TEXT NOT NULL UNIQUE,
    head_emp_id  INTEGER,                 -- FK to employees added below (circular ref)
    is_active    BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS employees (
    emp_id        SERIAL PRIMARY KEY,
    dept_id       INTEGER REFERENCES departments(dept_id),
    manager_id    INTEGER REFERENCES employees(emp_id),
    name          TEXT NOT NULL,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,          -- extension: needed for login (F21 dashboards)
    role          employee_role NOT NULL DEFAULT 'employee',
    joined_at     DATE NOT NULL DEFAULT CURRENT_DATE,
    is_active     BOOLEAN NOT NULL DEFAULT TRUE  -- extension: soft delete (§5.1)
);

ALTER TABLE departments
    ADD CONSTRAINT fk_departments_head_emp
    FOREIGN KEY (head_emp_id) REFERENCES employees(emp_id);

CREATE TABLE IF NOT EXISTS clients (
    client_id     SERIAL PRIMARY KEY,
    client_name   TEXT NOT NULL,
    contact_email TEXT,
    billing_terms TEXT,
    is_active     BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS projects (
    project_id    SERIAL PRIMARY KEY,
    client_id     INTEGER NOT NULL REFERENCES clients(client_id),
    project_name  TEXT NOT NULL,
    start_date    DATE NOT NULL,
    end_date      DATE,
    budget_hours  NUMERIC(10, 2) NOT NULL CHECK (budget_hours >= 0),
    budget_amount NUMERIC(12, 2) NOT NULL CHECK (budget_amount >= 0),
    status        project_status NOT NULL DEFAULT 'active',
    CHECK (end_date IS NULL OR end_date >= start_date)
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id         SERIAL PRIMARY KEY,
    project_id      INTEGER NOT NULL REFERENCES projects(project_id),
    title           TEXT NOT NULL,
    estimated_hours NUMERIC(10, 2) CHECK (estimated_hours IS NULL OR estimated_hours >= 0),
    status          task_status NOT NULL DEFAULT 'open'
);

CREATE TABLE IF NOT EXISTS assignments (
    assign_id   SERIAL PRIMARY KEY,
    emp_id      INTEGER NOT NULL REFERENCES employees(emp_id),
    task_id     INTEGER NOT NULL REFERENCES tasks(task_id),
    assigned_on DATE NOT NULL DEFAULT CURRENT_DATE,
    ended_on    DATE,                      -- §5.1: "otherwise end-dated" instead of delete
    UNIQUE (emp_id, task_id)
);

-- F2/EXCLUDE: a rate period's [effective_from, effective_to] range (open end = infinity)
-- may not overlap another period for the same employee.
CREATE TABLE IF NOT EXISTS billing_rates (
    rate_id        SERIAL PRIMARY KEY,
    emp_id         INTEGER NOT NULL REFERENCES employees(emp_id),
    hourly_rate    NUMERIC(10, 2) NOT NULL CHECK (hourly_rate > 0),
    effective_from DATE NOT NULL,
    effective_to   DATE,
    CHECK (effective_to IS NULL OR effective_to >= effective_from),
    EXCLUDE USING gist (
        emp_id WITH =,
        daterange(effective_from, COALESCE(effective_to, 'infinity'::date), '[]') WITH &&
    )
);

CREATE INDEX IF NOT EXISTS idx_employees_dept_id    ON employees(dept_id);
CREATE INDEX IF NOT EXISTS idx_employees_manager_id ON employees(manager_id);
CREATE INDEX IF NOT EXISTS idx_departments_head_emp  ON departments(head_emp_id);
CREATE INDEX IF NOT EXISTS idx_projects_client_id   ON projects(client_id);
CREATE INDEX IF NOT EXISTS idx_tasks_project_id     ON tasks(project_id);
CREATE INDEX IF NOT EXISTS idx_assignments_emp_id   ON assignments(emp_id);
CREATE INDEX IF NOT EXISTS idx_assignments_task_id  ON assignments(task_id);
CREATE INDEX IF NOT EXISTS idx_billing_rates_emp_id ON billing_rates(emp_id);
