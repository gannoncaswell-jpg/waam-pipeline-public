








CREATE TABLE packets (
    serial          text COLLATE "C" PRIMARY KEY,
    status          text NOT NULL,
    run_id          text COLLATE "C",
    reserved        text COLLATE "C" UNIQUE,
    form            text NOT NULL,
    rev             text NOT NULL,
    layout_version  integer NOT NULL,
    units           text NOT NULL,
    first_layer     bigint NOT NULL,
    layers          integer NOT NULL,
    row_count       integer NOT NULL,
    pages           integer NOT NULL,
    issued_by       text NOT NULL,
    issued_at       text COLLATE "C" NOT NULL,
    bound_at        text,
    bound_by        text,
    voided_at       text,
    voided_by       text,
    void_reason     text,
    pdf_sha256      text NOT NULL,
    revision        text NOT NULL,
    source_json     text NOT NULL
);
CREATE INDEX packets_run ON packets (run_id);
CREATE INDEX packets_issued_by ON packets (issued_by);
