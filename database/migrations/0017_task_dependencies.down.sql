DROP TABLE IF EXISTS task_dependencies;
DELETE FROM tasks WHERE schedule_type = 'dependent';
UPDATE tasks SET status = 'paused' WHERE status = 'waiting';
ALTER TABLE tasks DROP COLUMN IF EXISTS last_triggered_at;
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_status_check;
ALTER TABLE tasks
    ADD CONSTRAINT tasks_status_check
    CHECK (status IN ('pending', 'scheduled', 'running', 'completed', 'failed', 'cancelled', 'paused'));
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS cron_required_for_recurring;
ALTER TABLE tasks
    ADD CONSTRAINT cron_required_for_recurring CHECK (
        (schedule_type = 'one-time' AND cron_expression IS NULL) OR
        (schedule_type = 'recurring' AND cron_expression IS NOT NULL)
    );
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_schedule_type_check;
ALTER TABLE tasks
    ADD CONSTRAINT tasks_schedule_type_check
    CHECK (schedule_type IN ('one-time', 'recurring'));
