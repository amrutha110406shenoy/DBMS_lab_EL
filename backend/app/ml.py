"""Burnout and budget-drift risk models (ARCHITECTURE section 6). `python -m app.ml train|score`."""
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import joblib
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

FEATURES = {
    "burnout": ["max_overtime_streak", "weekend_share", "avg_idle_gap_hours",
                "late_night_share", "avg_daily_hours", "overtime_days"],
    "drift": ["pct_budget_used", "pct_time_elapsed", "burn_ratio",
              "projected_pct_at_end", "task_progress"],
}
HB_HOURS = 5 / 60  # one heartbeat = 5 minutes tracked
IST = timedelta(hours=5, minutes=30)


# ---- pure feature math (no DB) ----

def burnout_features(ping_days, daily_hours):
    """ping_days: [{day: date, heartbeats, first, last, late}] per IST day; daily_hours: logged hours per day."""
    tracked = {d["day"]: d["heartbeats"] * HB_HOURS for d in ping_days}
    total = sum(tracked.values())
    best = streak = 0
    prev = None
    for day in sorted(tracked):
        if tracked[day] > 9:
            streak = streak + 1 if prev is not None and (day - prev).days == 1 else 1
            prev, best = day, max(best, streak)
        else:
            prev = None
    gaps = [max(0.0, (d["last"] - d["first"]).total_seconds() / 3600 - tracked[d["day"]]) for d in ping_days]
    beats = sum(d["heartbeats"] for d in ping_days)
    hours = [float(h) for h in daily_hours]
    return {
        "max_overtime_streak": best,
        "weekend_share": sum(h for d, h in tracked.items() if d.weekday() >= 5) / total if total else 0.0,
        "avg_idle_gap_hours": sum(gaps) / len(gaps) if gaps else 0.0,
        "late_night_share": sum(d["late"] for d in ping_days) / beats if beats else 0.0,
        "avg_daily_hours": sum(hours) / len(hours) if hours else 0.0,
        "overtime_days": sum(1 for h in hours if h > 9),
    }


def drift_features(cost_used, cost_last14, budget, start, end, as_of, tasks_done, tasks_total):
    budget, cost_used, cost_last14 = float(budget), float(cost_used), float(cost_last14)
    span = (end - start).days
    used = 100 * cost_used / budget if budget else 0.0
    elapsed = 100 * min(max((as_of - start).days, 0), span) / span if span > 0 else 0.0
    remaining = max((end - as_of).days, 0)
    return {
        "pct_budget_used": used,
        "pct_time_elapsed": elapsed,
        "burn_ratio": used / elapsed if elapsed > 0 else 0.0,
        "projected_pct_at_end": used + (100 * cost_last14 / 14 * remaining / budget if budget else 0.0),
        "task_progress": tasks_done / tasks_total if tasks_total else 0.0,
    }


def explain(pipe, features, values):
    """Top 3 positive contributions (coef x scaled value), largest first."""
    x = pipe.named_steps["scaler"].transform([values])[0]
    contrib = x * pipe.named_steps["clf"].coef_[0]
    top = sorted(((c, f, v) for c, f, v in zip(contrib, features, values) if c > 0), reverse=True)[:3]
    return [{"feature": f, "value": round(float(v), 4), "contribution": round(float(c), 4)} for c, f, v in top]


# ---- synthetic training ----

def synth(kind, n=2000, seed=7):
    rng = np.random.default_rng(seed)
    if kind == "burnout":
        # Group ranges are the seed profiles' measured 28-day feature ranges, widened a little.
        # shortcut: synthetic labels, retrain on real outcomes (e.g. HR-confirmed burnout) once they exist.
        g = rng.choice(3, size=n, p=[0.7, 0.15, 0.15])  # normal / moderate overtime / overworked
        u = lambda a, b, c: np.where(g == 0, rng.uniform(*a, n), np.where(g == 1, rng.uniform(*b, n), rng.uniform(*c, n)))
        streak = np.where(g == 0, rng.integers(0, 2, n), np.where(g == 1, rng.integers(1, 6, n), rng.integers(4, 10, n)))
        weekend = u((0, 0.02), (0, 0.05), (0.03, 0.25))
        idle = u((0.6, 1.5), (0.7, 1.4), (0.8, 1.6))
        late = u((0, 0.01), (0, 0.02), (0.03, 0.2))
        avg = u((7.3, 8.8), (8.8, 9.7), (9.3, 11))
        ot = u((0, 2), (8, 16), (15, 24))
        X = np.column_stack([streak, weekend, idle, late, avg, ot])
        # Sustained overtime plus weekend and late-night work drive risk; moderate overtime alone sits near the boundary.
        z = 0.3 * streak + 6 * weekend + 8 * late + 0.8 * (avg - 8) + 0.12 * ot + rng.normal(0, 1, n)
        y = (z > 3.2).astype(int)
    else:
        elapsed = rng.uniform(5, 95, n)
        ratio = np.clip(rng.lognormal(0, 0.35, n), 0.2, 3)
        used = elapsed * ratio
        proj = used + (100 - elapsed) * ratio * rng.normal(1, 0.2, n)
        progress = np.clip(elapsed / 100 * rng.normal(1, 0.3, n), 0, 1)
        X = np.column_stack([used, elapsed, ratio, proj, progress])
        z = 4 * (proj / 100 - 1) + 1.5 * (ratio - 1) - 0.5 * (progress - elapsed / 100) + rng.normal(0, 0.5, n)
        y = (z > 0.8).astype(int)
    return X, y


def fit_kind(kind, old=None):
    """Returns (pipeline, new_auc, old_auc). Both models are scored on the same holdout (§5.4)."""
    X, y = synth(kind)
    Xtr, Xte, ytr, yte = train_test_split(X, y, test_size=0.25, random_state=7, stratify=y)
    pipe = Pipeline([("scaler", StandardScaler()), ("clf", LogisticRegression(max_iter=1000))]).fit(Xtr, ytr)
    auc = lambda p: float(roc_auc_score(yte, p.predict_proba(Xte)[:, 1]))
    return pipe, auc(pipe), auc(old["pipeline"]) if old and old["features"] == FEATURES[kind] else None


def _path(kind):
    return os.path.join(os.environ.get("MODEL_DIR", "/models"), f"{kind}.joblib")


def train():
    os.makedirs(os.environ.get("MODEL_DIR", "/models"), exist_ok=True)
    out = {}
    for kind, feats in FEATURES.items():
        old = joblib.load(_path(kind)) if os.path.exists(_path(kind)) else None
        pipe, auc, old_auc = fit_kind(kind, old)
        promoted = old_auc is None or auc >= old_auc
        if promoted:
            now = datetime.now(timezone.utc)
            joblib.dump({"pipeline": pipe, "features": feats, "version": f"{kind}-{now:%Y%m%d%H%M%S}",
                         "auc": auc, "trained_at": now.isoformat()}, _path(kind))
        out[kind] = {"auc": round(auc, 4), "promoted": promoted}
    return out


def _load(kind):
    if not os.path.exists(_path(kind)):
        train()
    return joblib.load(_path(kind))


# ---- scoring (needs DBs; imported lazily so unit tests need neither) ----

def mongo_ping_days(db, emp_ids, start, end):
    """Per employee per IST day heartbeat counts, first/last ping and late-night (21:00-06:00 IST) heartbeats."""
    hr = {"$hour": {"date": "$ts", "timezone": "Asia/Kolkata"}}
    hb = {"$eq": ["$kind", "heartbeat"]}
    late = {"$cond": [{"$and": [hb, {"$or": [{"$gte": [hr, 21]}, {"$lt": [hr, 6]}]}]}, 1, 0]}
    lo = datetime(start.year, start.month, start.day) - IST  # naive UTC, as pymongo returns by default
    hi = datetime(end.year, end.month, end.day) + timedelta(days=1) - IST
    rows = db.timer_pings.aggregate([
        {"$match": {"emp_id": {"$in": emp_ids}, "ts": {"$gte": lo, "$lt": hi}}},
        {"$group": {"_id": {"emp": "$emp_id",
                            "day": {"$dateToString": {"format": "%Y-%m-%d", "date": "$ts", "timezone": "Asia/Kolkata"}}},
                    "heartbeats": {"$sum": {"$cond": [hb, 1, 0]}}, "first": {"$min": "$ts"},
                    "last": {"$max": "$ts"}, "late": {"$sum": late}}},
    ], allowDiskUse=True)
    out = defaultdict(list)
    for r in rows:
        out[r["_id"]["emp"]].append({"day": date.fromisoformat(r["_id"]["day"]), "heartbeats": r["heartbeats"],
                                     "first": r["first"], "last": r["last"], "late": r["late"]})
    return out


def score():
    import psycopg
    from psycopg.types.json import Jsonb
    from pymongo import MongoClient

    models = {k: _load(k) for k in FEATURES}
    db = MongoClient(os.environ["MONGO_URI"])["chronoledger"]
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=27)
    summary = {"employees": 0, "projects": 0, "high_burnout": 0, "high_drift": 0}

    def insert(cur, col, ident, key, m, feats):
        vals = [feats[f] for f in m["features"]]
        p = float(m["pipeline"].predict_proba([vals])[0][1])
        cur.execute(f"INSERT INTO risk_scores ({ident}, {col}, factors, model_version, data_window_start, data_window_end) "
                    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING risk_level",
                    (key, round(p, 4), Jsonb(explain(m["pipeline"], m["features"], vals)), m["version"], start, end))
        return cur.fetchone()[0] == "high"

    with psycopg.connect(os.environ["PG_ADMIN_DSN"]) as conn, conn.cursor() as cur:
        hours = defaultdict(list)
        for emp, h in cur.execute("SELECT d.emp_id, d.hours FROM v_daily_hours d JOIN employees e USING (emp_id) "
                                  "WHERE e.is_active AND d.work_date BETWEEN %s AND %s", (start, end)):
            hours[emp].append(h)
        emp_ids = sorted(hours)  # only people who logged time in the window; others have nothing to score
        pings = mongo_ping_days(db, emp_ids, start, end)
        for emp in emp_ids:
            summary["employees"] += 1
            summary["high_burnout"] += insert(cur, "burnout_score", "emp_id", emp, models["burnout"],
                                              burnout_features(pings.get(emp, []), hours.get(emp, [])))
        tasks = {r[0]: (r[1], r[2]) for r in cur.execute(
            "SELECT project_id, count(*) FILTER (WHERE status IN ('done','closed')), count(*) FROM tasks GROUP BY project_id")}
        projects = cur.execute(
            "SELECT p.project_id, p.budget_amount, p.start_date, p.end_date, coalesce(sum(ec.cost), 0), "
            "coalesce(sum(ec.cost) FILTER (WHERE ec.work_date > %s), 0) "
            "FROM projects p LEFT JOIN v_entry_cost ec ON ec.project_id = p.project_id AND ec.status IN ('submitted','approved') "
            # open-ended projects have no schedule to drift from; one NULL end_date must not abort the run
            "WHERE p.status = 'active' AND p.end_date IS NOT NULL GROUP BY p.project_id ORDER BY p.project_id",
            (end - timedelta(days=14),)).fetchall()
        for pid, budget, s, e, cost, cost14 in projects:
            summary["projects"] += 1
            done, total = tasks.get(pid, (0, 0))
            summary["high_drift"] += insert(cur, "drift_score", "project_id", pid, models["drift"],
                                            drift_features(cost, cost14, budget, s, e, end, done, total))
    return summary


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd not in ("train", "score"):
        sys.exit("usage: python -m app.ml train|score")
    print(json.dumps(train() if cmd == "train" else score()))
