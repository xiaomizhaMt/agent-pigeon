ALTER TABLE archive_sources ADD COLUMN capture_mode TEXT NOT NULL DEFAULT 'continuous'
    CHECK (capture_mode IN ('continuous', 'on_demand'));
CREATE TABLE archive_capture_migration (
    source_key TEXT PRIMARY KEY REFERENCES archive_sources(source_key),
    capture_mode TEXT NOT NULL CHECK (capture_mode IN ('continuous', 'on_demand')),
    evidence TEXT NOT NULL
) STRICT;
