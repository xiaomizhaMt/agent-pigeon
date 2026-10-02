CREATE TABLE archive_sources (
    source_key TEXT PRIMARY KEY,
    source_json TEXT NOT NULL,
    latest_snapshot TEXT,
    last_checked REAL,
    last_error TEXT
) STRICT;
CREATE TABLE archive_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    source_key TEXT NOT NULL REFERENCES archive_sources(source_key),
    manifest_sha256 TEXT NOT NULL,
    manifest_size INTEGER NOT NULL CHECK (manifest_size >= 0),
    captured_at REAL NOT NULL,
    complete_end INTEGER NOT NULL CHECK (complete_end >= 0)
) STRICT;
CREATE INDEX archive_snapshots_source ON archive_snapshots(source_key);
CREATE TABLE archive_index (
    snapshot_id TEXT PRIMARY KEY REFERENCES archive_snapshots(snapshot_id),
    projection BLOB NOT NULL
) STRICT;
