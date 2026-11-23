-- ChronoLedger — 011: fn_login ran crypt() on every employee row (the planner may evaluate
-- the bcrypt predicate before the email filter): ~4 s per login and a cheap DoS. Find the
-- row first, then hash exactly once. An unknown email still pays one bcrypt, so response
-- time doesn't reveal which emails exist.
CREATE OR REPLACE FUNCTION fn_login(p_email TEXT, p_password TEXT)
RETURNS TABLE (emp_id INTEGER, name TEXT, role employee_role)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    e employees;
BEGIN
    SELECT * INTO e FROM employees x WHERE lower(x.email) = lower(p_email) AND x.is_active;
    IF e.emp_id IS NULL THEN
        PERFORM crypt(p_password, gen_salt('bf', 10));
        RETURN;
    END IF;
    IF e.password_hash = crypt(p_password, e.password_hash) THEN
        RETURN QUERY SELECT e.emp_id, e.name, e.role;
    END IF;
END $$;
