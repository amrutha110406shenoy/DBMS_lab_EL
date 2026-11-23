-- ChronoLedger — 004: tamper-evident ledger (F11–F14).
-- Every approved decision appends one block whose record_hash is
-- SHA-256(canonical approved record || prev_hash). Blocks are append-only.

CREATE TABLE ledger_blocks (
    block_id     BIGSERIAL PRIMARY KEY,
    approval_id  BIGINT NOT NULL UNIQUE REFERENCES approvals(approval_id),
    record_hash  CHAR(64) NOT NULL,
    prev_hash    CHAR(64) NOT NULL,
    hash_version SMALLINT NOT NULL DEFAULT 1,  -- §5.4: a new hash format starts a new version
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Fixed field order and explicit formatting so the hash never depends on server settings
-- or on how a future PostgreSQL version prints a row.
CREATE OR REPLACE FUNCTION ledger_record_hash(t timesheets, a approvals, prev_hash TEXT)
RETURNS CHAR(64) LANGUAGE sql STABLE AS $$
    SELECT encode(digest(concat_ws('|',
        'v1',
        t.entry_id, t.emp_id, t.task_id,
        to_char(t.work_date, 'YYYY-MM-DD'),
        t.hours::text,
        CASE WHEN t.is_billable THEN 'true' ELSE 'false' END,
        coalesce(t.adjusts_entry_id::text, '-'),
        a.approval_id, a.approver_id, a.decision::text,
        to_char(a.approved_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        prev_hash
    ), 'sha256'), 'hex')
$$;

-- Applies a decision: sets the entry's status and, if approved, appends the ledger block.
-- SECURITY DEFINER so approvers need no UPDATE on timesheets or INSERT on ledger_blocks.
CREATE OR REPLACE FUNCTION trg_approvals_apply() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_entry timesheets;
    v_prev  CHAR(64);
BEGIN
    -- Re-checked under the row lock: a concurrent decision that committed first wins.
    UPDATE timesheets SET status = NEW.decision::text::timesheet_status
    WHERE entry_id = NEW.entry_id AND status = 'submitted'
    RETURNING * INTO v_entry;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'entry % was already decided', NEW.entry_id USING ERRCODE = 'serialization_failure';
    END IF;

    IF NEW.decision = 'approved' THEN
        -- The lock serialises appends so two concurrent approvals cannot both read the same
        -- head and fork the chain. It relies on READ COMMITTED taking a fresh snapshot per
        -- statement, so the head read below sees the block the previous holder committed.
        IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'approvals must run under READ COMMITTED to keep the ledger linear';
        END IF;
        PERFORM pg_advisory_xact_lock(7340001);
        SELECT record_hash INTO v_prev FROM ledger_blocks ORDER BY block_id DESC LIMIT 1;
        v_prev := coalesce(v_prev, repeat('0', 64));
        INSERT INTO ledger_blocks (approval_id, record_hash, prev_hash)
        VALUES (NEW.approval_id, ledger_record_hash(v_entry, NEW, v_prev), v_prev);
    END IF;
    RETURN NULL;
END $$;

CREATE TRIGGER approvals_apply
    AFTER INSERT ON approvals
    FOR EACH ROW EXECUTE FUNCTION trg_approvals_apply();

-- F12: append-only, enforced by triggers here and by REVOKEs in 009.
CREATE TRIGGER ledger_append_only
    BEFORE UPDATE OR DELETE ON ledger_blocks
    FOR EACH ROW EXECUTE FUNCTION trg_block_change();
CREATE TRIGGER ledger_no_truncate
    BEFORE TRUNCATE ON ledger_blocks
    FOR EACH STATEMENT EXECUTE FUNCTION trg_block_change();

-- F13: recompute every block from the live approved data and check every link, in one
-- set-based pass. Returns the first broken block, if any.
-- Deleting the newest block leaves a valid shorter chain; the exported digests (F14)
-- catch that, which is why they are stored outside the database.
CREATE OR REPLACE FUNCTION fn_verify_ledger()
RETURNS TABLE (ok BOOLEAN, blocks_checked BIGINT, first_broken_block BIGINT, reason TEXT)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    WITH chain AS (
        SELECT b.block_id, b.record_hash, b.prev_hash,
               row_number() OVER w AS rn,
               lag(b.record_hash) OVER w AS expected_prev,
               CASE WHEN a.approval_id IS NULL OR t.entry_id IS NULL THEN NULL
                    ELSE ledger_record_hash(t, a, b.prev_hash) END AS recomputed
        FROM ledger_blocks b
        LEFT JOIN approvals a  ON a.approval_id = b.approval_id
        LEFT JOIN timesheets t ON t.entry_id = a.entry_id
        WINDOW w AS (ORDER BY b.block_id)
    ), broken AS (
        SELECT block_id,
               CASE
                   WHEN rn = 1 AND prev_hash <> repeat('0', 64) THEN 'genesis prev_hash is not zero'
                   WHEN rn > 1 AND prev_hash <> expected_prev   THEN 'prev_hash does not match previous block'
                   WHEN recomputed IS NULL                      THEN 'approved record is missing'
                   WHEN recomputed <> record_hash               THEN 'record_hash does not match approved data'
               END AS reason
        FROM chain
    ), first_bad AS (
        SELECT block_id, reason FROM broken WHERE reason IS NOT NULL ORDER BY block_id LIMIT 1
    )
    SELECT (SELECT count(*) = 0 FROM first_bad),
           (SELECT count(*) FROM ledger_blocks),
           (SELECT block_id FROM first_bad),
           (SELECT reason FROM first_bad)
$$;

-- DFD 5.4: an auditor checks one invoiced entry against its block.
CREATE OR REPLACE FUNCTION fn_verify_entry(p_entry_id BIGINT)
RETURNS TABLE (entry_id BIGINT, block_id BIGINT, stored_hash CHAR(64), recomputed_hash CHAR(64), matches BOOLEAN)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT t.entry_id, b.block_id, b.record_hash, h.recomputed, b.record_hash = h.recomputed
    FROM timesheets t
    JOIN approvals a     ON a.entry_id = t.entry_id
    JOIN ledger_blocks b ON b.approval_id = a.approval_id
    CROSS JOIN LATERAL (SELECT ledger_record_hash(t, a, b.prev_hash) AS recomputed) h
    WHERE t.entry_id = p_entry_id
$$;

-- F14: the digest an auditor stores outside the database owner's control.
CREATE OR REPLACE FUNCTION fn_ledger_digest()
RETURNS TABLE (block_count BIGINT, latest_block_id BIGINT, latest_hash CHAR(64), taken_at TIMESTAMPTZ)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT (SELECT count(*) FROM ledger_blocks), b.block_id, b.record_hash, now()
    FROM (SELECT 1) one
    LEFT JOIN LATERAL (SELECT block_id, record_hash FROM ledger_blocks ORDER BY block_id DESC LIMIT 1) b ON true
$$;
