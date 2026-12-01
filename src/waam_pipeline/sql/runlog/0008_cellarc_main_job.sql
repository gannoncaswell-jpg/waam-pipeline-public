



DO $$
DECLARE
    runlog_schema text := current_schema();
    arc_schema text := CASE WHEN current_schema() = 'runlog' THEN 'cellarc'
                            ELSE current_schema() || '_cellarc' END;
BEGIN
    PERFORM set_config('waam.runlog_schema', runlog_schema, true);
    PERFORM set_config('search_path', format('%I, pg_temp', arc_schema), true);
END
$$;

ALTER TABLE runs ADD COLUMN main_job text;

UPDATE runs
SET main_job = summary->>'main_job'
WHERE jsonb_typeof(summary->'main_job') = 'string'
  AND char_length(summary->>'main_job') BETWEEN 1 AND 64;

SELECT set_config('search_path', format('%I, pg_temp', current_setting('waam.runlog_schema')), true);
