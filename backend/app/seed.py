"""Demo history seed (ARCHITECTURE section 8). `python -m app.seed`. Idempotent."""
import os
import random
import time
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import psycopg
from bson import Int64
from pymongo import MongoClient

UTC = timezone.utc
IST = timedelta(hours=5, minutes=30)
CHUNK = 20000
BODIES = ["Blocked on review, will pick up tomorrow.", "Pairing with QA on this one.", "Client asked for a change.",
          "Estimate was too low, needs more time.", "Deployed to staging.", "Waiting on API access."]


def quarter(x):
    return round(x * 4) / 4


def profile(emp):
    return "over" if emp % 10 == 0 else "mod" if emp % 7 == 0 else "norm"


def day_hours(rng, prof, weekday):
    if prof == "over":
        if weekday < 5:
            return quarter(rng.uniform(10, 11.5)) if rng.random() < 0.9 else None
        return quarter(rng.uniform(4, 8)) if rng.random() < 0.45 else None
    if weekday >= 5 or rng.random() < 0.04:  # weekends off, ~4% leave days
        return None
    if prof == "mod":
        return quarter(rng.uniform(9.25, 10.5)) if rng.random() < 0.6 else quarter(rng.uniform(8, 9))
    return quarter(rng.uniform(7.5, 9))


def flush(coll, buf, counts):
    if buf:
        coll.insert_many(buf, ordered=False)
        counts[coll.name] += len(buf)
        buf.clear()


def main():
    t0 = time.time()
    rng = random.Random(42)
    today = date.today()
    first = today - timedelta(days=183)
    with psycopg.connect(os.environ["PG_ADMIN_DSN"]) as conn, conn.cursor() as cur:
        if cur.execute("SELECT EXISTS (SELECT 1 FROM timesheets)").fetchone()[0]:
            print("seed: timesheets already has rows, nothing to do")
            return
        asg = defaultdict(lambda: defaultdict(lambda: [None, []]))  # emp -> project -> [assigned_on, task_ids]
        for emp, proj, task, on in cur.execute(
                "SELECT a.emp_id, t.project_id, a.task_id, a.assigned_on FROM assignments a "
                "JOIN tasks t USING (task_id) WHERE a.ended_on IS NULL ORDER BY 1, 2, 3"):
            asg[emp][proj][0] = on
            asg[emp][proj][1].append(task)

        def pick(emp, day, n):  # up to n (task_id) on distinct projects live on `day`
            live = [tasks for on, tasks in asg[emp].values() if on <= day]
            return [rng.choice(t) for t in rng.sample(live, min(n, len(live)))]

        rows = []
        for emp in range(8, 61):
            prof = profile(emp)
            for i in range((today - first).days):
                day = first + timedelta(days=i)
                h = day_hours(rng, prof, day.weekday())
                if h is None:
                    continue
                two = rng.random() < 0.7 and h >= 4
                tasks = pick(emp, day, 2 if two else 1)
                if len(tasks) == 2:
                    h1 = quarter(h * rng.uniform(0.35, 0.65))
                    split = [h1, h - h1]
                elif tasks:
                    split = [h]
                else:
                    continue
                rows += [(emp, t, day, hh, rng.random() < 0.92) for t, hh in zip(tasks, split)]
        for emp in rng.sample(range(8, 61), 6):  # today's drafts
            for t in pick(emp, today, 1):
                rows.append((emp, t, today, quarter(rng.uniform(2, 6)), True))

        with cur.copy("COPY timesheets (emp_id, task_id, work_date, hours, is_billable) FROM STDIN") as cp:
            for r in rows:
                cp.write_row(r)
        cur.execute("UPDATE timesheets SET status = 'submitted' WHERE work_date < %s", (today,))
        conn.commit()
        print(f"seed: {len(rows)} timesheet entries ({time.time() - t0:.0f}s)")

        cur.execute(f"""
            INSERT INTO approvals (entry_id, approver_id, decision, remark)
            SELECT t.entry_id, e.manager_id,
                   (CASE WHEN abs(hashtext(t.entry_id::text)::bigint) % 100 < 3 THEN 'rejected' ELSE 'approved' END)::approval_decision,
                   CASE WHEN abs(hashtext(t.entry_id::text)::bigint) % 100 < 3 THEN 'Please re-check these hours.' END
            FROM timesheets t JOIN employees e USING (emp_id)
            WHERE t.status = 'submitted' AND t.work_date < DATE '{today - timedelta(days=7)}'
            ORDER BY t.entry_id""")
        approvals = cur.rowcount
        conn.commit()
        print(f"seed: {approvals} approvals + ledger blocks ({time.time() - t0:.0f}s)")
        days = defaultdict(list)  # (emp, day) -> [(entry_id, task_id, hours)]
        for eid, emp, task, day, h in cur.execute(
                "SELECT entry_id, emp_id, task_id, work_date, hours FROM timesheets WHERE work_date < %s ORDER BY entry_id", (today,)):
            days[emp, day].append((eid, task, float(h)))

    db = MongoClient(os.environ["MONGO_URI"])["chronoledger"]
    counts = defaultdict(int)
    pings, events, edits, comments = [], [], [], []
    uid = lambda: str(uuid.UUID(int=rng.getrandbits(128), version=4))
    for (emp, day), ents in sorted(days.items()):
        prof, wd = profile(emp), day.weekday()
        base = datetime(day.year, day.month, day.day, tzinfo=UTC) - IST  # IST midnight in UTC
        at = lambda m: base + timedelta(minutes=m)
        if prof == "over" and wd < 5 and rng.random() < 0.55:
            t = rng.randint(10 * 60, 11 * 60)  # late starter, pings run into the night
        elif prof == "over" and wd >= 5:
            t = rng.randint(10 * 60, 11 * 60)
        else:
            t = rng.randint(8 * 60 + 30, 10 * 60)
        if rng.random() < 0.1:
            events.append({"emp_id": emp, "type": "login", "ts": at(t - 3)})
        for eid, task, h in ents:
            mins = int(h * 60 * rng.uniform(0.95, 1.0))
            a = rng.randint(mins // 3, 2 * mins // 3)
            chunks = [a, mins - a] if mins >= 120 and rng.random() < 0.5 else [mins]
            if rng.random() < 0.1:
                events.append({"emp_id": emp, "type": "timer_started", "ts": at(t), "task_id": task, "payload": {"source": "web"}})
            for i, c in enumerate(chunks):
                if i:
                    t += rng.randint(10, 40)  # idle break between two timer runs
                pings.append({"_id": uid(), "emp_id": emp, "task_id": task, "kind": "start", "ts": at(t)})
                pings += [{"_id": uid(), "emp_id": emp, "task_id": task, "kind": "heartbeat", "ts": at(t + k)}
                          for k in range(5, c + 1, 5)]
                pings.append({"_id": uid(), "emp_id": emp, "task_id": task, "kind": "stop", "ts": at(t + c)})
                t += c
            if rng.random() < 0.05:
                events.append({"emp_id": emp, "type": "entry_saved", "ts": at(t), "entry_id": Int64(eid), "task_id": task})
                events.append({"emp_id": emp, "type": "entry_submitted", "ts": at(t + 5), "entry_id": Int64(eid), "task_id": task})
            if rng.random() < 0.01:
                edits.append({"entry_id": Int64(eid), "emp_id": emp, "edited_by": emp, "old": {"hours": h + 0.5},
                              "new": {"hours": h}, "ts": at(t + 10)})
            if rng.random() < 0.012:
                body = rng.choice(BODIES)
                edited = rng.random() < 0.3
                comments.append({"task_id": task, "entry_id": Int64(eid), "emp_id": emp,
                                 "body": rng.choice(BODIES) if edited else body,
                                 "versions": [{"body": body, "ts": at(t + 15)}] if edited else [],
                                 "deleted": rng.random() < 0.05, "created_at": at(t + 15)})
            t += rng.randint(30, 75)  # gap before the next entry
        if len(pings) >= CHUNK:
            flush(db.timer_pings, pings, counts)
    for coll, buf in ((db.timer_pings, pings), (db.activity_events, events), (db.edit_history, edits),
                      (db.task_comments, comments)):
        for i in range(0, len(buf), CHUNK):
            db[coll.name].insert_many(buf[i:i + CHUNK], ordered=False)
            counts[coll.name] += len(buf[i:i + CHUNK])
    print(f"seed: mongo {dict(counts)}")
    print(f"seed: done in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
