from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator

from ..auth import current_user, require
from ..db import tx

router = APIRouter()
VIEWERS = ("hr", "manager", "project_manager", "admin")


@router.get("/risk/latest")
def latest(user=Depends(require(*VIEWERS))):
    with tx(user) as c:
        return c.execute("SELECT * FROM v_risk_latest ORDER BY coalesce(burnout_score, drift_score) DESC").fetchall()


@router.get("/risk/mine")
def mine(user=Depends(require("employee", "manager", "project_manager", "hr", "admin"))):
    # an employee's own latest burnout indicator; RLS gives employees no other rows
    with tx(user) as c:
        return c.execute("SELECT * FROM v_risk_latest WHERE emp_id = %s", (user["emp_id"],)).fetchall()


@router.get("/risk/alerts")
def alerts(user=Depends(require(*VIEWERS))):
    with tx(user) as c:
        return c.execute("SELECT * FROM v_risk_latest WHERE risk_level = 'high' "
                         "ORDER BY coalesce(burnout_score, drift_score) DESC").fetchall()


@router.get("/risk/summary")
def summary(user=Depends(current_user)):
    with tx(user) as c:
        return c.execute("SELECT * FROM v_risk_summary ORDER BY dept_name, risk_level").fetchall()


@router.get("/risk/thresholds")
def thresholds(user=Depends(require("hr", "admin"))):
    with tx(user) as c:
        return c.execute("SELECT * FROM risk_thresholds ORDER BY kind").fetchall()


class Thresholds(BaseModel):
    medium: Decimal = Field(gt=0, le=1, decimal_places=3)
    high: Decimal = Field(gt=0, le=1, decimal_places=3)

    @model_validator(mode="after")
    def ordered(self):
        if self.medium >= self.high:
            raise ValueError("medium must be below high")
        return self


@router.put("/risk/thresholds/{kind}")
def put_thresholds(kind: Literal["burnout", "drift"], body: Thresholds, user=Depends(require("hr", "admin"))):
    with tx(user) as c:
        row = c.execute("UPDATE risk_thresholds SET medium = %s, high = %s WHERE kind = %s RETURNING *",
                        (body.medium, body.high, kind)).fetchone()
    if not row:
        raise HTTPException(404, "Not found")
    return row
