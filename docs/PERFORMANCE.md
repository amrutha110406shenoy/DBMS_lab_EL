# ChronoLedger — Performance Measurements

Measured on 2026-11-23 on a single development laptop. That machine has 12 logical cores
and 8 GB of RAM for Docker Desktop on Windows, and it runs the client, API, PostgreSQL and
MongoDB together. The data is the medium seed: 60 employees, about 6 months of history,
11k+ timesheet entries, 10.5k+ ledger blocks and about 700k MongoDB timer pings, growing as
load tests add more. Every number comes from `loadtest/loadtest.py`, run inside the compose
network. The raw JSON is in `exports/loadtest_*.json`.

```
docker compose run --rm -v ./loadtest:/loadtest migrate \
    python /loadtest/loadtest.py --users 1000 --requests 2 --procs 8 --think 5
```

## Result against the NFRs

**NFR scenario: 1,000 concurrent users with a mean think time of 5 s.** About 13,000
requests ran with 0 errors.

| Requirement | Target | Measured p95 | Headroom |
|---|---|---|---|
| Timesheet save | < 500 ms | **32.9 ms** (p99 53 ms) | 15× |
| Approval with ledger insert | < 1 s (p95) | **26.5 ms** (p99 35 ms) | 38× |
| MongoDB ingest | ≥ 500 events/s | **25,000–32,000 events/s** at capacity (batches of 100) | 50× |
| Dashboard reads (no target) | — | 28–44 ms | — |

Inside PostgreSQL, the cost per statement from `pg_stat_statements` is:

| Statement | Mean time |
|---|---|
| Timesheet INSERT | 0.8 ms |
| Approval INSERT, including validation, status update, SHA-256 and the ledger append | 1.9 ms |
| `fn_submit_timesheet` | 0.6 ms |
| Session `set_config` | 0.03 ms |

## What was measured, found and changed

| # | Finding (from measurements) | Change | Effect |
|---|---|---|---|
| 1 | The first baseline looked like it failed every NFR (save p95 1.6 s), with every endpoint at about 450 ms and 80 req/s. Server-Timing showed `/api/me` at 1.2 ms on the server but 110 ms at the client, and the client container was at **99% CPU**. The test was measuring itself. | The load test now spreads its users over `--procs` OS processes and merges samples per phase. | The measurements are now valid. |
| 2 | `fn_login` averaged **21 s** under load and 4 s alone. The planner evaluated `crypt()` (bcrypt) on every employee row before the email filter. This was also an easy denial-of-service. | Migration 011 looks up the row by email first and hashes exactly once. An unknown email still pays one bcrypt, so response time does not reveal which emails exist. | 4,057 ms → **54 ms**, 75× faster. |
| 3 | MongoDB used **46% CPU while idle**. The compose healthcheck started `mongosh`, a Node process, every 2 s. | The healthcheck now runs every 30 s, plus every 1 s during start-up only. | Idle CPU 46% → **0.8%**. |
| 4 | After a PostgreSQL restart, the API kept returning 503s because the pool handed out dead connections (an availability problem). | The pool now checks each connection on checkout, which costs about 0.1 ms. | Six logins right after a restart all returned 200. |
| 5 | At 200 flat-out users, the analytics reports used **about 5 PostgreSQL cores**: 22–54 ms of window functions over the whole history on every request, with p95 between 1.5 and 2.7 s. | Migration 012 adds materialized `mv_utilisation`, `mv_budget_burn` and `mv_overtime_streaks` with unique indexes. The scheduler refreshes them `CONCURRENTLY` every 60 s, so readers never block. A test proves each one equals its live view after a refresh. | Report throughput **doubled** (131 → 264 req/s) and p50 fell 989 → 380 ms (budget burn) and 1127 → 425 ms (utilisation). |
| 6 | Hypothesis: 4 uvicorn workers were the limit. | Tried 10 workers with a smaller pool per worker. | **No gain** (370 → 377 req/s), so this was **reverted** to 4. The API was not the bottleneck. |

The approach was to measure first and materialize only what is slow. The other analytics
views (overtime days and weeks, weekend hours, daily hours, cost roll-ups) stayed as plain
views, so they are always current. Only the three that the load test showed to be expensive
became snapshots, and those are at most about 60 s old. That is acceptable for dashboards and
is documented in the API contract.

After the security hardening in migration 013, the API now resolves the role through
`fn_session` inside the same single per-request statement. Re-measured at 50 users there is
no regression: save p95 166.9 ms (was 187), approve p95 208.3 ms (was 237), and utilisation
p95 303.7 ms (was 716, before the snapshots).

## Results by load level

The 50 and 200 user runs have no think time, so they are far harsher than real use.

| Phase | 50 users (p50 / p95 ms, req/s) | 200 users before #5 | 200 users after #5 | 1,000 users, 5 s think |
|---|---|---|---|---|
| Save timesheet | 85 / 187, 433 | 365 / 1284, 371 | 344 / 1531, 338 | 13 / 33 |
| Approve + ledger block | 175 / 237, 268 | 639 / 1031, 267 | 583 / 1107, 248 | 13 / 27 |
| Timer pings (events/s) | 27,440 | 17,481 | 25,328 | — |
| GET budget-burn | 256 / 572, 144 | 989 / 1549, 131 | 380 / 1254, 264 | 12 / 28 |
| GET utilisation | 349 / 716, 106 | 1127 / 1798, 133 | 425 / 1214, 264 | 18 / 35 |
| GET overtime-streaks | 244 / 549, 143 | 912 / 1710, 148 | 372 / 1144, 244 | 22 / 43 |

At 200 flat-out users every endpoint levels off around 250–440 req/s with similar latency,
whether the request is cheap or expensive. That is queueing on the shared laptop: the 8
client processes, the API and PostgreSQL all compete for the same 12 cores. It is not a
bottleneck in any single component. A real deployment runs clients on other machines and
the databases on their own servers (requirements §4).

## Known limits

- **Ledger appends are serialised on purpose.** A hash chain needs exactly one head, so the
  advisory lock admits one approval at a time. The lock is held from the append until commit,
  including the WAL flush. The ceiling is about **250–290 approvals/s**. For scale, 1,000 users
  each approving once a minute is about 17/s.
- **Full-chain verification** takes about 100–400 ms for about 15k blocks and grows linearly.
  It is a scheduled and on-demand audit, not a hot path.
- **`GET /api/timesheets`** returns up to 500 rows. Most of its cost is Python JSON
  encoding, not SQL (0.5 ms in the database). Paginating it would be the next step if it ever
  mattered.
