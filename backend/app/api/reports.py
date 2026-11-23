import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from psycopg import sql

from ..auth import current_user
from ..db import tx

router = APIRouter()
FIN = ("finance", "admin", "auditor")
ANA = ("manager", "project_manager", "hr", "finance", "admin", "auditor")
F_EMP = {"emp_id": (int, "emp_id = %s")}
# name -> (view, roles, fixed ORDER BY, {query param: (parser, WHERE fragment with one bound %s)})
REPORTS = {
    "cost-rollup": ("v_cost_rollup", FIN,
                    "client_name NULLS LAST, project_name NULLS LAST, task_title NULLS LAST", {}),
    "cost-by-department": ("v_cost_by_department", FIN, "dept_name", {}),
    "invoice-support": ("v_invoice_support", FIN, "work_date, entry_id",
                        {"client_id": (int, "client_id = %s")}),
    "budget-burn": ("mv_budget_burn", ANA, "project_id", {}),
    "budget-burn-weekly": ("v_budget_burn_weekly", ANA, "project_id, week_start",
                           {"project_id": (int, "project_id = %s")}),
    "utilisation": ("mv_utilisation", ANA, "month DESC, emp_id", {}),
    "overtime-days": ("v_overtime_days", ANA, "work_date DESC, emp_id", {}),
    "overtime-weeks": ("v_overtime_weeks", ANA, "week_start DESC, emp_id", {}),
    "weekend-hours": ("v_weekend_hours", ANA, "month DESC, emp_id", {}),
    "overtime-streaks": ("mv_overtime_streaks", ANA, "streak_days DESC, streak_hours DESC", {}),
    "daily-hours": ("v_daily_hours", ANA, "work_date DESC, emp_id",
                    {**F_EMP, "from": (date.fromisoformat, "work_date >= %s"),
                     "to": (date.fromisoformat, "work_date <= %s")}),
}


# Per-person snapshots bypass RLS, so scoped roles read the live, RLS-filtered view instead.
SCOPED = {"mv_utilisation": "v_utilisation", "mv_overtime_streaks": "v_overtime_streaks"}


def safe(v):  # stop spreadsheet formula injection from text cells
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") else v


@router.get("/reports/{name}")
def report(name: str, request: Request, user=Depends(current_user)):
    if name not in REPORTS:
        raise HTTPException(404, "Unknown report")
    view, roles, order, filters = REPORTS[name]
    if user["role"] not in roles:
        raise HTTPException(403, "Not allowed for your role")
    if user["role"] in ("manager", "project_manager"):
        view = SCOPED.get(view, view)
    qp = request.query_params
    where, params = [], []
    try:
        for k, (parse, frag) in filters.items():
            if k in qp:
                where.append(sql.SQL(frag))
                params.append(parse(qp[k]))
        limit = int(qp.get("limit", 2000))
    except ValueError:
        raise HTTPException(422, "Invalid filter value")
    if not 1 <= limit <= 10000:
        raise HTTPException(422, "limit must be 1..10000")
    q = sql.SQL("SELECT * FROM {}").format(sql.Identifier(view))
    if where:
        q += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(where)
    q += sql.SQL(" ORDER BY " + order + " LIMIT %s")  # order is a constant from REPORTS
    with tx(user) as c:
        cur = c.execute(q, [*params, limit])
        cols = [d.name for d in cur.description]
        rows = cur.fetchall()
    if qp.get("format") == "csv":
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(cols)
        for r in rows:
            w.writerow([safe(r[k]) for k in cols])
        return Response(out.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})
    return rows
