CREATE TABLE read_copies (
    pair_id TEXT NOT NULL REFERENCES sync_pairs(pair_id),
    result_origin TEXT NOT NULL,
    control_id TEXT NOT NULL REFERENCES bridge_controls(control_id),
    payload TEXT NOT NULL,
    PRIMARY KEY(pair_id, result_origin)
) STRICT;
