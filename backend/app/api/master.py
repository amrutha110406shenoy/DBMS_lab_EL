from datetime import date
from decimal import Decimal
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, create_model
from psycopg import sql

from ..auth import current_user, require
from ..db import tx

router = APIRouter()

# entity -> (table, pk, write roles, {column: (type, required_on_create)}, select list)
STR = Optional[str]
ENT = {
    "departments": ("departments", "dept_id", ("admin",), {
        "dept_name": (str, True), "head_emp_id": (Optional[int], False), "is_active": (bool, False)}, None),
    "clients": ("clients", "client_id", ("admin",), {
        "client_name": (str, True), "contact_email": (STR, False), "billing_terms": (STR, False),
        "is_active": (bool, False)}, None),
    "projects": ("projects", "project_id", ("admin", "project_manager"), {
        "client_id": (int, True), "project_name": (str, True), "start_date": (date, True),
        "end_date": (Optional[date], False), "budget_hours": (Decimal, True),
        "budget_amount": (Decimal, True),
        "status": (Literal["active", "on_hold", "closed", "cancelled"], False)}, None),
    "tasks": ("tasks", "task_id", ("admin", "project_manager"), {
        "project_id": (int, True), "title": (str, True), "estimated_hours": (Optional[Decimal], False),
        "status": (Literal["open", "in_progress", "done", "closed"], False)}, None),
    "assignments": ("assignments", "assign_id", ("admin", "project_manager"), {
        "emp_id": (int, True), "task_id": (int, True), "assigned_on": (date, False),
        "ended_on": (Optional[date], False)}, None),
    "employees": ("employees", "emp_id", ("admin",), {
        "dept_id": (Optional[int], False), "manager_id": (Optional[int], False), "name": (str, True),
        "email": (str, True), "role": (Literal["employee", "manager", "project_manager", "hr",
                                               "finance", "admin", "auditor"], False),
        "joined_at": (date, False), "is_active": (bool, False), "password": (str, True)},
        # password_hash is admin-only and must never be returned
        "emp_id, dept_id, manager_id, name, email, role, joined_at, is_active"),
}
# length cap for text columns; numeric bounds in _field keep NUMERIC from overflowing
STR_MAX = 200


def _field(t, required):
    ann = t
    kw = {}
    if t in (str, Optional[str]):
        kw["max_length"] = STR_MAX
    if t in (Decimal, Optional[Decimal]):
        kw.update(ge=0, lt=Decimal("1e10"), decimal_places=2)
    if t in (int, Optional[int]):
        kw.update(ge=1, lt=2**31)
    if required and t is str:
        kw["min_length"] = 1
    return ann, Field(... if required else None, **kw)


def make(name):
    table, pk, wroles, cols, sel = ENT[name]
    cols_sql = sql.SQL(sel) if sel else sql.SQL("*")
    C = create_model(f"{name}_in", **{c: _field(t, req) for c, (t, req) in cols.items()})
    P = create_model(f"{name}_patch", reason=(str, Field("", max_length=500)),
                     **{c: _field(Optional[t] if t is not bool else bool, False) for c, (t, _) in cols.items()})
    ident = lambda c: sql.Identifier("password_hash" if c == "password" else c)
    val = lambda c: sql.SQL("crypt(%s, gen_salt('bf', 10))") if c == "password" else sql.SQL("%s")

    def list_rows(extra="", params=()):
        q = sql.SQL("SELECT {} FROM {} ").format(cols_sql, sql.Identifier(table)) + sql.SQL(extra) + \
            sql.SQL(" ORDER BY ") + sql.Identifier(pk)
        return q, params

    if name == "tasks":
        @router.get("/tasks")
        def lst(project_id: Optional[int] = None, user=Depends(current_user)):
            q, p = list_rows("WHERE project_id = %s", (project_id,)) if project_id else list_rows()
            with tx(user) as c:
                return c.execute(q, p).fetchall()
    elif name == "assignments":
        @router.get("/assignments")
        def lst(emp_id: Optional[int] = None, user=Depends(current_user)):
            q, p = list_rows("WHERE emp_id = %s", (emp_id,)) if emp_id else list_rows()
            with tx(user) as c:
                return c.execute(q, p).fetchall()
    else:
        @router.get(f"/{name}")
        def lst(user=Depends(current_user)):
            with tx(user) as c:
                return c.execute(*list_rows()).fetchall()

    @router.post(f"/{name}")
    def create(body: C, user=Depends(require(*wroles))):
        d = body.model_dump(exclude_unset=True)
        q = sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING {}").format(
            sql.Identifier(table), sql.SQL(", ").join(ident(k) for k in d),
            sql.SQL(", ").join(val(k) for k in d), cols_sql)
        with tx(user) as c:
            return c.execute(q, list(d.values())).fetchone()

    @router.patch(f"/{name}/{{item_id}}")
    def patch(item_id: int, body: P, user=Depends(require(*wroles))):
        d = body.model_dump(exclude_unset=True)
        reason = d.pop("reason", "")
        if not d:
            raise HTTPException(400, "No fields to update")
        q = sql.SQL("UPDATE {} SET {} WHERE {} = %s RETURNING {}").format(
            sql.Identifier(table), sql.SQL(", ").join(ident(k) + sql.SQL(" = ") + val(k) for k in d),
            sql.Identifier(pk), cols_sql)
        with tx(user, reason) as c:
            row = c.execute(q, [*d.values(), item_id]).fetchone()
        if not row:
            raise HTTPException(404, "Not found")
        return row


for _n in ENT:
    make(_n)


@router.get("/my/tasks")
def my_tasks(user=Depends(current_user)):
    with tx(user) as c:
        return c.execute(
            "SELECT t.task_id, t.title, t.status, p.project_id, p.project_name "
            "FROM assignments a JOIN tasks t ON t.task_id = a.task_id "
            "JOIN projects p ON p.project_id = t.project_id "
            "WHERE a.emp_id = %s AND a.assigned_on <= CURRENT_DATE "
            "AND (a.ended_on IS NULL OR a.ended_on >= CURRENT_DATE) "
            "AND p.status = 'active' AND t.status <> 'closed' ORDER BY p.project_name, t.title",
            (user["emp_id"],)).fetchall()


@router.get("/billing-rates")
def rates(emp_id: Optional[int] = None, user=Depends(require("finance", "admin", "auditor"))):
    with tx(user) as c:
        return c.execute("SELECT * FROM billing_rates WHERE (%s::int IS NULL OR emp_id = %s) "
                         "ORDER BY emp_id, effective_from DESC", (emp_id, emp_id)).fetchall()


class Rate(BaseModel):
    emp_id: int = Field(ge=1, lt=2**31)
    hourly_rate: Decimal = Field(gt=0, lt=Decimal("1e8"), decimal_places=2)
    effective_from: date


@router.post("/billing-rates")
def set_rate(body: Rate, user=Depends(require("finance"))):
    with tx(user) as c:
        r = c.execute("SELECT fn_set_billing_rate(%s, %s, %s) AS rate_id",
                      (body.emp_id, body.hourly_rate, body.effective_from)).fetchone()
    return {"rate_id": r["rate_id"]}
