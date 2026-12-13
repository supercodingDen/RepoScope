-- A new JetStream volume cannot supply messages that were already published.
SELECT NOT EXISTS (
    SELECT 1 FROM reposcope.jobs WHERE status IN ('queued', 'running')
) AND NOT EXISTS (
    SELECT 1 FROM reposcope.agent_runs WHERE status IN ('queued', 'running')
);
