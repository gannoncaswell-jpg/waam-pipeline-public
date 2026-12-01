

DO $$
DECLARE
    runlog_schema text := current_schema();
    arc_schema text := CASE
        WHEN current_schema() = 'runlog' THEN 'cellarc'
        ELSE current_schema() || '_cellarc'
    END;
BEGIN
    PERFORM set_config('waam.runlog_schema', runlog_schema, true);
    PERFORM set_config('search_path', format('%I, pg_temp', arc_schema), true);
END
$$;

CREATE TABLE var_changes (
    run_id     bigint NOT NULL REFERENCES runs ON DELETE CASCADE,
    range_name text COLLATE "C" NOT NULL,
    changed    boolean NOT NULL,
    new_values jsonb NOT NULL,
    PRIMARY KEY (run_id, range_name)
);
CREATE INDEX var_changes_latest_changed
    ON var_changes (range_name, run_id) WHERE changed;

SELECT set_config(
    'search_path',
    format('%I, pg_temp', current_setting('waam.runlog_schema')),
    true
);
