CREATE TABLE hook_observations (
    observation_id TEXT PRIMARY KEY,
    endpoint TEXT NOT NULL,
    native_id TEXT NOT NULL,
    desktop_id TEXT,
    payload TEXT NOT NULL
) STRICT;
CREATE INDEX hook_observations_native ON hook_observations(endpoint, native_id);
CREATE INDEX hook_observations_desktop ON hook_observations(endpoint, desktop_id);
CREATE TABLE hook_authorizations (
    authorization_id TEXT PRIMARY KEY,
    pair_id TEXT NOT NULL REFERENCES sync_pairs(pair_id),
    payload TEXT NOT NULL
) STRICT;
