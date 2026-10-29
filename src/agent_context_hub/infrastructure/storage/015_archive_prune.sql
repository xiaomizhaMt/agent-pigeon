CREATE TABLE archive_prune_batches (
    batch_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('marked', 'done')),
    evidence TEXT NOT NULL
) STRICT;
CREATE TABLE archive_pruned_snapshots (
    snapshot_id TEXT PRIMARY KEY REFERENCES archive_snapshots(snapshot_id),
    batch_id TEXT NOT NULL REFERENCES archive_prune_batches(batch_id)
) STRICT;
