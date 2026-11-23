import logging
import os
import time

import jwt
from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from .db import pool, tx

router = APIRouter()
_bearer = HTTPBearer(auto_error=False)
SECRET = os.environ["JWT_SECRET"]
if SECRET == "dev-only-change-me" or len(SECRET) < 32:
    # anyone who knows a weak/default secret can mint an admin token
    if os.environ.get("CHRONO_ENV") == "production":
        raise RuntimeError("JWT_SECRET must be set to a random value of at least 32 characters")
    logging.getLogger("chronoledger").warning("JWT_SECRET is a development default; set it in .env before any real use")


class Login(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)


@router.post("/login")
def login(body: Login):
    with pool.connection() as conn:  # no role set: fn_login runs as login_app
        row = conn.execute("SELECT * FROM fn_login(%s, %s)", (body.email, body.password)).fetchone()
    if not row:
        raise HTTPException(401, "Invalid email or password")
    token = jwt.encode({"sub": str(row["emp_id"]), "role": row["role"], "name": row["name"],
                        "exp": int(time.time()) + 8 * 3600}, SECRET, algorithm="HS256")
    return {"token": token, "emp_id": row["emp_id"], "name": row["name"], "role": row["role"]}


def current_user(cred: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    try:
        c = jwt.decode(cred.credentials, SECRET, algorithms=["HS256"], options={"require": ["exp", "sub"]})
        return {"emp_id": int(c["sub"]), "role": c["role"], "name": c["name"]}
    except (AttributeError, jwt.PyJWTError, KeyError, ValueError):  # AttributeError: no credentials
        raise HTTPException(401, "Not authenticated", headers={"WWW-Authenticate": "Bearer"})


def require(*roles):
    def dep(user=Depends(current_user)):
        if user["role"] not in roles:
            raise HTTPException(403, "Not allowed for your role")
        return user
    return dep


@router.get("/me")
def me(user=Depends(current_user)):
    with tx(user) as c:  # current role from the database; 401 if deactivated
        return c.execute("SELECT emp_id, name, role FROM employees WHERE emp_id = %s", (user["emp_id"],)).fetchone()
