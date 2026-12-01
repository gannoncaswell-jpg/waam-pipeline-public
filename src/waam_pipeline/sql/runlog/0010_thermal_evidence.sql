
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

ALTER TABLE thermal_stats ADD COLUMN job text;
ALTER TABLE thermal_stats ADD COLUMN line integer;
ALTER TABLE thermal_cooling ADD COLUMN captured_at timestamptz;

CREATE TABLE thermal_frames (
    run_id bigint NOT NULL REFERENCES runs ON DELETE CASCADE,
    captured_at timestamptz NOT NULL,
    frame_sha text NOT NULL REFERENCES files,
    kind text NOT NULL CHECK (kind IN ('reading', 'cooling')),
    settings text,
    job text,
    line integer,
    PRIMARY KEY (run_id, captured_at, kind)
);

SELECT set_config('search_path', format('%I, pg_temp', current_setting('waam.runlog_schema')), true);
