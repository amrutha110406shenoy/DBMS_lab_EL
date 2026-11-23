# ChronoLedger — Architecture and Contracts

This document describes how the system is built and is the contract between its parts.
The SQL in `db/postgres/migrations/` (001–013) is the source of truth. If this file and the SQL
disagree, the SQL wins and this file is wrong.

## 1. Overview

```
Browser (frontend/index.html + app.js, vanilla JS, Chart.js)
   │  JSON over HTTP, Authorization: Bearer <JWT>
   ▼
FastAPI  (backend/app, 4 uvicorn workers, sync routes on a thread pool)
   │ psycopg 3 pool as login_app            │ pymongo as chrono_app
   ▼                                        ▼
PostgreSQL 16  ── source of truth ──     MongoDB 7
 triggers, PL/pgSQL, views, RLS,          timer_pings, activity_events,
 hash-chained ledger                      edit_history, task_comments
   ▲                                        ▲
   └──── scheduler (app/jobs.py, superuser DSN, maintenance only) ────┘
         ledger verify, digest export, reconciliation, ML scoring, archival
```

Design rule: **business rules live in PostgreSQL.** Python never re-implements a rule the
database enforces. It calls the database and maps its errors to HTTP. Because of this,
every rule holds no matter which client writes the data.

## 2. Containers (docker-compose.yml)

| Service | Purpose | DB credentials |
|---|---|---|
| postgres | PostgreSQL 16 with `pg_stat_statements` | — |
| mongo | MongoDB 7; `db/mongo/init/init_collections.js` runs on first start | — |
| migrate | one-shot: `python -m app.migrate && python -m app.seed && python -m app.ml train` | superuser |
| api | `uvicorn app.main:app --workers 4`; serves `/api/*` and the frontend at `/` | **login_app only** |
| scheduler | `python -m app.jobs --loop 86400` | superuser |

Environment variables: `PG_ADMIN_DSN`, `PG_APP_DSN`, `PG_APP_PASSWORD`, `MONGO_URI`,
`JWT_SECRET`, `MODEL_DIR` (/models), `EXPORT_DIR` (/exports), `DB_DIR` (/db).
Python 3.12. Dependencies are listed in `backend/requirements.txt`; do not add others.

## 3. PostgreSQL contract

### 3.1 Per-request session (how RBAC works)

The API connects as `login_app`. That role has no table privileges (NOINHERIT). Every
request runs in one transaction that starts with:

```sql
SELECT set_config('role', %(db_role)s, true),
       set_config('app.emp_id', %(emp_id)s, true),
       set_config('app.reason', %(reason)s, true);   -- '' when no reason
```

`db_role = 'role_' || employees.role`, for example `role_project_manager`. The `true`
argument makes each setting transaction-local, so pooled connections never leak identity.
The isolation level must stay **READ COMMITTED**, because the ledger trigger refuses to
run under any other level.

Row-level security:

| Table | Who sees what |
|---|---|
| timesheets | Employees see their own rows. Managers also see their direct reports' rows. HR, finance, admin and auditor see all rows. |
| risk_scores | HR and admin see all rows. Managers see their reports' burnout rows and all project rows. PMs see project rows. Nobody else can read the table. |

### 3.2 Tables (key columns)

- `employees(emp_id, dept_id, manager_id, name, email, role, joined_at, is_active)`.
  `password_hash` can only be read by admin.
  Roles: employee, manager, project_manager, hr, finance, admin, auditor.
- `departments(dept_id, dept_name, head_emp_id, is_active)`,
  `clients(client_id, client_name, contact_email, billing_terms, is_active)`
- `projects(project_id, client_id, project_name, start_date, end_date, budget_hours, budget_amount, status)`.
  Status values: active, on_hold, closed, cancelled.
- `tasks(task_id, project_id, title, estimated_hours, status)`.
  Status values: open, in_progress, done, closed.
- `assignments(assign_id, emp_id, task_id, assigned_on, ended_on)`
- `billing_rates(rate_id, emp_id, hourly_rate, effective_from, effective_to)`
- `timesheets(entry_id, emp_id, task_id, work_date, hours, is_billable, status, adjusts_entry_id, created_at)`.
  Status values: draft, submitted, approved, rejected.
- `approvals(approval_id, entry_id, approver_id, decision, remark, approved_at)`.
  Decision values: approved, rejected.
- `ledger_blocks(block_id, approval_id, record_hash, prev_hash, hash_version, created_at)`
- `risk_scores(score_id, emp_id, project_id, burnout_score, drift_score, risk_level, factors jsonb, model_version, data_window_start, data_window_end, computed_at)`
- `risk_thresholds(kind, medium, high)`, where kind is burnout or drift
- `audit_log(audit_id, table_name, op, row_pk, old_row, new_row, changed_by, reason, changed_at)`

### 3.3 What the API may do directly

| Action | SQL |
|---|---|
| Log time | `INSERT INTO timesheets (emp_id, task_id, work_date, hours, is_billable) ... RETURNING *`. emp_id must equal the user's. |
| Edit a draft or rejected entry | `UPDATE timesheets SET task_id, work_date, hours, is_billable ...` |
| Delete a draft | `DELETE FROM timesheets WHERE entry_id = ...` |
| Submit | `SELECT fn_submit_timesheet(entry_id)` |
| Day and week totals (F7 warnings) | `SELECT * FROM fn_hours_totals(emp_id, work_date)` returns day_total and week_total. Warn when the day total is over 9 or the week total is over 45. |
| Correct approved hours (F10) | `SELECT fn_create_adjustment(original_entry_id, hours_delta)` returns the new entry_id, created as a draft. |
| Approve or reject | `INSERT INTO approvals (entry_id, approver_id, decision, remark) ... RETURNING *`. Triggers validate the decision, update the entry's status, and append the ledger block. |
| New billing rate | `SELECT fn_set_billing_rate(emp_id, rate, from_date)` |
| Login | `SELECT * FROM fn_login(email, password)`. Run it **before** setting a role. It returns 0 or 1 rows: emp_id, name, role. |
| Verify ledger | `SELECT * FROM fn_verify_ledger()` returns ok, blocks_checked, first_broken_block and reason. `fn_verify_entry(entry_id)` and `fn_ledger_digest()` work the same way. |

### 3.4 Views

| View | Purpose |
|---|---|
| `v_entry_cost` | Every entry with names, its hourly_rate and its cost |
| `v_cost_rollup` | ROLLUP client → project → task over approved hours. `level` is a bitmask: 0, 1, 3 or 7. |
| `v_cost_by_department` | Approved cost per department |
| `v_invoice_support` | Billable, approved, ledger-confirmed entries with `block_id` and `record_hash` |
| `v_daily_hours` | Submitted and approved hours per employee per day, with an `is_weekend` flag |
| `v_utilisation` | Billable hours as a share of 8h per weekday, per employee per month |
| `v_overtime_days`, `v_overtime_weeks` | Days over 9h and ISO weeks over 45h |
| `v_weekend_hours` | Weekend hours and days per employee per month |
| `v_overtime_streaks` | Islands of consecutive overtime days |
| `v_budget_burn` | Per project: hours and cost used against budget and time elapsed |
| `v_budget_burn_weekly` | Cumulative approved cost per project per week |
| `mv_utilisation`, `mv_budget_burn`, `mv_overtime_streaks` | Materialized snapshots of the three views the load test measured as slow (migration 012). They are refreshed `CONCURRENTLY` every 60 s, and the reports read these. |
| `v_risk_latest` | Latest score per employee and per project, subject to RLS |
| `v_risk_summary` | Count of employees per department per risk level, visible to everyone |

### 3.5 Error mapping (SQLSTATE → HTTP)

| SQLSTATE | Meaning | HTTP |
|---|---|---|
| 42501 insufficient_privilege (and "permission denied") | rule or permission | 403 |
| P0002 no_data_found | not yours or not found | 404 |
| 23514 check_violation, 23P01 exclusion_violation | business rule | 422 |
| 23505 unique_violation, 23503 foreign_key_violation, 40001 serialization_failure | conflict | 409 |

The response body is `{"detail": <diag.message_primary>}`. Unknown errors return 500 and are
logged.

## 4. MongoDB contract (database `chronoledger`)

Every timestamp is a UTC `datetime`. `emp_id` and `task_id` are int32; `entry_id` is int64.

| Collection | Document | Notes |
|---|---|---|
| timer_pings | `{_id: uuid-str, emp_id, task_id, kind: start\|heartbeat\|stop, ts}` | The client sends a heartbeat every 5 minutes while a timer runs. The client-generated `_id` makes retries idempotent. |
| activity_events | `{emp_id, type, ts, entry_id?, task_id?, payload?}` | Types include login, entry_saved, entry_submitted, timer_started and similar. |
| edit_history | `{entry_id, emp_id, edited_by, old:{...}, new:{...}, ts}` | One document per timesheet UPDATE. |
| task_comments | `{task_id, entry_id?, emp_id, body, versions:[{body, ts}], deleted:false, created_at}` | Only the author may edit; edits push the old body into `versions`. Deletes set `deleted: true`. |

Write order across databases: PostgreSQL commits first, then MongoDB is written. A MongoDB
write that fails after the PostgreSQL commit is logged and left for nightly reconciliation;
it is never retried in the request. Batch endpoints use `insert_many(ordered=False)` and
count duplicate-key errors as already stored.

## 5. HTTP API

Every path is under `/api`. Every route except login and health needs
`Authorization: Bearer <token>`. The JWT is HS256, expires after 8 hours, and carries
`sub` (the emp_id as a string), `role` and `name`. Role checks in Python exist only to give
a clean 403. The database enforces them as well.

| Method and path | Roles | Body or query | Returns |
|---|---|---|---|
| POST /login | public | `{email, password}` | `{token, emp_id, name, role}`, or 401 |
| GET /health | public | | `{ok, postgres, mongo}` |
| GET /me | any | | `{emp_id, name, role}` |
| GET /departments, /clients, /projects, /employees | any | | list |
| GET /tasks | any | `?project_id=` | list |
| GET /assignments | any | `?emp_id=` | list |
| POST /{departments\|clients\|projects\|tasks\|assignments\|employees} | admin (projects, tasks and assignments also allow project_manager) | whitelisted columns | the created row |
| PATCH /{same}/{id} | same | whitelisted columns, optional `reason` | the updated row. `reason` sets app.reason and is required for budget changes. |
| GET /my/tasks | any | | Tasks the user may log time on today: live assignment, active project, task not closed |
| GET /billing-rates | finance, admin, auditor | `?emp_id=` | list |
| POST /billing-rates | finance | `{emp_id, hourly_rate, effective_from}` | `{rate_id}` |
| GET /timesheets | any | `?from=&to=&status=&emp_id=` | list, scoped by RLS, newest first, limit 500 |
| POST /timesheets | employee, manager, project_manager | `{task_id, work_date, hours, is_billable}` | `{entry, warnings: [str]}` |
| PATCH /timesheets/{id} | same | any of those fields | `{entry, warnings}`. Also writes an edit_history document. |
| DELETE /timesheets/{id} | same | | 204 |
| POST /timesheets/{id}/submit | same | | `{entry}` |
| POST /timesheets/{id}/adjust | same | `{hours_delta, reason}` | `{entry}`. The reason is stored as a task_comment on the new entry. |
| POST /timer/pings | logging roles | `[{_id, task_id, kind, ts}]`, at most 500 | `{inserted, duplicates}` |
| POST /events | any | `[{type, ts, entry_id?, task_id?, payload?}]`, at most 500 | `{inserted}` |
| GET /comments | any | `?task_id=` or `?entry_id=` | list of non-deleted comments |
| POST /comments | any | `{task_id, entry_id?, body}` | comment |
| PATCH /comments/{id} | author | `{body}` | comment |
| DELETE /comments/{id} | author | | 204 |
| GET /approvals/queue | manager, admin | | submitted entries the user can decide, joined with employee and task names |
| POST /approvals | manager, admin | `{entry_id, decision, remark?}` | `{approval, block_id?}` |
| GET /approvals | manager, admin, finance, auditor | `?entry_id=` | list |
| GET /ledger/blocks | finance, admin, auditor | `?limit=50&before_id=` | list |
| GET /ledger/verify | finance, admin, auditor | | fn_verify_ledger row |
| GET /ledger/verify/{entry_id} | finance, admin, auditor | | fn_verify_entry row, or 404 |
| GET /ledger/digest | finance, admin, auditor | | `{current, last_export, consistent}`. See §7. |
| GET /reports/{name} | depends on the view | `?format=csv&limit=` plus filters | rows as JSON or CSV. budget-burn, utilisation and overtime-streaks come from the 60 s snapshots. |
| GET /risk/latest | hr, manager, project_manager, admin | | v_risk_latest rows (RLS) |
| GET /risk/alerts | same | | latest rows with risk_level = high |
| GET /risk/summary | any | | v_risk_summary |
| GET /risk/thresholds, PUT /risk/thresholds/{kind} | hr, admin | `{medium, high}` | row |
| GET /audit-log | admin, auditor | `?table=&limit=100` | list |
| GET /reconciliation | admin, auditor | | contents of the latest `EXPORT_DIR/reconciliation_latest.json` |
| GET /admin/slow-queries | admin | | top 20 queries from pg_stat_statements by mean time |

Report names map to views: `cost-rollup`, `cost-by-department`, `invoice-support`
(`?client_id=`), `budget-burn`, `budget-burn-weekly` (`?project_id=`), `utilisation`,
`overtime-days`, `overtime-weeks`, `weekend-hours`, `overtime-streaks`, `daily-hours`
(`?emp_id=&from=&to=`). Filters are whitelisted per view and bound as parameters, never
concatenated into SQL. PDF export uses the browser: the report page has a print stylesheet
and a "Print / Save as PDF" button.

Every response carries a `Server-Timing: app;dur=<ms>` header for latency measurement.

## 6. ML (app/ml.py), F18–F20

`python -m app.ml train` trains a model. `python -m app.ml score` (or `ml.score()`) scores
current data.

- **Models:** scikit-learn `Pipeline(StandardScaler, LogisticRegression)`, one per target.
  They are linear so every score can be explained (Fairness NFR): a feature's contribution
  is `coef × scaled value`, and the top 3 positive contributions are stored in
  `risk_scores.factors` as `[{feature, value, contribution}]`.
- **Training data:** synthetic and deterministic (fixed seed), shaped like the seeded
  behaviour profiles, because no labelled history exists. Training reports holdout ROC-AUC
  and only replaces the saved model if the new AUC is at least as good (§5.4). Saved as
  `MODEL_DIR/{burnout,drift}.joblib` containing `{pipeline, features, version, auc, trained_at}`.
- **Burnout features** (per active employee, over the 28 days ending yesterday):
  - From MongoDB timer_pings, aggregated per employee per IST day: `max_overtime_streak`
    (consecutive days with more than 9h tracked), `weekend_share` (share of tracked hours on
    weekends), `avg_idle_gap_hours` (first-to-last ping span minus tracked time),
    `late_night_share` (heartbeats between 21:00 and 06:00 IST).
  - From PostgreSQL v_daily_hours: `avg_daily_hours` and `overtime_days`.
- **Drift features** (per active project): `pct_budget_used`, `pct_time_elapsed`,
  `burn_ratio` (budget used over time elapsed), `projected_pct_at_end` (the last 14 days'
  cost rate extended to end_date), and `task_progress` (share of tasks that are done or
  closed).
- **Scoring:** inserts one risk_scores row per employee and per project, with
  model_version, data_window_start and data_window_end. A trigger sets `risk_level` from
  `risk_thresholds`.

## 7. Jobs (app/jobs.py), §5.3

`python -m app.jobs` runs every job once. `--loop N` repeats every N seconds. Each step is
isolated: one failure does not stop the others. A summary is written to
`EXPORT_DIR/jobs_latest.json`.

1. **verify:** runs fn_verify_ledger. On failure it logs at ERROR level and records the
   result. This alerts the admin and auditor.
2. **digest:** writes fn_ledger_digest to `EXPORT_DIR/digests/ledger_digest_<UTC timestamp>.json`
   and `EXPORT_DIR/ledger_digest_latest.json` (F14).
   `/api/ledger/digest` reports `consistent = true` only if the chain still contains
   `last_export.latest_block_id` with the same hash and has at least the exported block
   count. That is how deletion of the newest blocks gets caught.
3. **reconcile:** finds every distinct emp_id, task_id and entry_id in MongoDB that is
   missing from PostgreSQL (orphans). It also lists employees with submitted or approved
   time in the last 7 days but no timer activity (tracking gaps). The result goes to
   `EXPORT_DIR/reconciliation_latest.json`.
4. **score:** runs `ml.score()`.
5. **archive:** on the first day of a quarter, runs
   `fn_archive_risk_scores(now() - interval '180 days')`.
6. **refresh_analytics:** runs `fn_refresh_analytics()`. In `--loop` mode this also repeats
   every `--refresh` seconds (60 by default) between the daily runs.

The API's connection pool validates each connection on checkout, so a PostgreSQL restart
heals without returning 503s. Performance data and the reasoning behind these choices are
in `docs/PERFORMANCE.md`.

## 8. Seed (app/seed.py)

The seed is idempotent: it does nothing if timesheets already has rows. It runs after
`seed_data.sql`, which migrate.py applies when the employees table is empty.

- **Window:** about 6 months ending yesterday. Each person (emp_id 8–60) logs time only on
  or after their projects' start dates.
- **Profiles:**
  - `emp_id % 10 == 0`: overworked, 10–11.5h on most days and frequent weekends.
  - `emp_id % 7 == 0`: moderate overtime.
  - Everyone else: 7.5–9h on weekdays only.
  - Daily hours are split across the person's 2 projects (1–2 entries per day).
- **Statuses:** entries older than 7 days are submitted and then approved by the employee's
  manager, using set-based INSERT … SELECT so the triggers build the ledger. About 3% are
  rejected instead. The last 7 days stay submitted, which fills the approval queue, and
  today has a few drafts.
- **MongoDB:** timer pings for each worked day (start, heartbeats every 5 minutes, stop),
  with tracked time close to the logged hours plus idle gaps. Also activity_events, a few
  edit_history documents and some task_comments. Everything is batch-inserted.

## 9. Tests (backend/tests, pytest)

- `test_db_rules.py`: trigger, RLS, ledger, tamper and verification rules, run directly
  against PostgreSQL.
- `test_api_e2e.py`: full journeys against the running API.
- `test_ml.py`: training, scoring and explanation.
- `test_browser_smoke.py`: one Playwright run through the UI (run from the host).

Run them with `docker compose run --rm migrate pytest -q tests`. The browser test runs from
the host.

## 10. Performance targets (NFR) and how they are measured

| Target | Requirement |
|---|---|
| Timesheet save | under 0.5 s |
| Approval with ledger insert | under 1 s at p95, about 1,000 concurrent users |
| MongoDB ingest | at least 500 events per second |

These are measured with `loadtest/loadtest.py`. Results are recorded in `docs/PERFORMANCE.md`.
