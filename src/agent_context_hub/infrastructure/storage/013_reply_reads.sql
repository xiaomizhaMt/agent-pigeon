CREATE TABLE messaging_reply_read_baseline (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    group_rowid INTEGER NOT NULL
);
INSERT INTO messaging_reply_read_baseline
SELECT 1, COALESCE(MAX(rowid), 0) FROM messaging_reply_groups;

CREATE TABLE messaging_reply_reads (
    reply_group_id TEXT NOT NULL REFERENCES messaging_reply_groups(reply_group_id),
    session_id TEXT NOT NULL,
    partial_at REAL NOT NULL,
    completed_at REAL,
    PRIMARY KEY (reply_group_id, session_id)
);
