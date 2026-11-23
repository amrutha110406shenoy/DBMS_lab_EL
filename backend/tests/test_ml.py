"""ML unit tests: no database needed."""
from datetime import date, datetime, timedelta

import pytest

from app import ml


@pytest.mark.parametrize("kind", ["burnout", "drift"])
def test_synthetic_training_auc(kind):
    _, auc, old_auc = ml.fit_kind(kind)
    assert 0.8 < auc < 1.0 and old_auc is None


def test_old_model_scored_on_same_holdout():
    pipe, auc, _ = ml.fit_kind("drift")
    _, new_auc, old_auc = ml.fit_kind("drift", {"pipeline": pipe, "features": ml.FEATURES["drift"]})
    assert old_auc == pytest.approx(new_auc)  # same data, same seed: identical model and holdout


def test_seed_profiles_rank_as_intended():
    # 28-day feature values measured on the seeded data for each behaviour profile
    pipe, _, _ = ml.fit_kind("burnout")
    p = lambda v: pipe.predict_proba([v])[0][1]
    normal, moderate, overworked = [0, 0, 1.0, 0, 8.0, 0], [3, 0, 1.0, 0, 9.3, 12], [5, 0.1, 1.0, 0.06, 10.0, 17]
    assert p(normal) < 0.2 < p(moderate) < 0.7 < p(overworked)


def test_explain_top3_positive_sorted():
    pipe, _, _ = ml.fit_kind("burnout")
    values = [12, 0.2, 1.5, 0.2, 10.8, 22]  # overworked profile
    out = ml.explain(pipe, ml.FEATURES["burnout"], values)
    assert 0 < len(out) <= 3
    contribs = [f["contribution"] for f in out]
    assert all(c > 0 for c in contribs) and contribs == sorted(contribs, reverse=True)
    calm = ml.explain(pipe, ml.FEATURES["burnout"], [0, 0, 0.8, 0, 8, 0])
    assert len(calm) <= 3


def ping_day(day, heartbeats, first_h, last_h, late=0):
    base = datetime(day.year, day.month, day.day)
    return {"day": day, "heartbeats": heartbeats, "late": late,
            "first": base + timedelta(hours=first_h), "last": base + timedelta(hours=last_h)}


def test_burnout_features_hand_made():
    mon = date(2026, 11, 2)  # a Monday
    days = [ping_day(mon + timedelta(days=i), 120, 9, 20, late=0) for i in range(3)]  # Mon-Wed, 10h tracked each
    days.append(ping_day(mon + timedelta(days=4), 60, 9, 15))  # Fri, 5h tracked, 1h idle
    days.append(ping_day(mon + timedelta(days=5), 60, 10, 16, late=30))  # Sat, 5h tracked, 1h idle
    f = ml.burnout_features(days, [10, 10, 10, 5, 5])
    assert f["max_overtime_streak"] == 3
    assert f["weekend_share"] == pytest.approx(5 / 40)
    assert f["avg_idle_gap_hours"] == pytest.approx((1 + 1 + 1 + 1 + 1) / 5)
    assert f["late_night_share"] == pytest.approx(30 / 480)
    assert f["avg_daily_hours"] == pytest.approx(8.0)
    assert f["overtime_days"] == 3


def test_streak_broken_by_missing_day():
    mon = date(2026, 11, 2)
    days = [ping_day(mon, 120, 9, 20), ping_day(mon + timedelta(days=2), 120, 9, 20)]
    assert ml.burnout_features(days, [])["max_overtime_streak"] == 1


def test_burnout_features_no_data():
    assert all(v == 0 for v in ml.burnout_features([], []).values())


def test_drift_features_hand_made():
    f = ml.drift_features(cost_used=500, cost_last14=140, budget=1000, start=date(2026, 1, 1),
                          end=date(2026, 1, 11), as_of=date(2026, 1, 6), tasks_done=1, tasks_total=4)
    assert f["pct_budget_used"] == pytest.approx(50)
    assert f["pct_time_elapsed"] == pytest.approx(50)
    assert f["burn_ratio"] == pytest.approx(1.0)
    assert f["projected_pct_at_end"] == pytest.approx(50 + 100 * (140 / 14) * 5 / 1000)
    assert f["task_progress"] == pytest.approx(0.25)


def test_drift_features_zero_elapsed_and_empty():
    f = ml.drift_features(0, 0, 0, date(2026, 1, 10), date(2026, 1, 20), date(2026, 1, 1), 0, 0)
    assert f == {"pct_budget_used": 0, "pct_time_elapsed": 0, "burn_ratio": 0,
                 "projected_pct_at_end": 0, "task_progress": 0}
