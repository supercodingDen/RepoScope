ALTER TABLE reposcope.embedding_reservations
    ADD COLUMN run_id uuid REFERENCES reposcope.agent_runs(run_id);

CREATE INDEX embedding_reservations_run ON reposcope.embedding_reservations(run_id)
    WHERE run_id IS NOT NULL;
