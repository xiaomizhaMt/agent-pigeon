ALTER TABLE messaging_chains ADD COLUMN budget_epoch INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messaging_chains ADD COLUMN epoch_used_base INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messaging_chains ADD COLUMN last_reset TEXT;
CREATE TABLE messaging_chain_members (
    chain_id TEXT NOT NULL REFERENCES messaging_chains(chain_id),
    session_id TEXT NOT NULL,
    generation TEXT NOT NULL,
    joined_offset INTEGER NOT NULL,
    session_json TEXT NOT NULL,
    PRIMARY KEY(chain_id,session_id,generation)
);
CREATE TABLE messaging_human_cursors (
    session_id TEXT NOT NULL,
    generation TEXT NOT NULL,
    session_json TEXT NOT NULL,
    cursor_json TEXT NOT NULL,
    error TEXT,
    PRIMARY KEY(session_id,generation)
);
CREATE TABLE messaging_human_events (
    session_id TEXT NOT NULL,
    generation TEXT NOT NULL,
    message_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    start INTEGER NOT NULL,
    end INTEGER NOT NULL,
    record_hash TEXT NOT NULL,
    source_timestamp TEXT,
    observed_at REAL NOT NULL,
    PRIMARY KEY(session_id,generation,message_id)
);
CREATE TABLE messaging_budget_grants (
    chain_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    event_key TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY(chain_id,epoch),
    UNIQUE(chain_id,event_key)
);
CREATE TABLE messaging_budget_events_v2 (
    chain_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    amount INTEGER NOT NULL,
    UNIQUE(chain_id,epoch,request_id,kind)
);
INSERT INTO messaging_budget_events_v2(chain_id,epoch,request_id,kind,amount)
SELECT chain_id,0,request_id,kind,amount FROM messaging_chain_events WHERE request_id IS NOT NULL;
INSERT OR IGNORE INTO messaging_chain_members
SELECT chain_id,json_extract(payload,'$.sender.session_id'),
json_extract(payload,'$.sender.generation'),-1,json_extract(payload,'$.sender')
FROM messaging_tasks_v2 WHERE chain_id IS NOT NULL;
INSERT OR IGNORE INTO messaging_chain_members
SELECT chain_id,json_extract(payload,'$.receiver.session_id'),
json_extract(payload,'$.receiver.generation'),-1,json_extract(payload,'$.receiver')
FROM messaging_tasks_v2 WHERE chain_id IS NOT NULL;
