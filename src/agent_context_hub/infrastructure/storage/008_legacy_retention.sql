CREATE TABLE legacy_guard_associations (
    pair_id TEXT PRIMARY KEY REFERENCES sync_pairs(pair_id),
    revision INTEGER NOT NULL,
    payload TEXT NOT NULL
) STRICT;
CREATE TABLE hook_observation_tombstones (
    observation_id TEXT PRIMARY KEY,
    observed_at REAL NOT NULL,
    instance_id TEXT NOT NULL
) STRICT;
ALTER TABLE hook_observations ADD COLUMN observed_at REAL;
ALTER TABLE hook_observations ADD COLUMN instance_id TEXT;
CREATE INDEX hook_observations_retention ON hook_observations(observed_at);
ALTER TABLE hook_authorizations ADD COLUMN expires_at REAL;
ALTER TABLE hook_authorizations ADD COLUMN observation_id TEXT;
CREATE INDEX hook_authorizations_retention ON hook_authorizations(expires_at);
CREATE INDEX hook_authorizations_observation ON hook_authorizations(observation_id, expires_at);
ALTER TABLE native_recoveries ADD COLUMN observation_id TEXT;
ALTER TABLE native_recoveries ADD COLUMN expires_at REAL;
ALTER TABLE native_recoveries ADD COLUMN state TEXT;
CREATE INDEX native_recoveries_observation ON native_recoveries(observation_id, state, expires_at);
CREATE TABLE retention_runs (
    kind TEXT PRIMARY KEY,
    last_seen REAL NOT NULL,
    last_cleaned REAL NOT NULL
) STRICT;
