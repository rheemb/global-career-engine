-- GCE-014 versioned additive rich profile columns. SQLite does not support
-- ADD COLUMN IF NOT EXISTS, and earlier installations may already have these
-- columns from WorkflowStore.initialize(). The migration runner applies only
-- missing columns under the same write transaction as this version marker.
SELECT 1;
