-- Shared number counter used by create_document_number().
BEGIN;
CREATE TABLE IF NOT EXISTS rhv.document_number_counter (
  prefix text PRIMARY KEY,
  last_value bigint NOT NULL CHECK (last_value >= 0)
);
COMMIT;
