import { randomUUID } from 'node:crypto';
import { Response, NextFunction, Router } from 'express';
import type { PoolClient } from 'pg';
import { body, param, query, validationResult } from 'express-validator';
import { pool } from '../db';
import { config } from '../config';
import { hashRequestBody, normalizeIdempotencyKey } from '../idempotency';
import {
  getCachedIdempotentResponse,
  setCachedIdempotentResponse,
} from '../idempotencyCache';
import {
  enqueueOutbox,
  taskCancelledEvent,
  taskPausedEvent,
  taskScheduledEvent,
} from '../outbox';
import {
  getCachedExecutions,
  getCachedTask,
  getTaskCacheVersion,
  invalidateTaskCache,
  setCachedExecutions,
  setCachedTask,
} from '../taskCache';
import { AppError } from '../middleware/errorHandler';
import { CommandPayloadError, validateCommandPayload } from '../commandPayload';
import { authenticate, AuthRequest } from '../middleware/auth';
import { publishScheduleWakeup } from '../queue';
import { admissionMiddleware } from '../rate-limit/admission';
import { taskCreationRateLimit } from '../rate-limit';
import {
  TimeZoneError,
  computeDispatchAt,
  cronPeriodSeconds,
  isValidCronExpression,
  normalizeTimeZone,
  parseCronNext,
} from '../scheduling';

export const tasksRouter = Router();
tasksRouter.use( authenticate );

const scheduleTypes = [ 'one-time', 'recurring', 'dependent' ];
const MAX_DEPENDENCIES = 20;
const jitterPolicies = [ 'none', 'stable' ];
const misfirePolicies = [ 'skip', 'run_once', 'catch_up' ];

const TASK_COLUMNS = [
  'id',
  'user_id',
  'task_name',
  'command_payload',
  'schedule_type',
  'cron_expression',
  'next_execution_time',
  'dispatch_at',
  'jitter_seconds',
  'jitter_policy',
  'timezone',
  'misfire_policy',
  'misfire_catch_up_limit',
  'last_triggered_at',
  'status',
  'created_at',
  'updated_at',
  // text[] so node-postgres returns a plain array of ids.
  `ARRAY(
     SELECT d.depends_on_task_id::text FROM task_dependencies d
     WHERE d.task_id = tasks.id ORDER BY d.depends_on_task_id
   ) AS depends_on`,
].join( ', ' );

function runValidation( req: AuthRequest, res: Response, next: NextFunction ) {
  
  const errors = validationResult( req );

  if( !errors.isEmpty() ) {

    return next( 
      new AppError( 
        400, 
        errors.array().map(
          (e) => e.msg
        ).join('; ')
      )
    );

  }

  next();

}

function resolveJitter(
  requested: unknown,
  policy: unknown,
  scheduleType: string,
): { jitterSeconds: number; jitterPolicy: 'none' | 'stable' } {
  const fallback = scheduleType === 'recurring' ? config.defaultRecurringJitterSec : 0;
  const rawSeconds = requested === undefined ? fallback : Number( requested );

  if( !Number.isInteger( rawSeconds ) || rawSeconds < 0 || rawSeconds > config.maxJitterSec ) {
    throw new AppError(
      400,
      `jitter_seconds must be an integer between 0 and ${config.maxJitterSec}`
    );
  }

  const jitterPolicy = ( policy ?? 'stable' ) as 'none' | 'stable';
  if( !jitterPolicies.includes( jitterPolicy ) ) {
    throw new AppError( 400, 'jitter_policy must be none or stable' );
  }

  return {
    jitterPolicy,
    jitterSeconds: jitterPolicy === 'none' ? 0 : rawSeconds,
  };
}

function resolveTimeZone( requested: unknown ): string {
  if( requested === undefined || requested === null ) {
    return 'UTC';
  }
  try {
    return normalizeTimeZone( String( requested ) );
  }
  catch( e ) {
    if( e instanceof TimeZoneError ) {
      throw new AppError( 400, e.message );
    }
    throw e;
  }
}

function scheduleBase(
  taskId: string,
  scheduleType: string,
  cronExpression: string | null | undefined,
  nextExecutionTime: string | Date | null | undefined,
  jitterSeconds: number,
  jitterPolicy: 'none' | 'stable',
  timeZone = 'UTC',
): {
  nextExecutionTime: Date;
  dispatchAt: Date;
  jitterSeconds: number;
  jitterPolicy: 'none' | 'stable';
  periodSeconds: number | undefined;
} {
  let base: Date;
  let periodSeconds: number | undefined;

  if( scheduleType === 'dependent' ) {
    // No schedule of its own: the time is a placeholder until a trigger sets it.
    const now = new Date();
    return {
      nextExecutionTime: now,
      dispatchAt: now,
      jitterSeconds: 0,
      jitterPolicy,
      periodSeconds: undefined,
    };
  }

  if( scheduleType === 'recurring' ) {
    if( !cronExpression ) {
      throw new AppError( 400, 'cron_expression required for recurring tasks' );
    }
    if( !isValidCronExpression( cronExpression ) ) {
      throw new AppError( 400, 'cron_expression must be a valid 5-field cron expression' );
    }

    base = parseCronNext( cronExpression, new Date(), timeZone );
    periodSeconds = cronPeriodSeconds( cronExpression, base, timeZone );
  }
  else {
    if( !nextExecutionTime ) {
      throw new AppError(
        400,
        'next_execution_time required for one-time tasks'
      );
    }

    base =
      nextExecutionTime instanceof Date
        ? new Date( nextExecutionTime.getTime() )
        : new Date( nextExecutionTime );

    if( Number.isNaN( base.getTime() ) ) {
      throw new AppError( 400, 'next_execution_time must be a valid ISO8601 timestamp' );
    }
  }

  const appliedJitter = config.schedulerJitterEnabled ? jitterSeconds : 0;
  const dispatchAt = computeDispatchAt(
    base,
    taskId,
    appliedJitter,
    periodSeconds,
  );

  return {
    nextExecutionTime: base,
    dispatchAt,
    jitterSeconds,
    jitterPolicy,
    periodSeconds,
  };
}

function ensureCommandPayload( payload: unknown ) {
  try {
    validateCommandPayload( payload );
  }
  catch( e ) {
    if( e instanceof CommandPayloadError ) {
      throw new AppError( 400, e.message );
    }
    throw e;
  }
}

function ensureScheduleTypeConsistency(
  scheduleType: string,
  cronExpression: string | null | undefined,
) {
  if( scheduleType === 'recurring' && !cronExpression ) {
    throw new AppError( 400, 'cron_expression required for recurring tasks' );
  }

  if( scheduleType === 'one-time' && cronExpression ) {
    throw new AppError( 400, 'cron_expression must be omitted for one-time tasks' );
  }

  if( scheduleType === 'dependent' && cronExpression ) {
    throw new AppError( 400, 'cron_expression must be omitted for dependent tasks' );
  }
}

/**
 * Replace a dependent task's dependencies. Every id must be another task of
 * the same user, and the new edges must not close a cycle. A per-user advisory
 * lock serializes edits, so two concurrent updates cannot each pass the cycle
 * check and together create one.
 */
async function setDependencies(
  client: PoolClient,
  userId: string,
  taskId: string,
  dependsOn: string[],
): Promise<void> {
  const ids = [ ...new Set( dependsOn.map( ( id ) => id.toLowerCase() ) ) ];
  if( ids.includes( taskId.toLowerCase() ) ) {
    throw new AppError( 400, 'A task cannot depend on itself' );
  }
  await client.query( 'SELECT pg_advisory_xact_lock(hashtext($1))', [ `deps:${userId}` ] );

  const owned = await client.query(
    'SELECT id FROM tasks WHERE id = ANY($1::uuid[]) AND user_id = $2',
    [ ids, userId ],
  );
  if( owned.rows.length !== ids.length ) {
    throw new AppError( 400, 'depends_on contains a task that does not exist' );
  }

  const cycle = await client.query(
    `WITH RECURSIVE upstream(id) AS (
       SELECT depends_on_task_id FROM task_dependencies WHERE task_id = ANY($1::uuid[])
       UNION
       SELECT d.depends_on_task_id
       FROM task_dependencies d JOIN upstream u ON d.task_id = u.id
     )
     SELECT 1 FROM upstream WHERE id = $2 LIMIT 1`,
    [ ids, taskId ],
  );
  if( cycle.rows.length > 0 ) {
    throw new AppError( 400, 'depends_on would create a dependency cycle' );
  }

  await client.query( 'DELETE FROM task_dependencies WHERE task_id = $1', [ taskId ] );
  await client.query(
    `INSERT INTO task_dependencies (task_id, depends_on_task_id)
     SELECT $1, unnest($2::uuid[])`,
    [ taskId, ids ],
  );
}

// POST /api/v1/tasks - Create new task
tasksRouter.post(
  '/',
  [
    body('task_name').trim().isLength( { min: 1, max: 255 } ).escape(),

    body('command_payload').isObject().withMessage( 'command_payload must be an object' ),

    body('schedule_type').isIn( scheduleTypes ),

    body('cron_expression').optional({ values: 'null' }).isString().isLength( { max: 100 } ).withMessage( 'Invalid cron expression' ),

    body('next_execution_time').optional().isISO8601().withMessage( 'Valid ISO8601 next_execution_time required' ),

    body('jitter_seconds')
      .optional()
      .isInt( { min: 0, max: config.maxJitterSec } )
      .withMessage( `jitter_seconds must be an integer between 0 and ${config.maxJitterSec}` )
      .toInt(),

    body('jitter_policy').optional().isIn( jitterPolicies ),

    body('timezone').optional().isString().withMessage( 'timezone must be a string' ),

    body('misfire_policy')
      .optional()
      .isIn( misfirePolicies )
      .withMessage( 'misfire_policy must be skip, run_once or catch_up' ),

    body('misfire_catch_up_limit')
      .optional()
      .isInt( { min: 1, max: 100 } )
      .withMessage( 'misfire_catch_up_limit must be an integer between 1 and 100' )
      .toInt(),

    body('depends_on')
      .optional()
      .isArray( { min: 1, max: MAX_DEPENDENCIES } )
      .withMessage( `depends_on must be an array of 1-${MAX_DEPENDENCIES} task ids` ),

    body('depends_on.*').isUUID().withMessage( 'depends_on entries must be task ids' ),

  ],
  runValidation,
  taskCreationRateLimit,
  admissionMiddleware,
  async( req: AuthRequest, res: Response, next: NextFunction ) => {
    try {
      const userId = req.user!.userId;
      const { task_name, command_payload, schedule_type, cron_expression, next_execution_time } = req.body;

      ensureScheduleTypeConsistency( schedule_type, cron_expression );
      ensureCommandPayload( command_payload );

      const dependent = schedule_type === 'dependent';
      const dependsOn: string[] | undefined = req.body.depends_on;
      if( dependent && !dependsOn ) {
        throw new AppError( 400, 'depends_on is required for dependent tasks' );
      }
      if( !dependent && dependsOn !== undefined ) {
        throw new AppError( 400, 'depends_on is only allowed for dependent tasks' );
      }
      if( dependent && next_execution_time !== undefined ) {
        throw new AppError( 400, 'next_execution_time must be omitted for dependent tasks' );
      }

      const { jitterSeconds, jitterPolicy } = resolveJitter(
        dependent ? 0 : req.body.jitter_seconds,
        req.body.jitter_policy,
        schedule_type,
      );
      const timeZone = resolveTimeZone( req.body.timezone );

      // The ID is generated before insert so the stable jitter offset can be
      // computed from the same identity the database stores.
      const taskId = randomUUID();
      const schedule = scheduleBase(
        taskId,
        schedule_type,
        cron_expression,
        next_execution_time,
        jitterSeconds,
        jitterPolicy,
        timeZone,
      );

      let idempotencyKey: string | undefined;
      try {
        idempotencyKey = normalizeIdempotencyKey(
          req.get( 'Idempotency-Key' ),
        );
      }
      catch( e ) {
        throw new AppError( 400, ( e as Error ).message );
      }

      const useIdempotency = Boolean(
        idempotencyKey && config.idempotencyEnforce,
      );
      const requestHash = useIdempotency
        ? hashRequestBody( req.body )
        : undefined;

      // Completed idempotent responses are cached with their request hash so a
      // key reused with a different body is still rejected before PostgreSQL.
      if( useIdempotency && idempotencyKey && requestHash ) {
        const cached = await getCachedIdempotentResponse(
          userId,
          idempotencyKey,
        );

        if( cached ) {
          if( cached.requestHash !== requestHash ) {
            throw new AppError(
              409,
              'Idempotency-Key was reused with a different request body',
            );
          }
          res.set( 'Idempotent-Replayed', 'true' );
          res.status( cached.status ).json( cached.body );
          return;
        }
      }

      const insertSql = `INSERT INTO tasks (
           id, user_id, task_name, command_payload, schedule_type, cron_expression,
           next_execution_time, dispatch_at, jitter_seconds, jitter_policy, timezone,
           misfire_policy, misfire_catch_up_limit, status
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
         RETURNING id`;
      const insertValues = [
        taskId,
        userId,
        task_name,
        JSON.stringify(command_payload),
        schedule_type,
        cron_expression || null,
        schedule.nextExecutionTime,
        schedule.dispatchAt,
        schedule.jitterSeconds,
        schedule.jitterPolicy,
        timeZone,
        req.body.misfire_policy ?? 'skip',
        req.body.misfire_catch_up_limit ?? 10,
        dependent ? 'waiting' : 'scheduled',
      ];

      let task: Record<string, unknown>;
      const scheduleEvent = taskScheduledEvent(
        taskId,
        schedule.dispatchAt,
        schedule.nextExecutionTime,
      );

      // Insert the task, its dependencies and its schedule event in the
      // caller's transaction. A dependent task waits for a trigger instead.
      const insertTask = async( client: PoolClient ): Promise<Record<string, unknown>> => {
        await client.query( insertSql, insertValues );
        if( dependent ) {
          await setDependencies( client, userId, taskId, dependsOn as string[] );
        }
        else if( config.outboxEnabled ) {
          await enqueueOutbox( client, scheduleEvent );
        }
        const stored = await client.query(
          `SELECT ${TASK_COLUMNS} FROM tasks WHERE id = $1`,
          [ taskId ],
        );
        return stored.rows[ 0 ];
      };

      if( useIdempotency ) {
        const client = await pool.connect();

        try {
          await client.query( 'BEGIN' );

          const claim = await client.query(
            `INSERT INTO idempotency_keys (user_id, key, request_hash, state)
             VALUES ($1, $2, $3, 'in_progress')
             ON CONFLICT (user_id, key) DO NOTHING
             RETURNING id`,
            [ userId, idempotencyKey, requestHash ],
          );

          if( claim.rowCount === 0 ) {
            const existing = await client.query(
              `SELECT request_hash, state, response_status, response_body
               FROM idempotency_keys
               WHERE user_id = $1 AND key = $2
               FOR UPDATE`,
              [ userId, idempotencyKey ],
            );
            const row = existing.rows[ 0 ];

            if( !row ) {
              throw new AppError( 409, 'Idempotency key is currently in use' );
            }

            if( row.request_hash !== requestHash ) {
              throw new AppError(
                409,
                'Idempotency-Key was reused with a different request body',
              );
            }

            if(
              row.state === 'completed' &&
              row.response_status &&
              row.response_body
            ) {
              await client.query( 'COMMIT' );
              if( useIdempotency && idempotencyKey && requestHash ) {
                await setCachedIdempotentResponse(
                  userId,
                  idempotencyKey,
                  {
                    requestHash,
                    status: row.response_status,
                    body: row.response_body,
                  },
                );
              }
              res.set( 'Idempotent-Replayed', 'true' );
              res.status( row.response_status ).json( row.response_body );
              return;
            }

            if( row.state === 'in_progress' ) {
              res.set( 'Retry-After', '1' );
              throw new AppError(
                409,
                'A request with this Idempotency-Key is still in progress',
              );
            }

            throw new AppError(
              409,
              'A previous request with this Idempotency-Key failed; use a new key',
            );
          }

          task = await insertTask( client );

          await client.query(
            `UPDATE idempotency_keys
             SET state = 'completed',
                 response_status = 201,
                 response_body = $1,
                 resource_id = $2,
                 updated_at = NOW()
             WHERE user_id = $3 AND key = $4`,
            [
              JSON.stringify( task ),
              taskId,
              userId,
              idempotencyKey,
            ],
          );

          await client.query( 'COMMIT' );
        }
        catch( e ) {
          try {
            await client.query( 'ROLLBACK' );
          }
          catch {
            // The transaction may already have been committed or rolled back.
          }
          throw e;
        }
        finally {
          client.release();
        }
      }
      else {
        const client = await pool.connect();
        try {
          await client.query( 'BEGIN' );
          task = await insertTask( client );
          await client.query( 'COMMIT' );
        }
        catch( e ) {
          try {
            await client.query( 'ROLLBACK' );
          }
          catch {
            // The transaction may already have been committed or rolled back.
          }
          throw e;
        }
        finally {
          client.release();
        }
      }

      if( useIdempotency && idempotencyKey && requestHash ) {
        await setCachedIdempotentResponse(
          userId,
          idempotencyKey,
          { requestHash, status: 201, body: task },
        );
      }
      await setCachedTask( userId, task );

      if( !config.outboxEnabled && !dependent ) {
        await publishScheduleWakeup(
          String( task.id ),
          task.dispatch_at as string | Date,
        );
      }

      res.status( 201 ).json( task );

    } catch( e ) {
      
      if( e instanceof AppError ) {
      
        return next( e );
      }

      next( e );
    }
  }

);

// GET /api/v1/tasks - List user's tasks (paginated)
tasksRouter.get(
  '/',
  [
    query( 'page' ).optional().isInt( { min: 1 } ).toInt(),
    query( 'limit' ).optional().isInt( { min: 1, max: 100 } ).toInt(),
  ],
  runValidation,
  async( req: AuthRequest, res: Response, next: NextFunction ) => {
    try {

      const userId = req.user!.userId;
      
      const page = Math.max( 1, parseInt( String( req.query.page ), 10 ) || 1 );
      const limit = Math.min( 100, Math.max( 1, parseInt( String( req.query.limit ), 10 ) || 20 ) );
      
      const offset = ( page - 1 ) * limit;
      
      const countResult = await pool.query( 'SELECT COUNT(*) FROM tasks WHERE user_id = $1', [ userId ] );
      
      const total = parseInt( countResult.rows[ 0 ].count, 10 );

      const result = await pool.query(
        `SELECT ${TASK_COLUMNS}
         FROM tasks WHERE user_id = $1 ORDER BY created_at DESC LIMIT $2 OFFSET $3`,
        [userId, limit, offset]

      );

      res.json(
        {
          tasks: result.rows,
          pagination: { page, limit, total, pages: Math.ceil(total / limit) },
        }
      );
    } catch( e ) {
      
      if( e instanceof AppError ) {
      
        return next( e );
      }

      next( e );
    }
  }

);

// GET /api/v1/tasks/:id - Get task details
tasksRouter.get(
  
  '/:id',

  [ param('id').isUUID() ],

  runValidation,

  async( req: AuthRequest, res: Response, next: NextFunction ) => {
    
    try {
      const userId = req.user!.userId;

      const cached = await getCachedTask<Record<string, unknown>>(
        userId,
        req.params.id,
      );
      if( cached ) {
        res.json( cached );
        return;
      }

      const result = await pool.query(
        `SELECT ${TASK_COLUMNS}
         FROM tasks WHERE id = $1 AND user_id = $2`,
        [req.params.id, userId]
      );

      if( result.rows.length === 0 ) {

        throw new AppError( 404, 'Task not found' );

      }

      await setCachedTask( userId, result.rows[0] );
      res.json( result.rows[0] );

    } catch( e ) {
      
      if( e instanceof AppError ) {
      
        return next( e );
      }
      
      next( e );
    }
  }

);

// PUT /api/v1/tasks/:id - Update task
tasksRouter.put(

  '/:id',

  [
    param('id').isUUID(),
    body('task_name').optional().trim().isLength ({ min: 1, max: 255 } ).escape(),
    body('command_payload').optional().isObject(),
    body('schedule_type').optional().isIn(scheduleTypes),
    body('cron_expression').optional({ values: 'null' }).isString(),
    body('next_execution_time').optional().isISO8601(),
    body('jitter_seconds')
      .optional()
      .isInt( { min: 0, max: config.maxJitterSec } )
      .withMessage( `jitter_seconds must be an integer between 0 and ${config.maxJitterSec}` )
      .toInt(),
    body('jitter_policy').optional().isIn(jitterPolicies),
    body('timezone').optional().isString().withMessage( 'timezone must be a string' ),
    body('misfire_policy')
      .optional()
      .isIn( misfirePolicies )
      .withMessage( 'misfire_policy must be skip, run_once or catch_up' ),
    body('misfire_catch_up_limit')
      .optional()
      .isInt( { min: 1, max: 100 } )
      .withMessage( 'misfire_catch_up_limit must be an integer between 1 and 100' )
      .toInt(),
    body('status').optional().isIn( ['pending', 'scheduled', 'cancelled'] ),
    body('depends_on')
      .optional()
      .isArray( { min: 1, max: MAX_DEPENDENCIES } )
      .withMessage( `depends_on must be an array of 1-${MAX_DEPENDENCIES} task ids` ),
    body('depends_on.*').isUUID().withMessage( 'depends_on entries must be task ids' ),
  ],
  
  runValidation,

  async( req: AuthRequest, res: Response, next: NextFunction ) => {
    try {
      
      const userId = req.user!.userId;
      const taskId = req.params.id;

      const existingResult = await pool.query(
        `SELECT ${TASK_COLUMNS} FROM tasks WHERE id = $1 AND user_id = $2`,
        [taskId, userId]
      );

      if( existingResult.rows.length === 0 ) {
        throw new AppError( 404, 'Task not found' );
      }

      const existing = existingResult.rows[0];
      if(
        existing.status === 'paused' &&
        ( req.body.status === 'pending' || req.body.status === 'scheduled' )
      ) {
        throw new AppError(
          409,
          'Task is paused; use POST /api/v1/tasks/:id/resume to restart it',
        );
      }
      const scheduleType = req.body.schedule_type ?? existing.schedule_type;
      const dependent = existing.schedule_type === 'dependent';
      if( ( scheduleType === 'dependent' ) !== dependent ) {
        throw new AppError( 400, 'schedule_type cannot be changed to or from dependent' );
      }
      if( req.body.depends_on !== undefined && !dependent ) {
        throw new AppError( 400, 'depends_on is only allowed for dependent tasks' );
      }
      if( dependent ) {
        if( req.body.next_execution_time !== undefined ) {
          throw new AppError( 400, 'next_execution_time must be omitted for dependent tasks' );
        }
        if( req.body.status !== undefined && req.body.status !== 'cancelled' ) {
          throw new AppError(
            400,
            'A dependent task only accepts status cancelled; use POST /run to run it now',
          );
        }
      }

      // Changing recurring -> one-time should clear the cron expression
      // automatically; clients should not have to send cron_expression: null.
      const cronExpression =
        scheduleType === 'one-time' &&
        req.body.schedule_type !== undefined &&
        req.body.cron_expression === undefined
          ? null
          : req.body.cron_expression !== undefined
            ? req.body.cron_expression
            : existing.cron_expression;

      ensureScheduleTypeConsistency( scheduleType, cronExpression );
      if( req.body.command_payload !== undefined ) {
        ensureCommandPayload( req.body.command_payload );
      }

      const { jitterSeconds, jitterPolicy } = resolveJitter(
        req.body.jitter_seconds !== undefined
          ? req.body.jitter_seconds
          : existing.jitter_seconds,
        req.body.jitter_policy !== undefined
          ? req.body.jitter_policy
          : existing.jitter_policy,
        scheduleType,
      );
      const timeZone =
        req.body.timezone !== undefined
          ? resolveTimeZone( req.body.timezone )
          : String( existing.timezone ?? 'UTC' );

      const scheduleKeys = [
        'schedule_type',
        'cron_expression',
        'next_execution_time',
        'jitter_seconds',
        'jitter_policy',
        'timezone',
      ];
      const scheduleChanged = !dependent && scheduleKeys.some(
        (key) => req.body[key] !== undefined
      );

      let schedule:
        | ReturnType<typeof scheduleBase>
        | undefined;

      if( scheduleChanged ) {
        let baseInput: string | Date | null | undefined;

        if( scheduleType === 'recurring' ) {
          // Recurring schedules are always anchored to the cron sequence. A
          // client-supplied next_execution_time is accepted for compatibility
          // but is not trusted.
          const scheduleChangedShape =
            req.body.schedule_type !== undefined ||
            req.body.cron_expression !== undefined ||
            req.body.timezone !== undefined;
          baseInput = scheduleChangedShape
            ? undefined
            : existing.next_execution_time;

          if( baseInput === undefined || baseInput === null ) {
            baseInput = undefined;
          }

          const base = baseInput
            ? new Date( baseInput )
            : parseCronNext( cronExpression, new Date(), timeZone );
          const periodSeconds = cronPeriodSeconds( cronExpression, base, timeZone );
          const appliedJitter = config.schedulerJitterEnabled ? jitterSeconds : 0;

          schedule = {
            nextExecutionTime: base,
            dispatchAt: computeDispatchAt(
              base,
              taskId,
              appliedJitter,
              periodSeconds,
            ),
            jitterSeconds,
            jitterPolicy,
            periodSeconds,
          };
        }
        else {
          if( scheduleType !== existing.schedule_type && !req.body.next_execution_time ) {
            throw new AppError(
              400,
              'next_execution_time required when changing a task to one-time'
            );
          }

          baseInput =
            req.body.next_execution_time ??
            existing.next_execution_time;

          schedule = scheduleBase(
            taskId,
            scheduleType,
            cronExpression,
            baseInput,
            jitterSeconds,
            jitterPolicy,
            timeZone,
          );
        }
      }

      const allowed = [
        'task_name',
        'command_payload',
        'status',
        'misfire_policy',
        'misfire_catch_up_limit',
      ];
      const updates: string[] = [];
      const values: unknown[] = [];
      let i = 1;

      for( const key of allowed ) {
        if( req.body[key] !== undefined ) {
          updates.push( `${key} = $${i}` );
          values.push(
            key === 'command_payload'
              ? JSON.stringify( req.body[key] )
              : req.body[key]
          );
          i++;
        }
      }

      if( schedule ) {
        updates.push(
          `schedule_type = $${i}, cron_expression = $${i + 1}, next_execution_time = $${i + 2}, dispatch_at = $${i + 3}, jitter_seconds = $${i + 4}, jitter_policy = $${i + 5}, timezone = $${i + 6}`
        );
        values.push(
          scheduleType,
          cronExpression || null,
          schedule.nextExecutionTime,
          schedule.dispatchAt,
          schedule.jitterSeconds,
          schedule.jitterPolicy,
          timeZone,
        );
        i += 7;
      }

      if( updates.length === 0 && req.body.depends_on === undefined ) {
        throw new AppError( 400, 'No valid fields to update' );
      }

      values.push( taskId, userId );

      const client = await pool.connect();
      let updatedTask: Record<string, unknown>;
      try {
        await client.query( 'BEGIN' );
        if( req.body.depends_on !== undefined ) {
          await setDependencies( client, userId, taskId, req.body.depends_on );
        }
        const result = await client.query(
          `UPDATE tasks SET ${[ ...updates, 'updated_at = NOW()' ].join(', ')}
           WHERE id = $${i} AND user_id = $${i + 1}
           RETURNING ${TASK_COLUMNS}`,
          values
        );

        if( result.rows.length === 0 ) {
          throw new AppError( 404, 'Task not found' );
        }

        updatedTask = result.rows[0];

        if( config.outboxEnabled ) {
          if( updatedTask.status === 'scheduled' ) {
            await enqueueOutbox(
              client,
              taskScheduledEvent(
                taskId,
                updatedTask.dispatch_at as string | Date,
                updatedTask.next_execution_time as string | Date,
              ),
            );
          }
          else if( updatedTask.status === 'cancelled' ) {
            await enqueueOutbox( client, taskCancelledEvent( taskId ) );
          }
        }

        await client.query( 'COMMIT' );
      }
      catch( e ) {
        try {
          await client.query( 'ROLLBACK' );
        }
        catch {
          // The transaction may already have been committed or rolled back.
        }
        throw e;
      }
      finally {
        client.release();
      }

      await invalidateTaskCache( userId, taskId );
      await setCachedTask( userId, updatedTask );

      if( !config.outboxEnabled && updatedTask.status === 'scheduled' ) {
        await publishScheduleWakeup( taskId, updatedTask.dispatch_at as string | Date );
      }

      res.json( updatedTask );

    } catch( e ) {
      
      if( e instanceof AppError ) {
      
        return next( e );
      }

      next( e );
    }
  }

);

// DELETE /api/v1/tasks/:id - Delete task
tasksRouter.delete(
  
  '/:id',

  [param('id').isUUID()],
  runValidation,

  async( req: AuthRequest, res: Response, next: NextFunction ) => {
    
    try {
      
      const userId = req.user!.userId;
      const taskId = req.params.id;
      let deleted = false;

      // Delete the task and record the cancellation in one transaction so the
      // relay cancels any pending timer immediately instead of letting it fire.
      const client = await pool.connect();
      try {
        await client.query( 'BEGIN' );
        // The lock serializes with dependency edits (setDependencies), so no
        // new dependent can appear between this check and the delete.
        await client.query( 'SELECT pg_advisory_xact_lock(hashtext($1))', [ `deps:${userId}` ] );
        const dependents = await client.query(
          `SELECT 1 FROM task_dependencies d JOIN tasks t ON t.id = d.depends_on_task_id
           WHERE d.depends_on_task_id = $1 AND t.user_id = $2 LIMIT 1`,
          [ taskId, userId ],
        );
        if( dependents.rows.length > 0 ) {
          throw new AppError(
            409,
            'Other tasks depend on this task; delete them or change their depends_on first',
          );
        }
        const result = await client.query(
          'DELETE FROM tasks WHERE id = $1 AND user_id = $2 RETURNING id',
          [ taskId, userId ],
        );
        deleted = result.rows.length > 0;

        if( deleted && config.outboxEnabled ) {
          await enqueueOutbox( client, taskCancelledEvent( taskId ) );
        }

        await client.query( deleted ? 'COMMIT' : 'ROLLBACK' );
      }
      catch( e ) {
        try {
          await client.query( 'ROLLBACK' );
        }
        catch {
          // The transaction may already have been committed or rolled back.
        }
        throw e;
      }
      finally {
        client.release();
      }

      if( !deleted ) {
        throw new AppError(
          404,
          'Task not found'
        );
      }

      await invalidateTaskCache( userId, taskId );
      res.status(204).send();

    } catch( e ) {
      
      if( e instanceof AppError ) {
      
        return next( e );
      }

      next( e );
    }
  }

);

type TaskRow = Record<string, unknown>;

/**
 * Run `action` on the task row while holding its lock, in one transaction with
 * any outbox event the action writes. 404 when the task is not the caller's.
 */
async function withLockedTask(
  userId: string,
  taskId: string,
  action: ( client: PoolClient, task: TaskRow ) => Promise<TaskRow>,
): Promise<TaskRow> {
  const client = await pool.connect();
  try {
    await client.query( 'BEGIN' );
    const found = await client.query(
      `SELECT ${TASK_COLUMNS} FROM tasks WHERE id = $1 AND user_id = $2 FOR UPDATE`,
      [ taskId, userId ],
    );
    if( found.rows.length === 0 ) {
      throw new AppError( 404, 'Task not found' );
    }
    const updated = await action( client, found.rows[ 0 ] );
    await client.query( 'COMMIT' );
    return updated;
  }
  catch( e ) {
    try {
      await client.query( 'ROLLBACK' );
    }
    catch {
      // The transaction may already have been committed or rolled back.
    }
    throw e;
  }
  finally {
    client.release();
  }
}

async function hasActiveExecution( client: PoolClient, taskId: string ): Promise<boolean> {
  const result = await client.query(
    `SELECT 1 FROM task_executions
     WHERE task_id = $1 AND status IN ('pending', 'running') LIMIT 1`,
    [ taskId ],
  );
  return result.rows.length > 0;
}

async function setStatus( client: PoolClient, taskId: string, status: string ): Promise<TaskRow> {
  const result = await client.query(
    `UPDATE tasks SET status = $2, updated_at = NOW() WHERE id = $1 RETURNING ${TASK_COLUMNS}`,
    [ taskId, status ],
  );
  return result.rows[ 0 ];
}

async function scheduleAt(
  client: PoolClient,
  taskId: string,
  nextExecutionTime: Date | string | null,
  dispatchAt: Date | string | null,
): Promise<TaskRow> {
  // NULL means "now" by the database clock, the clock the due consumer uses.
  const result = await client.query(
    `UPDATE tasks
     SET next_execution_time = COALESCE($2::timestamptz, NOW()),
         dispatch_at = COALESCE($3::timestamptz, NOW()),
         status = 'scheduled',
         updated_at = NOW()
     WHERE id = $1
     RETURNING ${TASK_COLUMNS}`,
    [ taskId, nextExecutionTime, dispatchAt ],
  );
  const task = result.rows[ 0 ];
  if( config.outboxEnabled ) {
    await enqueueOutbox(
      client,
      taskScheduledEvent(
        taskId,
        task.dispatch_at as string | Date,
        task.next_execution_time as string | Date,
      ),
    );
  }
  return task;
}

async function finishLifecycleRequest(
  userId: string,
  taskId: string,
  task: TaskRow,
  wasScheduled: boolean,
): Promise<void> {
  await invalidateTaskCache( userId, taskId );
  await setCachedTask( userId, task );
  if( wasScheduled && !config.outboxEnabled ) {
    await publishScheduleWakeup( taskId, task.dispatch_at as string | Date );
  }
}

const PAUSABLE = new Set( [ 'pending', 'scheduled', 'running', 'waiting' ] );

// POST /api/v1/tasks/:id/pause - Stop new runs; an execution in progress finishes
tasksRouter.post(
  '/:id/pause',
  [ param( 'id' ).isUUID() ],
  runValidation,
  async( req: AuthRequest, res: Response, next: NextFunction ) => {
    try {
      const userId = req.user!.userId;
      const taskId = req.params.id;
      const task = await withLockedTask( userId, taskId, async( client, row ) => {
        if( row.status === 'paused' ) {
          return row;
        }
        if( !PAUSABLE.has( String( row.status ) ) ) {
          throw new AppError( 409, `A ${row.status} task cannot be paused` );
        }
        const paused = await setStatus( client, taskId, 'paused' );
        if( config.outboxEnabled ) {
          await enqueueOutbox( client, taskPausedEvent( taskId ) );
        }
        return paused;
      } );
      await finishLifecycleRequest( userId, taskId, task, false );
      res.json( task );
    }
    catch( e ) {
      next( e );
    }
  },
);

// POST /api/v1/tasks/:id/resume - Plan the next run from now
tasksRouter.post(
  '/:id/resume',
  [ param( 'id' ).isUUID() ],
  runValidation,
  async( req: AuthRequest, res: Response, next: NextFunction ) => {
    try {
      const userId = req.user!.userId;
      const taskId = req.params.id;
      const task = await withLockedTask( userId, taskId, async( client, row ) => {
        if( row.status !== 'paused' ) {
          throw new AppError( 409, 'Task is not paused' );
        }
        // An execution that was in progress when the task was paused still
        // owns the schedule: its result plans the next run.
        if( await hasActiveExecution( client, taskId ) ) {
          return setStatus( client, taskId, 'running' );
        }
        if( row.schedule_type === 'dependent' ) {
          // Waits for the next upstream success; nothing runs on resume.
          return setStatus( client, taskId, 'waiting' );
        }
        if( row.schedule_type === 'recurring' ) {
          // Slots that passed while paused are skipped, whatever the
          // missed-run policy; pausing is deliberate.
          const timeZone = String( row.timezone ?? 'UTC' );
          const cron = String( row.cron_expression );
          const base = parseCronNext( cron, new Date(), timeZone );
          const jitter = config.schedulerJitterEnabled ? Number( row.jitter_seconds ?? 0 ) : 0;
          return scheduleAt(
            client,
            taskId,
            base,
            computeDispatchAt( base, taskId, jitter, cronPeriodSeconds( cron, base, timeZone ) ),
          );
        }
        // One-time: if its slot already ran, keep that outcome; otherwise
        // run at the stored time, which may be immediately.
        const ran = await client.query(
          `SELECT status FROM task_executions
           WHERE task_id = $1 AND scheduled_for = $2`,
          [ taskId, row.next_execution_time ],
        );
        if( ran.rows.length > 0 ) {
          return setStatus(
            client,
            taskId,
            ran.rows[ 0 ].status === 'completed' ? 'completed' : 'failed',
          );
        }
        return scheduleAt(
          client,
          taskId,
          row.next_execution_time as Date,
          row.dispatch_at as Date,
        );
      } );
      await finishLifecycleRequest( userId, taskId, task, task.status === 'scheduled' );
      res.json( task );
    }
    catch( e ) {
      next( e );
    }
  },
);

// POST /api/v1/tasks/:id/run - Run once now, outside the schedule
tasksRouter.post(
  '/:id/run',
  [ param( 'id' ).isUUID() ],
  runValidation,
  async( req: AuthRequest, res: Response, next: NextFunction ) => {
    try {
      const userId = req.user!.userId;
      const taskId = req.params.id;
      const task = await withLockedTask( userId, taskId, async( client, row ) => {
        if( row.status === 'cancelled' ) {
          throw new AppError( 409, 'A cancelled task cannot be run' );
        }
        if( row.status === 'paused' ) {
          throw new AppError( 409, 'Task is paused; resume it before running it' );
        }
        if( row.status === 'running' || await hasActiveExecution( client, taskId ) ) {
          throw new AppError( 409, 'Task already has an execution in progress' );
        }
        // The manual run takes the next-run slot at the database's NOW(). A
        // recurring task's result then plans the following cron slot, so the
        // regular schedule continues; a one-time task's time is replaced.
        return scheduleAt( client, taskId, null, null );
      } );
      await finishLifecycleRequest( userId, taskId, task, true );
      res.status( 202 ).json( task );
    }
    catch( e ) {
      next( e );
    }
  },
);

// GET /api/v1/tasks/:id/executions - Get execution history
tasksRouter.get(

  '/:id/executions',

  [param('id').isUUID(), query('page').optional().isInt({ min: 1 }).toInt(), query('limit').optional().isInt({ min: 1, max: 100 }).toInt()],
  
  runValidation,

  async( req: AuthRequest, res: Response, next: NextFunction ) => {

    try {

      const userId = req.user!.userId;
      const taskId = req.params.id;
      
      const page = Math.max( 1, parseInt( String( req.query.page ), 10 ) || 1 );

      const limit = Math.min( 100, Math.max( 1, parseInt( String( req.query.limit ), 10 ) || 20 ) );
      
      const offset = ( page - 1 ) * limit;

      const cacheVersion = await getTaskCacheVersion( userId, taskId );
      const cached = await getCachedExecutions<Record<string, unknown>>(
        userId,
        taskId,
        cacheVersion,
        page,
        limit,
      );
      if( cached ) {
        res.json( cached );
        return;
      }

      const taskCheck = await pool.query('SELECT id FROM tasks WHERE id = $1 AND user_id = $2', [taskId, userId]);

      if( taskCheck.rows.length === 0 ) {
        
        throw new AppError(
          404, 
          'Task not found'
        );
      }

      const countResult = await pool.query('SELECT COUNT(*) FROM task_executions WHERE task_id = $1', [taskId]);
      
      const total = parseInt(countResult.rows[0].count, 10);
      
      const result = await pool.query(
        `SELECT id, task_id, worker_id, scheduled_for, started_at, completed_at,
                status, output, error_message, lease_id, lease_expires_at,
                next_attempt_at, attempt, created_at
         FROM task_executions WHERE task_id = $1
         ORDER BY COALESCE(started_at, created_at) DESC LIMIT $2 OFFSET $3`,
        [taskId, limit, offset]
      );

      const response = {
        executions: result.rows,
        pagination: { page, limit, total, pages: Math.ceil( total / limit ) },
      };
      await setCachedExecutions(
        userId,
        taskId,
        cacheVersion,
        page,
        limit,
        response,
      );
      res.json( response );

    } catch( e ) {
      
      if( e instanceof AppError ) {
      
        return next( e );
      }

      next( e );
    }
  }
  
);

// GET /api/v1/tasks/:id/executions/:executionId/attempts - Attempt history
tasksRouter.get(

  '/:id/executions/:executionId/attempts',

  [
    param('id').isUUID(),
    param('executionId').isUUID(),
  ],

  runValidation,

  async( req: AuthRequest, res: Response, next: NextFunction ) => {

    try {

      const userId = req.user!.userId;
      const { id: taskId, executionId } = req.params;

      const executionCheck = await pool.query(
        `SELECT e.id
         FROM task_executions e
         JOIN tasks t ON t.id = e.task_id
         WHERE e.id = $1 AND e.task_id = $2 AND t.user_id = $3`,
        [ executionId, taskId, userId ],
      );

      if( executionCheck.rows.length === 0 ) {
        throw new AppError( 404, 'Execution not found' );
      }

      const result = await pool.query(
        `SELECT id, execution_id, attempt, worker_id, started_at,
                finished_at, status, error_message
         FROM task_execution_attempts
         WHERE execution_id = $1
         ORDER BY attempt ASC`,
        [ executionId ],
      );

      res.json( { attempts: result.rows } );

    } catch( e ) {

      if( e instanceof AppError ) {

        return next( e );
      }

      next( e );
    }
  }

);
