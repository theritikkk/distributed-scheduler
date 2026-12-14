ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_misfire_catch_up_limit_range;
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_misfire_policy_valid;
ALTER TABLE tasks DROP COLUMN IF EXISTS misfire_catch_up_limit;
ALTER TABLE tasks DROP COLUMN IF EXISTS misfire_policy;
