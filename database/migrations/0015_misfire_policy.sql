-- 0015_misfire_policy.sql
--
-- What a recurring task does with slots that passed while it could not run
-- (an outage, or a run longer than the period):
--   skip      the next future slot; missed slots never run (previous behavior)
--   run_once  the most recent missed slot runs now, then the schedule resumes
--   catch_up  missed slots run oldest first, at most misfire_catch_up_limit

ALTER TABLE tasks
    ADD COLUMN IF NOT EXISTS misfire_policy TEXT NOT NULL DEFAULT 'skip';
ALTER TABLE tasks
    ADD COLUMN IF NOT EXISTS misfire_catch_up_limit INTEGER NOT NULL DEFAULT 10;

ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_misfire_policy_valid;
ALTER TABLE tasks
    ADD CONSTRAINT tasks_misfire_policy_valid
    CHECK (misfire_policy IN ('skip', 'run_once', 'catch_up'));

ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_misfire_catch_up_limit_range;
ALTER TABLE tasks
    ADD CONSTRAINT tasks_misfire_catch_up_limit_range
    CHECK (misfire_catch_up_limit BETWEEN 1 AND 100);
