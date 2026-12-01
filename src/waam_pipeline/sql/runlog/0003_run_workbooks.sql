









CREATE TABLE workbook_releases (
    version         text COLLATE "C" PRIMARY KEY,
    file_sha256     text NOT NULL,
    code_sha256     text NOT NULL,
    size            bigint NOT NULL,
    published_at    text NOT NULL,
    published_by    text NOT NULL,
    retired_at      text,
    retired_reason  text,
    revision        text NOT NULL,
    source_json     text NOT NULL
);

CREATE TABLE workbooks (
    workbook_id     text COLLATE "C" PRIMARY KEY,
    account         text NOT NULL,
    release         text COLLATE "C" NOT NULL,
    release_sha256  text NOT NULL,
    code_sha256     text NOT NULL,
    copy_sha256     text NOT NULL,
    server          text NOT NULL,
    issued_at       text COLLATE "C" NOT NULL,
    retired_at      text,
    retired_by      text,
    retired_reason  text,
    last_sync_at    text,
    pushes          integer NOT NULL,
    revision        text NOT NULL,
    source_json     text NOT NULL
);
CREATE INDEX workbooks_account ON workbooks (account);

CREATE TABLE workbook_syncs (
    log_id       text COLLATE "C" NOT NULL,
    line         bigint NOT NULL,
    end_offset   bigint NOT NULL,
    at           text COLLATE "C" NOT NULL,
    account      text NOT NULL,
    workbook     text COLLATE "C",
    release      text,
    code_sha256  text,
    action       text NOT NULL,
    dataset      text,
    run_id       text COLLATE "C",
    push_id      text,
    rows         integer,
    status       integer NOT NULL,
    detail       text,
    PRIMARY KEY (log_id, line)
);
CREATE INDEX workbook_syncs_workbook ON workbook_syncs (workbook);
CREATE INDEX workbook_syncs_at ON workbook_syncs (at);
