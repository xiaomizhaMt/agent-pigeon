DROP INDEX IF EXISTS messaging_one_pending_receiver;
CREATE TABLE messaging_chains (
    chain_id TEXT PRIMARY KEY,
    root_session TEXT NOT NULL,
    root_turn TEXT NOT NULL,
    dispatch_limit INTEGER NOT NULL CHECK(dispatch_limit >= 12),
    reserved INTEGER NOT NULL DEFAULT 0 CHECK(reserved >= 0),
    used INTEGER NOT NULL DEFAULT 0 CHECK(used >= 0),
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE messaging_tasks_v2 (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE,
    sender_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    receiver_id TEXT NOT NULL,
    chain_id TEXT REFERENCES messaging_chains(chain_id),
    revision INTEGER NOT NULL,
    state TEXT NOT NULL,
    permit_id TEXT UNIQUE,
    payload TEXT NOT NULL,
    UNIQUE(sender_id,request_key)
);
CREATE INDEX messaging_receiver_fifo ON messaging_tasks_v2(receiver_id,sequence);
CREATE INDEX messaging_v2_state ON messaging_tasks_v2(state,sequence);
CREATE TABLE messaging_chain_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    chain_id TEXT NOT NULL,
    request_id TEXT,
    kind TEXT NOT NULL,
    amount INTEGER NOT NULL,
    UNIQUE(request_id,kind)
);
CREATE TABLE messaging_reply_groups (
    reply_group_id TEXT PRIMARY KEY,
    receiver_id TEXT NOT NULL,
    native_round TEXT NOT NULL,
    reply_sha256 TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE messaging_reply_members (
    request_id TEXT PRIMARY KEY REFERENCES messaging_tasks_v2(request_id),
    reply_group_id TEXT NOT NULL REFERENCES messaging_reply_groups(reply_group_id)
);
CREATE TABLE messaging_notifications (
    notification_id TEXT PRIMARY KEY,
    reply_group_id TEXT NOT NULL REFERENCES messaging_reply_groups(reply_group_id),
    recipient_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    state TEXT NOT NULL,
    permit_id TEXT UNIQUE,
    payload TEXT NOT NULL,
    UNIQUE(reply_group_id,recipient_id)
);
CREATE TABLE messaging_receiver_runtime (
    session_id TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    expires_at REAL NOT NULL,
    lease_hash TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE messaging_context_snapshots (
    snapshot_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    project_key TEXT NOT NULL,
    native_generation TEXT NOT NULL,
    PRIMARY KEY(snapshot_id,session_id)
);
CREATE TABLE messaging_wake_attempts (
    session_id TEXT PRIMARY KEY,
    native_generation TEXT NOT NULL,
    started_at REAL NOT NULL,
    state TEXT NOT NULL
);
