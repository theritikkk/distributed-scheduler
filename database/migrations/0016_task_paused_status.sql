-- 0016_task_paused_status.sql
--
-- A paused task keeps its definition and history but gets no new runs. Pausing
-- cancels its pending wakeup timers; an execution already in progress finishes.
-- Resuming plans the next run from the time of the resume.

ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_status_check;
ALTER TABLE tasks
    ADD CONSTRAINT tasks_status_check
    CHECK (status IN ('pending', 'scheduled', 'running', 'completed', 'failed', 'cancelled', 'paused'));
