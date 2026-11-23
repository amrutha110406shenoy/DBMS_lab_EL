# ChronoLedger — Build Plan

## Context

`DBMS_lab_EL` currently contains only the four source documents (synopsis, system
requirements, ERD, DFD) and an empty git repo. The task is to build the actual
ChronoLedger system they describe: a hybrid PostgreSQL + MongoDB timesheet/project-cost
system for an IT services company, where every approved timesheet is hash-chained into
an append-only ledger, and an ML layer predicts burnout and budget-drift risk.

Per the user's scope choices, this will be a **DB-centric demo**: the real engineering
weight sits in PostgreSQL (schema, triggers, stored procedures, views/window functions,
roles) and MongoDB (collections, validators, indexes), with a thin FastAPI service layer
and a minimal vanilla-JS frontend used only to demonstrate the flows end-to-end. It runs
via **Docker Compose**. The ML layer uses **real trained scikit-learn models** on
synthetic seed data (no production history exists yet).

This plan is informed by a full read of all four source documents (synopsis, the 22
functional + 10 non-functional requirement tables, the ERD, and all DFD levels 0–2) —
not by codebase exploration, since there is no existing code.

## Architecture Summary

```
Employee/Manager/Admin/HR/Finance/Auditor (browser)
        │  fetch() JSON
        ▼
  FastAPI backend (thin orchestration + RBAC + Mongo glue + ML)
        │                                   │
        ▼                                   ▼
  PostgreSQL 15                         MongoDB 6
  (source of truth; triggers,           (activity_events, timer_pings,
   procedures, views, ledger,            edit_history, task_comments)
   roles)
        ▲                                   ▲
        └──────────── jobs/scheduler ───────┘
         (reconciliation, ledger verify, digest export,
          feature build + risk scoring, archival)
```

Business rules live in PostgreSQL (triggers + PL/pgSQL procedures/functions), not in
Python — this is the DBMS-course-appropriate design and directly satisfies the
requirement doc's explicit call for "triggers, stored procedures, views, window
functions" in PostgreSQL. FastAPI calls these procedures/functions and does the
Mongo-side writes; it does not reimplement the rules.

**Deliberate, justified extensions to the given ERD** (the ERD is explicitly scoped as
"core schema" — these are needed to satisfy the requirements doc, not contradictions):
- `EMPLOYEES.password_hash` — login is required for role-based dashboards (F21).
- `RISK_SCORES.model_version`, `.data_window_start`, `.data_window_end`, `.risk_level` —
  required verbatim by §5.4 ("each RISK_SCORES run records the model version and the
  data window used") and F19 ("classify as Low, Medium or High").
- `AUDIT_LOG` table (generic, trigger-fed) — required by the Security NFR ("audit log of
  admin actions") and §5.4 ("master-data changes... logged with user, timestamp, reason").
- `schema_migrations` table — required by the Maintainability NFR ("versioned schema
  migrations").

## Directory Layout

```
DBMS_lab_EL/
  docker-compose.yml
  .env.example
  README.md                        (setup, demo script, requirement-traceability table)
  db/
    postgres/
      migrations/
        001_extensions_types.sql    (pgcrypto, btree_gist, ENUM types)
        002_core_tables.sql         (departments, employees, clients, projects, tasks,
                                      assignments, billing_rates — with EXCLUDE constraint
                                      for non-overlapping rate periods)
        003_timesheets_approvals.sql(timesheets, approvals, lock trigger, one-approval
                                      and no-self-approval triggers)
        004_ledger.sql              (ledger_blocks, SHA-256 chain trigger (SECURITY
                                      DEFINER), append-only triggers incl. TRUNCATE,
                                      REVOKEs, fn_verify_ledger())
        005_risk_scores.sql
        006_audit_log.sql           (audit_log table + generic trigger fn)
        007_views_analytics.sql     (utilisation, overtime, weekend hours, overtime
                                      streaks via window functions, budget burn, cost
                                      roll-ups, invoice-support view)
        008_procedures.sql          (fn_submit_timesheet, fn_approve_entry,
                                      fn_create_adjustment, fn_compute_cost)
        009_roles_rbac.sql          (login_app role + group roles per F21 audiences;
                                      least-privilege GRANTs)
      seed/seed_data.sql            (demo departments/employees/clients/projects/tasks/
                                      assignments/rates + a few sample timesheets)
    mongo/init/init_collections.js  (activity_events, timer_pings, edit_history,
                                      task_comments — validators + indexes + TTL)
  backend/
    app/
      main.py                       (FastAPI app, static frontend mount)
      config.py
      db/postgres.py                (psycopg2 pool; per-request SET LOCAL ROLE)
      db/mongo.py                   (pymongo client)
      db/migrate.py                 (tiny versioned migration runner)
      auth.py                       (login, JWT issue/verify, role→DB-role mapping)
      routers/
        auth_router.py
        master_data.py               F1–F3
        timesheets.py                F4–F7 (+ Mongo timer_pings/activity_events/edit_history)
        approvals.py                 F8–F10
        ledger.py                    F11–F14 (verify, digest export)
        billing.py                   F15–F17
        risk.py                      F18–F20
        reports.py                   F21–F22 (CSV/PDF export)
      services/
        reconciliation.py
        risk_features.py             (Mongo aggregation + SQL feature extraction)
      ml/
        synth_data.py                (synthetic employee/project history generator)
        train_model.py                (trains + persists burnout/drift models via joblib)
        score.py                      (daily scoring job → RISK_SCORES)
        models/                       (joblib artifacts, gitignored)
      jobs/run_daily.py              (orchestrates verify/reconcile/score/digest/archive)
    requirements.txt
    Dockerfile
    tests/
      test_ledger_chain.py
      test_approval_rules.py
      test_billing_rate_overlap.py
      test_reconciliation.py
      test_risk_scoring.py
  frontend/
    index.html / app.js / styles.css  (single-page, tab-based: Login, Employee timer+
                                        timesheet, Manager approval queue, Admin master
                                        data, Ledger status, Finance billing, HR risk —
                                        vanilla JS fetch, Chart.js via CDN for 2–3 charts)
```

## Key Mechanisms

- **Hash chain (F11–F13):** `AFTER INSERT ON approvals` trigger, `SECURITY DEFINER`,
  owned by a privileged role. On an `approved` decision it fetches the timesheet row,
  computes `record_hash = encode(digest(row_data || prev_hash, 'sha256'), 'hex')` using
  `pgcrypto`, reads `prev_hash` from the latest `ledger_blocks` row (genesis = 64 zeros),
  and inserts the new block. `fn_verify_ledger()` recomputes every hash in block order and
  returns the first mismatching `block_id`, or OK.
- **Append-only enforcement (F12):** `REVOKE UPDATE, DELETE, TRUNCATE` from all app
  roles, plus defense-in-depth `BEFORE UPDATE OR DELETE` row trigger and a
  `BEFORE TRUNCATE FOR EACH STATEMENT` trigger, both raising an exception unconditionally.
- **Approved-row lock (F9):** `BEFORE UPDATE OR DELETE ON timesheets` trigger blocking
  any change when `OLD.status = 'approved'`.
- **No self-approval / one approval per entry (F8–F9):** `BEFORE INSERT ON approvals`
  trigger check + `UNIQUE(entry_id)` constraint.
- **Non-overlapping billing rates (F2):** `EXCLUDE USING gist (emp_id WITH =,
  daterange(effective_from, effective_to) WITH &&)` via the `btree_gist` extension.
- **Corrections (F10):** `fn_create_adjustment(original_entry_id, hours_delta, reason)`
  inserts a new Draft entry referencing the original; it goes through the normal
  submit→approve→ledger path and gets its own block.
- **RBAC at the DB layer (Security NFR):** one `login_app` connection role the backend
  uses, plus `NOLOGIN` group roles (`role_employee`, `role_manager`, `role_pm`, `role_hr`,
  `role_finance`, `role_admin`, `role_auditor`) each with least-privilege GRANTs and
  granted to `login_app`. On each authenticated request the backend issues
  `SET LOCAL ROLE role_<employee.role>` inside the transaction, so privilege enforcement
  is real at the database level, not just checked in Python.
- **Versioned migrations (Maintainability NFR):** `db/migrate.py` reads
  `migrations/*.sql` in filename order, tracks applied ones in `schema_migrations`, and
  applies pending ones transactionally — run as a one-shot step before the API starts.
- **ML (F18–F20):** `risk_features.py` builds per-employee/per-project daily features
  from Mongo (overtime streaks, weekend ratio, idle gaps via aggregation pipeline) and
  Postgres (budget vs. actual, task progress, from the analytics views). `synth_data.py`
  generates a plausible synthetic history (normal / overworked / drifting-project
  profiles) since no real history exists; `train_model.py` fits a gradient-boosting
  classifier for `burnout_score`/`drift_score`, persists via joblib with a version tag;
  `score.py` runs daily, writes `RISK_SCORES` with `model_version`, `data_window_*`,
  `risk_level` (Low/Medium/High via thresholds), and the top contributing features for
  F20's "show main contributing factors".
- **Jobs (§5.3):** `run_daily.py` runs ledger verification, cross-DB reconciliation
  (every `entry_id`/`emp_id`/`task_id` in Mongo exists in Postgres and vice versa),
  feature+scoring, digest export (block count + latest hash to a JSON file under
  `./exports`, standing in for off-DB-owner storage), and a quarterly-archival stub —
  invoked via a `scheduler` container looping on an interval for the demo.

## Build Order

1. Postgres migrations 001–009 + seed data; verify by hand with `psql` (schema loads,
   triggers fire, EXCLUDE constraint rejects overlap, ledger blocks chain correctly,
   tamper attempt via direct `UPDATE`/`DELETE` fails).
2. Mongo init script; verify collections/validators/indexes/TTL with `mongosh`.
3. FastAPI backend: db connections, migration runner, auth/RBAC, then routers in
   dependency order (master_data → timesheets → approvals → ledger → billing → risk →
   reports).
4. ML: synth data generator → train_model → score; wire `score.py` into `risk.py`/jobs.
5. `jobs/run_daily.py` + `scheduler` container.
6. Minimal frontend wired to the live API.
7. `docker-compose.yml`, `.env.example`, Dockerfiles.
8. pytest suite (ledger chain integrity + tamper rejection, approval rules, rate
   overlap, reconciliation, risk scoring) run against the Compose stack.
9. README with setup steps, a walk-through demo script (create → submit → approve → see
   ledger block → attempt tamper (blocked) → verify chain → view risk scores → export
   report), and a requirement-ID → implementation-location traceability table.

## Verification

- `docker compose up --build` brings up Postgres, Mongo, backend (migrations run
  automatically on startup), and scheduler.
- `pytest backend/tests` exercises the trigger/procedure/hash-chain/reconciliation/
  risk-scoring behavior directly against the running databases.
- Manual walk-through via the frontend (or `curl`/Postman) covering the demo script
  above, including a deliberate tamper attempt that the triggers reject and that
  `fn_verify_ledger()` would flag if it ever succeeded.
