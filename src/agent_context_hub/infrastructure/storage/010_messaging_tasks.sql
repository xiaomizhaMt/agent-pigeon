CREATE TABLE messaging_tasks (
    request_id TEXT PRIMARY KEY,
    sender_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    receiver_id TEXT NOT NULL,
    binding_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    holds_slot INTEGER NOT NULL CHECK (holds_slot IN (0,1)),
    state TEXT NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE(sender_id, request_key)
);
CREATE UNIQUE INDEX messaging_one_pending_receiver ON messaging_tasks(receiver_id) WHERE holds_slot=1;
CREATE INDEX messaging_pending ON messaging_tasks(holds_slot, state);
CREATE TABLE messaging_rounds (
    sender_id TEXT NOT NULL,
    receiver_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    claimed INTEGER NOT NULL CHECK (claimed BETWEEN 0 AND 3),
    PRIMARY KEY(sender_id, receiver_id, turn_id)
);
