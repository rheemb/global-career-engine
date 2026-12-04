-- Phase 8 migration 003: Telegram inbox, poller cursor/lease, preferences,
-- pending URL intake, and persisted message delivery references.
--
-- Design notes (see target.md sections 3, 6 and the Phase 8 prompt):
--   * ``telegram_inbox`` is written BEFORE any update is handled. ``update_id``
--     is the primary key, so a redelivered update (restart/duplicate) is a
--     no-op and cannot resolve or execute twice.
--   * ``telegram_cursors`` holds the next getUpdates offset plus a single-poller
--     lease. The offset only advances after an update is durably recorded and
--     handled; the lease prevents competing pollers from owning the offset.
--   * ``telegram_preferences`` stores the explicit US/EU template-region choice
--     per chat/user. No silent default is applied.
--   * ``telegram_pending_url`` holds a ``/url`` whose region is not yet chosen,
--     so the workflow can start once the user selects US/EU.
--   * ``telegram_messages`` persists the sent message id and delivery status for
--     each approval, enabling durable delivery retries.
--
-- This migration is additive. It does not modify 001/002.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS telegram_inbox (
    update_id    INTEGER PRIMARY KEY,
    chat_id      TEXT NOT NULL DEFAULT '',
    user_id      TEXT NOT NULL DEFAULT '',
    update_type  TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    status       TEXT NOT NULL DEFAULT 'received',
    error        TEXT NOT NULL DEFAULT '',
    received_at  TEXT NOT NULL,
    processed_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS telegram_cursors (
    bot_key          TEXT PRIMARY KEY,
    next_offset      INTEGER NOT NULL DEFAULT 0,
    lease_owner      TEXT NOT NULL DEFAULT '',
    lease_expires_at TEXT NOT NULL DEFAULT '',
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS telegram_preferences (
    chat_id        TEXT NOT NULL,
    user_id        TEXT NOT NULL,
    target_country TEXT NOT NULL DEFAULT '',
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS telegram_pending_url (
    chat_id    TEXT NOT NULL,
    user_id    TEXT NOT NULL,
    url        TEXT NOT NULL,
    update_id  TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS telegram_messages (
    message_key TEXT PRIMARY KEY,
    chat_id     TEXT NOT NULL DEFAULT '',
    message_id  TEXT NOT NULL DEFAULT '',
    approval_id TEXT NOT NULL DEFAULT '',
    action      TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'pending',
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT NOT NULL DEFAULT '',
    sent_at     TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tg_inbox_status ON telegram_inbox(status, received_at);
CREATE INDEX IF NOT EXISTS idx_tg_messages_approval ON telegram_messages(approval_id);
CREATE INDEX IF NOT EXISTS idx_tg_pending_url ON telegram_pending_url(created_at);
