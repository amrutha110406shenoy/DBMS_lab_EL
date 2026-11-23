-- ChronoLedger — 010: 009's blanket REVOKE ... FROM PUBLIC also removed the extension's
-- default read access to the pg_stat_statements view (it lives in schema public).
GRANT SELECT ON pg_stat_statements TO role_admin;
