BEGIN;

ALTER TABLE aios.character_notebook_entry
  ADD COLUMN reminder_trigger_id uuid,
  DROP CONSTRAINT character_notebook_entry_check,
  ADD CONSTRAINT character_notebook_entry_author_source_check CHECK (
    (author_kind='character' AND work_request_id IS NULL
      AND num_nonnulls(source_node_id, reminder_trigger_id)=1)
    OR (author_kind='worker' AND work_request_id IS NOT NULL
      AND source_node_id IS NULL AND reminder_trigger_id IS NULL)
  );

ALTER TABLE aios.character_temporal_trigger
  ADD COLUMN reflection_calls integer NOT NULL DEFAULT 0 CHECK (reflection_calls BETWEEN 0 AND 3);

CREATE TABLE aios.character_reflection_budget (
  instance_id uuid PRIMARY KEY REFERENCES aios.character_instance(instance_id) ON DELETE CASCADE,
  utc_day date NOT NULL,
  calls integer NOT NULL CHECK (calls > 0)
);

COMMIT;
