# ChronoLedger

A tamper-evident timesheet ledger with burnout and budget-drift prediction. Built for
DBMS (CD252IA) at RV College of Engineering.

A hybrid **PostgreSQL + MongoDB** timesheet and project-cost system for an IT services
company:

- Structured data (employees, projects, rates, timesheets, approvals) lives in PostgreSQL.
  Triggers, PL/pgSQL, views and row-level security enforce every business rule there.
- High-frequency events (timer pings, activity, edit history, comments) live in MongoDB.
- Every approved timesheet is **SHA-256 hash-chained** into an append-only ledger, so
  approved and invoiced hours cannot be changed without detection.
- An ML layer scores **burnout risk** per employee and **budget drift** per project, and
  explains every score.

## Quick start

You need Docker Desktop. Then:

```bash
docker compose up --build
```

Open **http://localhost:8000**. The first start runs everything in about 30 s:

1. the versioned migrations
2. the demo seed: 60 employees, 6 months of history, about 11k entries, about 10.5k ledger
   blocks and about 700k MongoDB pings
3. model training

Every demo account uses the password **`chrono123`**:

| Login (`@chronoledger.dev`) | Role | Sees |
|---|---|---|
| `emp14` … `emp60` | employee | own time, timer, adjustments |
| `manager1` … `manager6` | manager | own time, direct reports' approval queue, team risk |
| `pm1` … `pm3` | project manager | projects, tasks, assignments, budget drift |
| `hr` | HR | risk scores, alerts, thresholds, wellbeing analytics |
| `finance` | finance | billing rates, cost roll-ups, invoice support with ledger hashes |
| `auditor` | auditor | ledger verification, digests, audit log |
| `admin` | admin | master data, audit log, reconciliation, slow queries |

The manager of `empN` is `manager{1 + N % 6}`. For example, `manager3` approves for
emp14, 20, 26 and so on.

To reset everything, run `docker compose down -v`.

## Five-minute demo

1. **Log time** (`emp14`): log 9.5 h today. A *Day total over 9h* warning appears. Edit the
   entry to 7 h, then submit it. The edit is written to MongoDB `edit_history`.
2. **Approve** (`manager3`): open Approvals and approve the entry. The response shows the
   new **ledger block id**.
3. **Locked** (`emp14`): editing or deleting the approved entry is refused by a database
   trigger. Use **Adjust** instead. That creates a correction entry, which is approved and
   chained as its own block.
4. **Verify** (`auditor`): open Ledger, then *Verify whole chain*. It shows OK with about
   10.5k blocks. Verify the entry by id, and the stored and recomputed hashes match.
5. **Tamper**. Even the superuser is blocked:
   ```bash
   docker compose exec postgres psql -U postgres -d chronoledger \
     -c "UPDATE timesheets SET hours = 12 WHERE status = 'approved' AND entry_id = 1"
   # ERROR: timesheet entry 1 is approved and locked
   ```
   If a rogue DBA disables the trigger first, verification still catches it:
   ```sql
   BEGIN;
   ALTER TABLE timesheets DISABLE TRIGGER timesheets_lock;
   UPDATE timesheets SET hours = 12 WHERE entry_id = 1;
   SELECT * FROM fn_verify_ledger();   -- ok = f, first_broken_block = 1
   ROLLBACK;
   ```
6. **Invoice** (`finance`): open Billing, then invoice support. Every billable hour carries
   its ledger hash. Export it as CSV, or use Print / Save as PDF.
7. **Risk** (`hr`): projects 3, 6 and 9, which are deliberately under-budgeted, show as
   **high drift**. Employees with sustained overtime show as high burnout, along with the
   factors that caused it. Scores are advisory only.

## How it works

The full design and contracts are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). In short:

- **Ledger.** An `AFTER INSERT ON approvals` trigger (SECURITY DEFINER) updates the entry,
  takes an advisory lock so concurrent approvals can't fork the chain, and appends
  `record_hash = SHA-256(canonical record | prev_hash)`. Triggers and REVOKEs block
  `UPDATE`, `DELETE` and `TRUNCATE`. `fn_verify_ledger()` recomputes the whole chain in one
  set-based window-function pass. The scheduler exports digests outside the database, which
  catches deletion of the newest blocks.
- **Least privilege.** The API connects as `login_app`, which has no table privileges. Each
  request switches to `role_<role>` and sets `app.emp_id` for its transaction, so
  **PostgreSQL itself** enforces who can read and write what. Row-level security limits
  employees to their own timesheets and managers to their direct reports, and keeps
  individual risk scores private to HR, admins and the relevant managers.
- **Hybrid consistency.** PostgreSQL is the source of truth. MongoDB writes happen after the
  PostgreSQL commit and are idempotent (client UUIDs). A nightly reconciliation reports
  orphaned ids in both directions.
- **ML.** Two scikit-learn `StandardScaler + LogisticRegression` pipelines. They are linear
  on purpose, so each score's top factors are `coef × scaled value`. Features come from
  MongoDB (overtime streaks, weekend share, idle gaps, late-night work) and PostgreSQL
  (hours, budget against actual, task progress). A new model is promoted only if it beats
  the current one on the same holdout.

## Repository layout

```
db/postgres/migrations/   001–013 versioned SQL migrations (schema, triggers, ledger, views, RBAC)
db/postgres/seed/         demo master data
db/mongo/init/            collections, $jsonSchema validators, indexes, TTL
backend/app/              FastAPI app (api/), migrate, seed, ml, jobs
backend/tests/            DB rules, API end-to-end, ML, browser smoke
frontend/                 single-page vanilla JS UI (index.html, app.js)
loadtest/                 load generator
docs/                     ARCHITECTURE, PERFORMANCE, HANDOFF, PLAN, synopsis text
exports/                  ledger digests, reconciliation and job reports, load-test results
```

## Tests

```bash
docker compose run --rm migrate pytest -q tests                  # 109 tests, ~4 s
pip install playwright pytest && python -m playwright install chromium
python -m pytest backend/tests/test_browser_smoke.py -q          # browser journey
```

The tests cover:

- **Database rules:** triggers, RLS, immutability even for the superuser, tamper detection,
  concurrent approvals that keep the chain linear, and a double approval of the same entry
  where only one wins.
- **API journeys:** a full end-to-end pass for every role.
- **ML:** training, explanations, and a check that the seeded profiles rank as intended.
- **Browser:** a UI smoke test.

The API tests and load tests write real, permanent ledger blocks, because the ledger is
append-only.

## Performance

| Requirement | Target | Measured p95 |
|---|---|---|
| Save, with 1,000 users and 5 s think time | < 500 ms | **32.9 ms** |
| Approve with ledger insert, same load | < 1 s | **26.5 ms** |
| MongoDB ingest | ≥ 500 events/s | **25k–32k events/s** |

The method, the bottlenecks found and the fixes are in [docs/PERFORMANCE.md](docs/PERFORMANCE.md).

## Requirement traceability

| Req | Where |
|---|---|
| F1 Master data | `002_core_tables.sql`, `api/master.py`. Soft delete through `is_active`. |
| F2 Non-overlapping rates | `EXCLUDE USING gist` in 002, `fn_set_billing_rate` (008), rows-never-rewritten guard (006) |
| F3 Only assigned tasks on active projects | `trg_timesheets_check_assignment` (003) |
| F4 Entries and statuses | `timesheets` (003), legal-transition guard in `trg_timesheets_lock` |
| F5 Timer pings and activity in MongoDB | `init_collections.js`, `POST /api/timer/pings` and `/api/events` (idempotent) |
| F6 Edit history and comments | MongoDB `edit_history` and `task_comments`, written by `api/timesheets.py` |
| F7 Hour validation and warnings | `CHECK` (0, 24] in 003, `fn_hours_totals` (008), 9h/45h warnings |
| F8 Approve or reject, no self-approval, direct manager only | `trg_approvals_validate` (003) |
| F9 One approval, locked rows | partial unique index plus `trg_timesheets_lock` (003) |
| F10 Corrections | `fn_create_adjustment` (008), approved and chained like any entry |
| F11 SHA-256 hash chain | `ledger_record_hash`, `trg_approvals_apply` (004) |
| F12 Append-only | triggers including `BEFORE TRUNCATE` (004), REVOKEs (009) |
| F13 Chain verification | `fn_verify_ledger`, `fn_verify_entry` (004) |
| F14 Digest export | `jobs.py` digest step, `GET /api/ledger/digest` consistency check |
| F15 Cost at the rate in force | `v_entry_cost`, `fn_compute_cost`, `ROLLUP` and department views (007) |
| F16 Invoice support with hashes | `v_invoice_support` (007) |
| F17 Utilisation, overtime, weekend, streaks, budget burn | window-function views (007), materialized hot ones (012) |
| F18 Features from MongoDB and PostgreSQL | `ml.py` (`mongo_ping_days`, `burnout_features`, `drift_features`) |
| F19 Scores and Low/Medium/High | `risk_scores`, `risk_thresholds`, `trg_risk_level` (005), `ml.score()` |
| F20 Alerts with contributing factors | `GET /api/risk/alerts`, `factors` JSONB |
| F21 Role-based dashboards | `frontend/`, 7 database roles with RLS (009) |
| F22 Verification status, CSV and PDF | Ledger tab, `?format=csv`, print stylesheet |
| NFR Security | bcrypt in the database, JWT, least-privilege roles, RLS, audit log (006) |
| NFR Maintainability | versioned migrations (`schema_migrations`), automated tests |
| §5.3 Maintenance | `jobs.py`: verify, digest, reconcile, score, archive, analytics refresh |

### Additions to the ERD (each one required by the requirements document)

| Addition | Required for |
|---|---|
| `employees.password_hash`, `employees.is_active` | login for F21, soft delete (§5.1) |
| `timesheets.adjusts_entry_id` | F10 corrections that reference the original |
| `approvals.remark` | the decision remark in DFD 4.2 |
| `ledger_blocks.hash_version` | §5.4: a new hash format starts a new chain segment |
| `risk_scores.risk_level`, `factors`, `model_version`, `data_window_start`, `data_window_end` | F19, F20, §5.4 |
| `risk_thresholds`, `risk_scores_archive`, `audit_log`, `schema_migrations` | DFD 7.6, §5.3, Security NFR, Maintainability NFR |
