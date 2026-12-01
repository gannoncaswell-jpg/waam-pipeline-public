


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

ALTER TABLE samples
    ADD COLUMN r1_s integer,
    ADD COLUMN r1_l integer,
    ADD COLUMN r1_u integer,
    ADD COLUMN r1_r integer,
    ADD COLUMN r1_b integer,
    ADD COLUMN r1_t integer,
    ADD COLUMN s1 integer;

ALTER TABLE live_samples
    ADD COLUMN r1_s integer,
    ADD COLUMN r1_l integer,
    ADD COLUMN r1_u integer,
    ADD COLUMN r1_r integer,
    ADD COLUMN r1_b integer,
    ADD COLUMN r1_t integer,
    ADD COLUMN s1 integer;

SELECT set_config(
    'search_path',
    format('%I, pg_temp', current_setting('waam.runlog_schema')),
    true
);
