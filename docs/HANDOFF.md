# ChronoLedger — Session Handoff

Last updated: 2026-11-23. Read `README.md` first, then `docs/ARCHITECTURE.md`. Measurements
are in `docs/PERFORMANCE.md`.

## Status: complete and working end to end

- `docker compose up --build` builds a fresh stack in about 30 s: Postgres 16, Mongo 7,
  12 migrations, the demo seed and model training. The UI and API are on :8000. The
  scheduler runs the daily jobs and refreshes the analytics snapshots every 60 s.
- **Tests:** 109 pytest tests pass in about 4 s, covering DB rules, API end-to-end journeys
  and ML. The Playwright browser smoke test passes from the host.
- **Performance:** every NFR is met with large headroom at 1,000 concurrent users. Save p95
  is 33 ms against a 500 ms target, and approve plus ledger p95 is 27 ms against 1 s.

## Decisions made with the user (don't re-ask)

| Topic | Decision |
|---|---|
| Scope | DB-centric demo: rules live in PostgreSQL, FastAPI is thin, the UI is vanilla JS. Docker Compose. Real scikit-learn models trained on synthetic data. |
| Approver | Direct manager only (plus admin), never yourself |
| Rejected entries | Editable, then resubmitted. Every decision is kept. |
| Overtime | Over 9 h a day or 45 h an ISO week |
| Seed size | Medium: 60 employees, 6 months |
| Analytics | Measure first, then materialize only what is slow. That turned out to be utilisation, budget burn and overtime streaks (migration 012). |
| Login | Real login: bcrypt in the database plus a JWT |
| E2E testing | API end-to-end tests plus one browser smoke test |
| Frontend | Clean and simple |

## Rules for changing things

- **Never edit an applied migration.** Add `013_*.sql`. The runner (`app/migrate.py`)
  applies only versions it hasn't recorded in `schema_migrations`. Migrations 010–012 are
  examples of fixes done this way.
- **Ledger hash format** (`ledger_record_hash`, payload `v1|...`): never change it in
  place. A new format needs a new `hash_version` and has to keep verifying the old blocks
  (§5.4).
- **Business rules go in SQL, not Python.** The API maps SQLSTATE to HTTP codes
  (ARCHITECTURE §3.5).
- **Tests and load tests leave permanent ledger blocks.** Run `docker compose down -v` to get
  a clean demo database.

## Independent review: all 9 findings fixed

Migration 013 plus code changes. Each fix has a test.

1. Approved hours can't be re-attributed or re-priced. A task can't move to another project,
   a project can't move to another client, and a rate change can't touch approved days.
2. Per-person analytics and approvals follow RLS. Managers see their own team only, and
   per-person snapshots are restricted to roles that see everyone.
3. The dev JWT secret logs a warning, and startup refuses it when `CHRONO_ENV=production`.
   Ports are bound to 127.0.0.1.
4. Role and active status come from the database on every request through `fn_session`, so
   a deactivated user's token stops working immediately.
5. Adjustments are immutable once created, and the original is row-locked during the
   net-hours check.
6. The digest job won't overwrite evidence of lost blocks. Verification also flags approved
   decisions that have no block.
7. A project with no end date no longer aborts scoring.
8. Entry comments follow the entry's visibility.
9. The risk summary hides groups smaller than 3. The utilisation denominator now counts
   weekdays from joining up to today.

## Known limits and shortcuts

- The early 403 in Python uses the token's role, so it can be stale. The database still
  enforces the current role.
- ML labels are synthetic, shaped to match the seed profiles. There is a `shortcut:` comment
  in `ml.py`. Retrain on real outcomes when they exist.
- Ledger appends are serialised by design, which caps them at about 250–290 per second.
- The SQL migrations are not in the CodeGraph index, because CodeGraph doesn't parse SQL.
  Python, JS and YAML are indexed.
- Admin-set employee passwords only require a length of at least 1.

## Developer tooling (user-global, already installed)

| Tool | Use |
|---|---|
| **Karpathy skills** | Claude Code plugin; loads automatically. |
| **Ponytail** | Claude Code plugin; `/ponytail lite\|full\|ultra`. 4 options are unset (`/plugin configure ponytail@ponytail`). |
| **Headroom 0.45** | Not on PATH. Launch Claude Code through it with `C:\Users\amrut\AppData\Roaming\Python\Python313\Scripts\headroom.exe wrap claude`. `headroom dashboard` shows token savings. |
| **CodeGraph 1.6.4** | MCP server registered by absolute path (`C:\Users\amrut\npm-global\codegraph.cmd serve --mcp`). This repo is indexed in `.codegraph/`, which is gitignored. Use `codegraph explore "<question>"` or the MCP tool `codegraph_explore`. Telemetry is on; turn it off with `codegraph telemetry off`. |

## Useful commands

```bash
docker compose run --rm migrate pytest -q tests                          # all backend tests
docker compose run --rm migrate python -m app.migrate                    # apply new migrations
docker compose exec scheduler python -m app.jobs                         # run all jobs now
docker compose run --rm -v ./loadtest:/loadtest migrate python /loadtest/loadtest.py --users 1000 --requests 2 --procs 8 --think 5
docker compose exec postgres psql -U postgres -d chronoledger -c "SELECT * FROM fn_verify_ledger()"
```
