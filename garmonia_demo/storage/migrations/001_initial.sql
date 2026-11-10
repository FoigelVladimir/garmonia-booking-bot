CREATE TABLE IF NOT EXISTS catalog_versions (
    schema_version INTEGER NOT NULL,
    price_version INTEGER NOT NULL,
    document TEXT NOT NULL CHECK(json_valid(document)),
    PRIMARY KEY(schema_version, price_version)
) STRICT;

CREATE TABLE IF NOT EXISTS quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    current_revision INTEGER,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    FOREIGN KEY(id, current_revision) REFERENCES quote_revisions(quote_id, revision)
        DEFERRABLE INITIALLY DEFERRED
) STRICT;
CREATE INDEX IF NOT EXISTS quote_owner ON quotes(owner_id, chat_id, id);
CREATE INDEX IF NOT EXISTS quote_expiry ON quotes(expires_at);

CREATE TABLE IF NOT EXISTS quote_revisions (
    quote_id INTEGER NOT NULL REFERENCES quotes(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL CHECK(revision > 0),
    schema_version INTEGER NOT NULL,
    price_version INTEGER NOT NULL,
    selection TEXT NOT NULL CHECK(json_valid(selection)),
    breakdown TEXT NOT NULL CHECK(json_valid(breakdown)),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY(quote_id, revision),
    FOREIGN KEY(schema_version, price_version) REFERENCES catalog_versions
) STRICT;

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    quote_id INTEGER NOT NULL REFERENCES quotes(id) ON DELETE CASCADE,
    chat_id INTEGER NOT NULL,
    message_id INTEGER,
    observed_revision INTEGER,
    selection TEXT NOT NULL CHECK(json_valid(selection)),
    UNIQUE(chat_id, message_id),
    FOREIGN KEY(quote_id, observed_revision) REFERENCES quote_revisions
) STRICT;

CREATE TABLE IF NOT EXISTS operations (
    token TEXT NOT NULL REFERENCES sessions(token) ON DELETE CASCADE,
    action TEXT NOT NULL,
    result TEXT NOT NULL CHECK(json_valid(result)),
    PRIMARY KEY(token, action)
) STRICT;

CREATE TABLE IF NOT EXISTS poll_checkpoint (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    epoch INTEGER NOT NULL DEFAULT 0,
    next_offset INTEGER,
    last_received INTEGER
) STRICT;
INSERT OR IGNORE INTO poll_checkpoint(id) VALUES (1);

CREATE TABLE IF NOT EXISTS processed_updates (
    epoch INTEGER NOT NULL,
    update_id INTEGER NOT NULL,
    received_at INTEGER NOT NULL,
    callback_id TEXT,
    callback_text TEXT NOT NULL,
    checkpointed INTEGER NOT NULL DEFAULT 0 CHECK(checkpointed IN (0, 1)),
    PRIMARY KEY(epoch, update_id)
) STRICT;

CREATE TABLE IF NOT EXISTS delivery_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    epoch INTEGER NOT NULL,
    update_id INTEGER NOT NULL,
    quote_id INTEGER REFERENCES quotes(id) ON DELETE CASCADE,
    session_token TEXT REFERENCES sessions(token) ON DELETE CASCADE,
    method TEXT NOT NULL,
    payload TEXT NOT NULL CHECK(json_valid(payload)),
    status TEXT NOT NULL DEFAULT 'ready'
        CHECK(status IN ('ready','in_flight','sent','failed','delivery_uncertain')),
    lease_until INTEGER,
    released INTEGER NOT NULL DEFAULT 0 CHECK(released IN (0, 1))
) STRICT;
CREATE INDEX IF NOT EXISTS delivery_ready ON delivery_jobs(status, released, id);

CREATE TABLE IF NOT EXISTS widget_sessions (
    token TEXT PRIMARY KEY REFERENCES sessions(token) ON DELETE CASCADE,
    state_revision INTEGER NOT NULL DEFAULT 0,
    schema_version INTEGER NOT NULL,
    price_version INTEGER NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS widget_operations (
    token TEXT NOT NULL REFERENCES widget_sessions(token) ON DELETE CASCADE,
    nonce TEXT NOT NULL,
    request TEXT NOT NULL,
    answer TEXT NOT NULL,
    PRIMARY KEY(token, nonce)
) STRICT;

CREATE TABLE IF NOT EXISTS widget_price_offers (
    token TEXT PRIMARY KEY REFERENCES widget_sessions(token) ON DELETE CASCADE,
    state_revision INTEGER NOT NULL,
    quote_revision INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    breakdown TEXT NOT NULL CHECK(json_valid(breakdown))
) STRICT;

CREATE TABLE IF NOT EXISTS inquiries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quote_id INTEGER NOT NULL,
    quote_revision INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('priced','manual')),
    attempt_no INTEGER NOT NULL CHECK(attempt_no > 0),
    status TEXT NOT NULL CHECK(status IN ('queued','delivered','in_review','needs_details',
        'proposal_ready','declined','cancelled','superseded')),
    version INTEGER NOT NULL DEFAULT 1,
    assigned_admin_id INTEGER,
    snapshot TEXT NOT NULL CHECK(json_valid(snapshot)),
    FOREIGN KEY(quote_id, quote_revision) REFERENCES quote_revisions ON DELETE CASCADE,
    UNIQUE(quote_id, quote_revision, kind, attempt_no)
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS one_active_inquiry ON inquiries(quote_id)
    WHERE status IN ('queued','delivered','in_review','needs_details','proposal_ready');

CREATE TABLE IF NOT EXISTS inquiry_events (
    inquiry_id INTEGER NOT NULL REFERENCES inquiries(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    action TEXT NOT NULL,
    actor_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    details TEXT NOT NULL,
    PRIMARY KEY(inquiry_id, version)
) STRICT;

CREATE TABLE IF NOT EXISTS inquiry_cards (
    inquiry_id INTEGER PRIMARY KEY REFERENCES inquiries(id) ON DELETE CASCADE,
    job_id INTEGER NOT NULL UNIQUE REFERENCES delivery_jobs(id) ON DELETE CASCADE,
    generation INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    due_at INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE IF NOT EXISTS inquiry_prompts (
    token TEXT PRIMARY KEY,
    job_id INTEGER NOT NULL UNIQUE REFERENCES delivery_jobs(id) ON DELETE CASCADE,
    quote_id INTEGER NOT NULL REFERENCES quotes(id) ON DELETE CASCADE,
    actor_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    data TEXT NOT NULL CHECK(json_valid(data)),
    expires_at INTEGER NOT NULL,
    result_id INTEGER REFERENCES inquiries(id) ON DELETE CASCADE
) STRICT;
