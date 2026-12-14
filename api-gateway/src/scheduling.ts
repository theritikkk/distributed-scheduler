import { createHash } from 'node:crypto';
import parser from 'cron-parser';

/**
 * Scheduling helpers shared by the API write path and the coordinator.
 *
 * The offset is derived from the first four bytes of SHA-256(task_id). This is
 * intentionally identical to the Python implementation in
 * coordinator/internal/scheduling.py; keep both implementations in sync.
 */

export function stableOffset(taskId: string, windowSec: number): number {
  if (windowSec <= 0) {
    return 0;
  }
  const digest = createHash('sha256').update(taskId).digest();
  return digest.readUInt32BE(0) % (windowSec + 1);
}

export function computeDispatchAt(
  base: Date,
  taskId: string,
  jitterSeconds: number,
  periodSeconds?: number | null,
): Date {
  if (!Number.isInteger(jitterSeconds) || jitterSeconds <= 0) {
    return new Date(base.getTime());
  }

  let window = jitterSeconds;
  if (periodSeconds !== undefined && periodSeconds !== null && periodSeconds > 1) {
    window = Math.min(jitterSeconds, periodSeconds - 1);
  }
  if (window <= 0) {
    return new Date(base.getTime());
  }

  return new Date(base.getTime() + stableOffset(taskId, window) * 1000);
}

const DAY_MS = 86_400_000;
const TIME_ZONE_NAME = /^[A-Za-z][A-Za-z0-9_+-]*(\/[A-Za-z0-9_+-]+)*$/;
const formatters = new Map<string, Intl.DateTimeFormat>();

export class TimeZoneError extends Error {}

/**
 * Validate an IANA time zone name and return its canonical spelling (for
 * example `america/new_york` -> `America/New_York`). Offsets such as `+05:30`
 * are refused: the coordinator resolves names with Python's zoneinfo.
 */
export function normalizeTimeZone(name: string): string {
  if (typeof name !== 'string' || name.length > 64 || !TIME_ZONE_NAME.test(name)) {
    throw new TimeZoneError('timezone must be an IANA name such as Asia/Kolkata or UTC');
  }
  try {
    return new Intl.DateTimeFormat('en-US', { timeZone: name }).resolvedOptions().timeZone;
  } catch {
    throw new TimeZoneError(`unknown timezone: ${name}`);
  }
}

function formatter(timeZone: string): Intl.DateTimeFormat {
  let fmt = formatters.get(timeZone);
  if (!fmt) {
    fmt = new Intl.DateTimeFormat('en-US', {
      timeZone,
      hourCycle: 'h23',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
    formatters.set(timeZone, fmt);
  }
  return fmt;
}

/** Local wall-clock time at `instantMs`, expressed as milliseconds "as if UTC". */
function wallMs(instantMs: number, timeZone: string): number {
  const parts: Record<string, number> = {};
  for (const part of formatter(timeZone).formatToParts(new Date(instantMs))) {
    if (part.type !== 'literal') {
      parts[part.type] = Number(part.value);
    }
  }
  return Date.UTC(parts.year, parts.month - 1, parts.day, parts.hour, parts.minute, parts.second)
    + (instantMs % 1000 + 1000) % 1000;
}

function offsetMs(instantMs: number, timeZone: string): number {
  return wallMs(instantMs, timeZone) - instantMs;
}

/**
 * Map a local wall-clock time to an instant with Python's fold=0 rule (PEP
 * 495), which the coordinator uses too: a time skipped by a spring-forward
 * change keeps the earlier offset (02:30 becomes 03:30), and a repeated time
 * resolves to its first occurrence.
 */
export function wallToInstant(wall: number, timeZone: string): number {
  const before = offsetMs(wall - DAY_MS, timeZone);
  const after = offsetMs(wall + DAY_MS, timeZone);
  const early = wall - before;
  if (offsetMs(early, timeZone) === before) {
    return early;
  }
  const late = wall - after;
  if (offsetMs(late, timeZone) === after) {
    return late;
  }
  return early;
}

/**
 * Next cron occurrence strictly after `currentDate`, matching the cron fields
 * against the wall clock of `timeZone`.
 */
export function parseCronNext(
  cronExpression: string,
  currentDate: Date = new Date(),
  timeZone = 'UTC',
): Date {
  if (timeZone === 'UTC') {
    return parser
      .parseExpression(cronExpression, { currentDate, tz: 'UTC' })
      .next()
      .toDate();
  }
  const base = currentDate.getTime();
  const iterator = parser.parseExpression(cronExpression, {
    currentDate: new Date(wallMs(base, timeZone)),
    tz: 'UTC',
  });
  for (let i = 0; i < 10_000; i++) {
    const instant = wallToInstant(iterator.next().toDate().getTime(), timeZone);
    if (instant > base) {
      return new Date(instant);
    }
  }
  throw new Error(`cron ${cronExpression} found no future time in ${timeZone}`);
}

export function isValidCronExpression(cronExpression: string): boolean {
  try {
    parseCronNext(cronExpression);
    return true;
  } catch {
    return false;
  }
}

export function cronPeriodSeconds(
  cronExpression: string,
  base: Date = new Date(),
  timeZone = 'UTC',
): number {
  const first = parseCronNext(cronExpression, base, timeZone);
  const second = parseCronNext(cronExpression, first, timeZone);
  return Math.max(1, Math.floor((second.getTime() - first.getTime()) / 1000));
}
