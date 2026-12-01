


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

ALTER TABLE runs ADD COLUMN job_seen text;

UPDATE runs AS target
SET job_seen = coalesce((
    SELECT samples.job
    FROM samples
    WHERE samples.run_id = target.id
    GROUP BY samples.job
    ORDER BY
        (upper(samples.job) = ANY (ARRAY['CLEAN_R1']::text[])),
        count(*) DESC,
        min(samples.seq)
    LIMIT 1
), target.job);

CREATE TABLE thermal_settings (
    run_id    bigint NOT NULL REFERENCES runs ON DELETE CASCADE,
    hash      text NOT NULL,
    settings  jsonb NOT NULL,
    PRIMARY KEY (run_id, hash)
);

CREATE TABLE thermal_stats (
    run_id     bigint NOT NULL REFERENCES runs ON DELETE CASCADE,
    t          timestamptz NOT NULL,
    roi        text NOT NULL,
    max_c      double precision,
    mean_c     double precision,
    max_x      integer,
    max_y      integer,
    range_flag text CHECK (range_flag IN ('below', 'above')),
    settings   text,
    range_case smallint CHECK (range_case IN (1, 2)),
    settling   boolean NOT NULL DEFAULT false,
    PRIMARY KEY (run_id, t, roi)
);

CREATE TABLE thermal_cooling (
    run_id     bigint NOT NULL REFERENCES runs ON DELETE CASCADE,
    arc_off_at timestamptz NOT NULL,
    mark_s     integer NOT NULL CHECK (mark_s IN (0, 10, 30, 60)),
    roi        text NOT NULL,
    max_c      double precision,
    mean_c     double precision,
    max_x      integer,
    max_y      integer,
    range_flag text CHECK (range_flag IN ('below', 'above')),
    settings   text,
    range_case smallint CHECK (range_case IN (1, 2)),
    settling   boolean NOT NULL DEFAULT false,
    job        text,
    line        integer,
    frame_sha   text REFERENCES files,
    note        text,
    PRIMARY KEY (run_id, arc_off_at, mark_s, roi)
);

CREATE TABLE thermal_ranges (
    run_id     bigint NOT NULL REFERENCES runs ON DELETE CASCADE,
    t          timestamptz NOT NULL,
    range_case smallint NOT NULL CHECK (range_case IN (1, 2)),
    low_c      double precision NOT NULL,
    high_c     double precision NOT NULL,
    reason     text NOT NULL,
    PRIMARY KEY (run_id, t, range_case)
);

CREATE TABLE thermal_runs (
    run_id      bigint PRIMARY KEY REFERENCES runs ON DELETE CASCADE,
    peak_c      double precision,
    peak_range  text,
    cooling     integer NOT NULL DEFAULT 0,
    settings    text,
    settings_at timestamptz,
    revision    integer NOT NULL DEFAULT 0
);

SELECT set_config(
    'search_path',
    format('%I, pg_temp', current_setting('waam.runlog_schema')),
    true
);
