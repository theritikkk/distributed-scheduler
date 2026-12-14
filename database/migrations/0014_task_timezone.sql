-- 0014_task_timezone.sql
--
-- Per-task IANA time zone for cron schedules. Cron fields are matched against
-- the task's local wall clock; existing tasks keep UTC. DST policy (the same in
-- the API and the coordinator): a wall time skipped by a spring-forward change
-- runs that many minutes later (02:30 becomes 03:30), and a wall time repeated
-- by a fall-back change runs once, at its first occurrence.

ALTER TABLE tasks
    ADD COLUMN IF NOT EXISTS timezone TEXT NOT NULL DEFAULT 'UTC';

ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_timezone_format;
ALTER TABLE tasks
    ADD CONSTRAINT tasks_timezone_format
    CHECK (timezone ~ '^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*$' AND length(timezone) <= 64);
