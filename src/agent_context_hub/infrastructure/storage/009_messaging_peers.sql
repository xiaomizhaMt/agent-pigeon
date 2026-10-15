CREATE TABLE messaging_members (
    member_id TEXT PRIMARY KEY,
    actor_key TEXT NOT NULL UNIQUE,
    revision INTEGER NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE messaging_bindings (
    binding_id TEXT PRIMARY KEY,
    codex_thread_id TEXT NOT NULL,
    claude_desktop_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE (codex_thread_id, claude_desktop_id)
);
