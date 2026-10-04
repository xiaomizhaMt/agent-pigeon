CREATE TABLE runtime_probes (
    probe_id TEXT PRIMARY KEY,
    pair_id TEXT NOT NULL REFERENCES sync_pairs(pair_id),
    purpose TEXT NOT NULL,
    source_key TEXT NOT NULL,
    revision INTEGER NOT NULL,
    payload TEXT NOT NULL
) STRICT;
CREATE INDEX runtime_probes_scope ON runtime_probes(pair_id, purpose);
CREATE INDEX runtime_probes_source ON runtime_probes(source_key);
