import json
import os
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ..auth import require
from ..db import tx

router = APIRouter()
ROLES = ("finance", "admin", "auditor")
EXPORT_DIR = Path(os.environ.get("EXPORT_DIR", "/exports"))


@router.get("/ledger/blocks")
def blocks(limit: int = Query(50, ge=1, le=500), before_id: Optional[int] = None,
           user=Depends(require(*ROLES))):
    with tx(user) as c:
        return c.execute("SELECT * FROM ledger_blocks WHERE (%(b)s::bigint IS NULL OR block_id < %(b)s) "
                         "ORDER BY block_id DESC LIMIT %(l)s", {"b": before_id, "l": limit}).fetchall()


@router.get("/ledger/verify")
def verify(user=Depends(require(*ROLES))):
    with tx(user) as c:
        return c.execute("SELECT * FROM fn_verify_ledger()").fetchone()


@router.get("/ledger/verify/{entry_id}")
def verify_entry(entry_id: int, user=Depends(require(*ROLES))):
    with tx(user) as c:
        row = c.execute("SELECT * FROM fn_verify_entry(%s)", (entry_id,)).fetchone()
    if not row:
        raise HTTPException(404, "No ledger block for this entry")
    return row


@router.get("/ledger/digest")
def digest(user=Depends(require(*ROLES))):
    try:
        last = json.loads((EXPORT_DIR / "ledger_digest_latest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = None
    with tx(user) as c:
        cur = c.execute("SELECT * FROM fn_ledger_digest()").fetchone()
        consistent = True
        if last:
            b = c.execute("SELECT record_hash FROM ledger_blocks WHERE block_id = %s",
                          (last["latest_block_id"],)).fetchone()
            consistent = bool(b and b["record_hash"].strip() == last["latest_hash"]
                              and cur["block_count"] >= last["block_count"])
    return {"current": cur, "last_export": last, "consistent": consistent}
