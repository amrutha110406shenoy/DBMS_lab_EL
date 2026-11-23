import os
from contextlib import contextmanager

from fastapi import HTTPException
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pymongo import MongoClient

# check= validates on checkout (~0.1 ms) so a Postgres restart doesn't hand out dead connections.
pool = ConnectionPool(os.environ["PG_APP_DSN"], min_size=2, max_size=int(os.environ.get("PG_POOL_MAX", 16)),
                      open=True, kwargs={"row_factory": dict_row}, check=ConnectionPool.check_connection)
mdb = MongoClient(os.environ["MONGO_URI"], tz_aware=True, serverSelectionTimeoutMS=5000)["chronoledger"]


@contextmanager
def tx(user, reason=""):
    """One transaction per request; commits on success, rolls back on any exception.
    The DB role comes from the employees table, not the token, so deactivation and role
    changes apply immediately; it costs nothing extra (same single statement)."""
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT set_config('role', 'role_' || s.role, true), set_config('app.emp_id', %s, true),"
            " set_config('app.reason', %s, true) FROM fn_session(%s) s",
            (str(user["emp_id"]), reason, user["emp_id"])).fetchone()
        if row is None:
            raise HTTPException(401, "Account inactive or not found", headers={"WWW-Authenticate": "Bearer"})
        yield conn
