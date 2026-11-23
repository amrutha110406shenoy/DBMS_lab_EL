import json
import os
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ..auth import require
from ..db import tx

router = APIRouter()
EXPORT_DIR = Path(os.environ.get("EXPORT_DIR", "/exports"))


@router.get("/audit-log")
def audit_log(table: Optional[str] = Query(None, max_length=100), limit: int = Query(100, ge=1, le=1000),
              user=Depends(require("admin", "auditor"))):
    with tx(user) as c:
        return c.execute("SELECT * FROM audit_log WHERE (%(t)s::text IS NULL OR table_name = %(t)s) "
                         "ORDER BY audit_id DESC LIMIT %(l)s", {"t": table, "l": limit}).fetchall()


@router.get("/reconciliation")
def reconciliation(user=Depends(require("admin", "auditor"))):
    try:
        return json.loads((EXPORT_DIR / "reconciliation_latest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HTTPException(404, "No reconciliation report yet")


@router.get("/admin/slow-queries")
def slow_queries(user=Depends(require("admin"))):
    with tx(user) as c:
        return c.execute("SELECT query, calls, mean_exec_time, total_exec_time, rows "
                         "FROM pg_stat_statements ORDER BY mean_exec_time DESC LIMIT 20").fetchall()
