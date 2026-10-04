CREATE TABLE bridge_controls (
    control_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL
) STRICT;
CREATE TABLE native_recoveries (
    recovery_id TEXT PRIMARY KEY,
    pair_id TEXT NOT NULL REFERENCES sync_pairs(pair_id),
    revision INTEGER NOT NULL,
    payload TEXT NOT NULL
) STRICT;
CREATE INDEX native_recoveries_pair ON native_recoveries(pair_id);
CREATE TABLE origin_aliases (
    pair_id TEXT NOT NULL REFERENCES sync_pairs(pair_id),
    source_key TEXT NOT NULL,
    source_generation TEXT NOT NULL,
    origin TEXT NOT NULL,
    canonical TEXT NOT NULL,
    recovery_id TEXT NOT NULL REFERENCES native_recoveries(recovery_id),
    PRIMARY KEY(pair_id, source_key, source_generation, origin)
) STRICT;
