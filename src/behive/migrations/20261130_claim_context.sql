-- I-CLAIMCTX: short source-grounded context stored next to a verbatim claim quote.
-- Keys: subject, document, jurisdiction, period (string values). NULL for existing rows and for claims
-- without context. Idempotent; applied by hand at deploy (BeHive never runs DDL on PostgreSQL itself).
ALTER TABLE hive_claims ADD COLUMN IF NOT EXISTS claim_context jsonb;
