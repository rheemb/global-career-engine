-- Phase 5 migration 010: Telegram message correlation for Needs-Input Q&A.
--
-- The Phase 8 ``telegram_messages`` table only correlated approval messages.
-- Phase 5 adds question cards (both constrained inline-button answers and
-- free-text replies) that must resolve the exact pending application question,
-- never a "latest pending question" guess. These columns are additive:
--
--   * ``question_id`` ties a delivered message to the durable
--     ``application_questions`` row so a reply resolves the right question even
--     when several workflows are waiting for input concurrently;
--   * ``kind`` distinguishes approval / question / final_review / progress
--     messages for delivery dispatch and message updates;
--   * ``payload_json`` stores the minimal non-sensitive context needed to render
--     or reconcile a delivery (never candidate secrets).
--
-- This migration is additive. It does not modify 001-009.

PRAGMA foreign_keys = ON;

ALTER TABLE telegram_messages ADD COLUMN question_id TEXT NOT NULL DEFAULT '';
ALTER TABLE telegram_messages ADD COLUMN kind TEXT NOT NULL DEFAULT 'approval';
ALTER TABLE telegram_messages ADD COLUMN payload_json TEXT NOT NULL DEFAULT '{}';

CREATE INDEX IF NOT EXISTS idx_tg_messages_question ON telegram_messages(question_id);
