"""ChronoLedger load test against the NFR targets (requirements §2):
save < 0.5 s, approve + ledger insert < 1 s at p95, Mongo ingest >= 500 events/s.

Runs inside the compose network so Docker port-forwarding doesn't skew latency:
  docker compose run --rm -v ./loadtest:/loadtest migrate python /loadtest/loadtest.py --users 100
Virtual users are spread over --procs OS processes: one Python asyncio client saturates a
core at ~300 req/s, which would otherwise measure the client instead of the server.
Every approval it makes is permanent (the ledger is append-only); reset with `docker compose down -v`.
"""
import argparse
import asyncio
import json
import multiprocessing
import os
import random
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import httpx

PASSWORD = "chrono123"
EMPLOYEES = range(14, 61)


def manager_of(emp):
    return 8 + emp % 6


def pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p / 100 * len(xs)))], 1) if xs else None


THINK = 0.0  # mean seconds a user pauses between actions (set by --think)


async def phase(name, workers, jobs, fn):
    """Closed loop: `workers` coroutines pull jobs until none are left. Returns raw samples."""
    queue, lat, errors, results = list(jobs), [], [], []

    async def worker():
        while queue:
            if THINK:
                await asyncio.sleep(random.expovariate(1 / THINK))
            if not queue:
                break
            job = queue.pop()
            t = time.perf_counter()
            try:
                results.append(await fn(job))
                lat.append((time.perf_counter() - t) * 1000)
            except Exception as e:  # counted, first few shown
                errors.append(repr(e)[:200])

    start = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(workers)))
    return {"phase": name, "workers": workers, "lat": lat, "errors": errors,
            "wall": time.perf_counter() - start}, results


def summarise(parts):
    """Merge one phase's samples from every process."""
    lat = [x for p in parts for x in p["lat"]]
    errors = [e for p in parts for e in p["errors"]]
    wall = max(p["wall"] for p in parts)
    row = {"phase": parts[0]["phase"], "workers": sum(p["workers"] for p in parts), "requests": len(lat),
           "errors": len(errors), "rps": round(len(lat) / wall, 1), "p50_ms": pct(lat, 50),
           "p95_ms": pct(lat, 95), "p99_ms": pct(lat, 99), "max_ms": pct(lat, 100)}
    if "events" in parts[0]:
        row["events_per_s"] = round(sum(p["events"] for p in parts) / wall)
    if errors:
        row["sample_errors"] = errors[:3]
    return row


async def main(base, users, requests_per_user, seed):
    random.seed(seed)
    limits = httpx.Limits(max_connections=users + 10, max_keepalive_connections=users + 10)
    async with httpx.AsyncClient(base_url=base, timeout=30, limits=limits) as http:
        async def call(method, path, headers, **kw):
            r = await http.request(method, path, headers=headers, **kw)
            if r.status_code >= 400:
                raise RuntimeError(f"{method} {path} -> {r.status_code} {r.text[:150]}")
            return r.json() if r.content else None

        async def login(email):
            body = await call("POST", "/api/login", None, json={"email": email, "password": PASSWORD})
            return {"Authorization": f"Bearer {body['token']}"}

        emp_auth = dict(zip(EMPLOYEES, await asyncio.gather(*(login(f"emp{e}@chronoledger.dev") for e in EMPLOYEES))))
        mgr_auth = {m: await login(f"manager{m - 7}@chronoledger.dev") for m in range(8, 14)}
        fin_auth = await login("finance@chronoledger.dev")
        aud_auth = await login("auditor@chronoledger.dev")
        tasks = {e: (await call("GET", "/api/my/tasks", h))[0]["task_id"] for e, h in emp_auth.items()}

        n = users * requests_per_user
        day = date.today().isoformat()
        rows = []

        async def save(emp):
            body = await call("POST", "/api/timesheets", emp_auth[emp],
                              json={"task_id": tasks[emp], "work_date": day, "hours": 0.25, "is_billable": True})
            return emp, body["entry"]["entry_id"]

        r, saved = await phase("save timesheet", users, [random.choice(EMPLOYEES) for _ in range(n)], save)
        rows.append(r)

        async def submit(job):
            emp, entry = job
            await call("POST", f"/api/timesheets/{entry}/submit", emp_auth[emp])
            return job

        r, submitted = await phase("submit", users, saved, submit)
        rows.append(r)

        async def approve(job):
            emp, entry = job
            return await call("POST", "/api/approvals", mgr_auth[manager_of(emp)],
                              json={"entry_id": entry, "decision": "approved"})

        r, _ = await phase("approve + ledger block", users, submitted, approve)
        rows.append(r)

        batch = 100

        async def pings(emp):
            now = datetime.now(timezone.utc)
            docs = [{"_id": str(uuid.uuid4()), "task_id": tasks[emp], "kind": "heartbeat",
                     "ts": (now - timedelta(seconds=i)).isoformat()} for i in range(batch)]
            return (await call("POST", "/api/timer/pings", emp_auth[emp], json=docs))["inserted"]

        r, inserted = await phase(f"timer pings (batch {batch})", users, [random.choice(EMPLOYEES) for _ in range(n // 4 or 1)], pings)
        r["events"] = sum(inserted)
        rows.append(r)

        reads = [("GET", "/api/timesheets", lambda: emp_auth[random.choice(EMPLOYEES)]),
                 ("GET", "/api/approvals/queue", lambda: mgr_auth[random.randrange(8, 14)]),
                 ("GET", "/api/reports/budget-burn", lambda: fin_auth),
                 ("GET", "/api/reports/utilisation", lambda: fin_auth),
                 ("GET", "/api/reports/overtime-streaks", lambda: fin_auth)]
        for method, path, auth in reads:
            r, _ = await phase(f"{method} {path}", users, range(n // 2 or 1), lambda _, m=method, p=path, a=auth: call(m, p, a()))
            rows.append(r)

        if seed == 0:  # heavy, admin-only: one process is enough
            r, _ = await phase("GET /api/ledger/verify (full chain)", min(users, 10), range(20),
                               lambda _: call("GET", "/api/ledger/verify", aud_auth))
            rows.append(r)
    return rows


def run_proc(args):
    global THINK
    *args, THINK = args
    return asyncio.run(main(*args))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://api:8000")
    ap.add_argument("--users", type=int, default=50, help="concurrent virtual users (closed loop, no think time)")
    ap.add_argument("--requests", type=int, default=10, help="requests per user per write phase")
    ap.add_argument("--procs", type=int, default=6, help="client processes the users are spread over")
    ap.add_argument("--think", type=float, default=0, help="mean pause between a user's actions, seconds (0 = flat out)")
    a = ap.parse_args()
    per = [a.users // a.procs + (i < a.users % a.procs) for i in range(a.procs)]
    with multiprocessing.Pool(a.procs) as pool:
        parts = pool.map(run_proc, [(a.base, u, a.requests, i, a.think) for i, u in enumerate(per) if u])
    rows = [summarise([p[i] for p in parts if i < len(p)]) for i in range(len(parts[0]))]
    out = os.path.join(os.environ.get("EXPORT_DIR", "."), f"loadtest_u{a.users}_{int(time.time())}.json")
    with open(out, "w") as f:
        json.dump({"users": a.users, "procs": a.procs, "requests_per_user": a.requests, "results": rows}, f, indent=2)
    print(f"wrote {out}\n")
    print("| phase | users | req | err | rps | p50 ms | p95 ms | p99 ms |\n|---|---|---|---|---|---|---|---|")
    for r in rows:
        extra = f" ({r['events_per_s']} events/s)" if "events_per_s" in r else ""
        print(f"| {r['phase']}{extra} | {r['workers']} | {r['requests']} | {r['errors']} | {r['rps']} | {r['p50_ms']} | {r['p95_ms']} | {r['p99_ms']} |")
        for e in r.get("sample_errors", []):
            print(f"    error: {e}")
