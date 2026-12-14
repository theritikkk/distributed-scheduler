UPDATE tasks SET status = 'cancelled' WHERE status = 'paused';
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_status_check;
ALTER TABLE tasks
    ADD CONSTRAINT tasks_status_check
    CHECK (status IN ('pending', 'scheduled', 'running', 'completed', 'failed', 'cancelled'));
