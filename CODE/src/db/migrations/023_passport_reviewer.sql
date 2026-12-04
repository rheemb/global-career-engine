-- GCE-005 browser review: bind transient previews and receipts to the verified
-- proxy principal. These columns are audit metadata, not fact authority.
ALTER TABLE passport_import_previews ADD COLUMN created_by TEXT NOT NULL DEFAULT '';
ALTER TABLE passport_import_receipts ADD COLUMN imported_by TEXT NOT NULL DEFAULT '';