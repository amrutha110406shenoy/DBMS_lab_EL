import os
import sys
from pathlib import Path

import psycopg
from psycopg import sql

DB_DIR = Path(os.environ.get("DB_DIR", "/db"))


def main():
    with psycopg.connect(os.environ["PG_ADMIN_DSN"]) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                     "version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT now())")
        conn.commit()
        done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        for f in sorted((DB_DIR / "postgres" / "migrations").glob("*.sql")):
            if f.name in done:
                continue
            conn.execute(f.read_text(encoding="utf-8"))  # no params: file may contain % and ;
            conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (f.name,))
            conn.commit()
            print("applied", f.name)
        conn.execute(sql.SQL("ALTER ROLE login_app PASSWORD {}").format(
            sql.Literal(os.environ["PG_APP_PASSWORD"])))
        conn.commit()
        if conn.execute("SELECT NOT EXISTS (SELECT 1 FROM employees)").fetchone()[0]:
            conn.execute((DB_DIR / "postgres" / "seed" / "seed_data.sql").read_text(encoding="utf-8"))
            conn.commit()
            print("applied seed_data.sql")
    print("migrate done")


if __name__ == "__main__":
    sys.exit(main())
