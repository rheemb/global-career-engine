-- PARITY-05: Source selection per saved search.
-- 'all' preserves existing behaviour byte-for-byte; the column only selects a
-- read-time subset of sightings. No provider, run or import state is touched.
ALTER TABLE discovery_profiles ADD COLUMN source_filter TEXT NOT NULL DEFAULT 'all';
