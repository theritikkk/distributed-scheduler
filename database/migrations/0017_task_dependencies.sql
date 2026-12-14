-- 0017_task_dependencies.sql
--
-- A "dependent" task has no schedule of its own. It waits until every task it
-- depends on has completed successfully since its last trigger, then runs once
-- (status waiting -> scheduled). The coordinator checks this in the same
-- transaction that records an upstream success, so a trigger and its outbox
-- event commit together.

ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_schedule_type_check;
ALTER TABLE tasks
    ADD CONSTRAINT tasks_schedule_type_check
    CHECK (schedule_type IN ('one-time', 'recurring', 'dependent'));

ALTER TABLE tasks DROP CONSTRAINT IF EXISTS cron_required_for_recurring;
ALTER TABLE tasks
    ADD CONSTRAINT cron_required_for_recurring CHECK (
        (schedule_type IN ('one-time', 'dependent') AND cron_expression IS NULL) OR
        (schedule_type = 'recurring' AND cron_expression IS NOT NULL)
    );

ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_status_check;
ALTER TABLE tasks
    ADD CONSTRAINT tasks_status_check
    CHECK (status IN ('pending', 'scheduled', 'running', 'completed', 'failed',
                      'cancelled', 'paused', 'waiting'));

ALTER TABLE tasks ADD COLUMN IF NOT EXISTS last_triggered_at TIMESTAMPTZ;

-- Deleting either task removes the edge. The API refuses (409) to delete a task
-- that others still depend on; the cascade keeps user deletion working.
CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id            UUID NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on_task_id UUID NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (task_id, depends_on_task_id),
    CONSTRAINT task_dependencies_not_self CHECK (task_id <> depends_on_task_id)
);

CREATE INDEX IF NOT EXISTS idx_task_dependencies_upstream
    ON task_dependencies (depends_on_task_id);
