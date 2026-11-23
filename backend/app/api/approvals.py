from typing import Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from ..auth import require
from ..db import tx

router = APIRouter()


class Decision(BaseModel):
    entry_id: int = Field(ge=1)
    decision: Literal["approved", "rejected"]
    remark: Optional[str] = Field(None, max_length=4000)


@router.get("/approvals/queue")
def queue(user=Depends(require("manager", "admin"))):
    # RLS limits a manager to direct reports; own entries are excluded for everyone
    with tx(user) as c:
        return c.execute(
            "SELECT t.*, e.name AS emp_name, k.title AS task_title, p.project_name "
            "FROM timesheets t JOIN employees e ON e.emp_id = t.emp_id "
            "JOIN tasks k ON k.task_id = t.task_id JOIN projects p ON p.project_id = k.project_id "
            "WHERE t.status = 'submitted' AND t.emp_id <> %s "
            "ORDER BY t.work_date, t.entry_id LIMIT 1000", (user["emp_id"],)).fetchall()


@router.post("/approvals")
def decide(body: Decision, user=Depends(require("manager", "admin"))):
    with tx(user) as c:
        a = c.execute("INSERT INTO approvals (entry_id, approver_id, decision, remark) "
                      "VALUES (%s, %s, %s, %s) RETURNING *",
                      (body.entry_id, user["emp_id"], body.decision, body.remark)).fetchone()
        b = c.execute("SELECT block_id FROM ledger_blocks WHERE approval_id = %s",
                      (a["approval_id"],)).fetchone()
    return {"approval": a, "block_id": b["block_id"] if b else None}


@router.get("/approvals")
def list_approvals(entry_id: Optional[int] = None,
                   user=Depends(require("manager", "admin", "finance", "auditor"))):
    with tx(user) as c:
        return c.execute("SELECT * FROM approvals WHERE (%(e)s::bigint IS NULL OR entry_id = %(e)s) "
                         "ORDER BY approval_id DESC LIMIT 500", {"e": entry_id}).fetchall()
