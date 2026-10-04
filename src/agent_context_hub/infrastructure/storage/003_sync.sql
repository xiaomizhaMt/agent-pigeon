CREATE TABLE sync_pairs (
    pair_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    payload TEXT NOT NULL
) STRICT;
CREATE TABLE sync_deliveries (
    delivery_id TEXT PRIMARY KEY,
    pair_id TEXT NOT NULL REFERENCES sync_pairs(pair_id),
    revision INTEGER NOT NULL,
    payload TEXT NOT NULL
) STRICT;
CREATE INDEX sync_deliveries_pair ON sync_deliveries(pair_id);
CREATE TABLE sync_decisions (
    subject TEXT NOT NULL,
    revision INTEGER NOT NULL,
    kind TEXT NOT NULL,
    choice TEXT NOT NULL,
    decided_at REAL NOT NULL,
    channel TEXT NOT NULL CHECK (channel = 'panel'),
    project_scope TEXT,
    PRIMARY KEY(subject, revision)
) STRICT;
CREATE TABLE sync_receipts (
    evidence_id TEXT PRIMARY KEY,
    delivery_id TEXT NOT NULL REFERENCES sync_deliveries(delivery_id),
    pair_id TEXT NOT NULL REFERENCES sync_pairs(pair_id),
    payload TEXT NOT NULL
) STRICT;
