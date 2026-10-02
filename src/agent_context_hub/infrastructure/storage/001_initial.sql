CREATE TABLE hub_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    store_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 0)
) STRICT;
CREATE TABLE review_requests (
    request_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    state TEXT NOT NULL CHECK (state IN ('pending', 'decided')),
    payload TEXT NOT NULL
) STRICT;
CREATE TABLE user_decisions (
    request_id TEXT PRIMARY KEY REFERENCES review_requests(request_id),
    displayed_revision INTEGER NOT NULL,
    choice TEXT NOT NULL CHECK (choice IN ('confirm', 'dismiss')),
    decided_at REAL NOT NULL,
    channel TEXT NOT NULL CHECK (channel = 'panel')
) STRICT;
