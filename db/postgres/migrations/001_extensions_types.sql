-- ChronoLedger — 001: extensions and enum types

CREATE EXTENSION IF NOT EXISTS pgcrypto;   -- digest() for SHA-256 hashing
CREATE EXTENSION IF NOT EXISTS btree_gist; -- EXCLUDE USING gist on scalar + range
CREATE EXTENSION IF NOT EXISTS pg_stat_statements; -- query latency metrics (needs shared_preload_libraries)

DO $$ BEGIN
    CREATE TYPE employee_role AS ENUM
        ('employee', 'manager', 'project_manager', 'hr', 'finance', 'admin', 'auditor');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE project_status AS ENUM ('active', 'on_hold', 'closed', 'cancelled');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE task_status AS ENUM ('open', 'in_progress', 'done', 'closed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE timesheet_status AS ENUM ('draft', 'submitted', 'approved', 'rejected');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE approval_decision AS ENUM ('approved', 'rejected');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE risk_level AS ENUM ('low', 'medium', 'high');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
