import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  TimeZoneError,
  cronPeriodSeconds,
  normalizeTimeZone,
  parseCronNext,
} from '../src/scheduling';

interface Case {
  cron: string;
  timezone: string;
  after: string;
  expected: string[];
  why: string;
}

// The coordinator checks the same cases (coordinator/tests/test_cron_timezone.py),
// so the first run the API stores and every later run agree.
const { cases } = JSON.parse(
  readFileSync(join(__dirname, '../../tests/scheduling/cron-timezone-cases.json'), 'utf8'),
) as { cases: Case[] };

describe('cron in a task time zone', () => {
  it.each(cases.map((c) => [c.why, c] as const))('%s', (_why, c) => {
    let current = new Date(c.after);
    const produced: string[] = [];
    for (let i = 0; i < c.expected.length; i++) {
      current = parseCronNext(c.cron, current, c.timezone);
      produced.push(current.toISOString().replace('.000Z', 'Z'));
    }
    expect(produced).toEqual(c.expected);
  });

  it('measures the period on the local clock across DST', () => {
    expect(
      cronPeriodSeconds('0 12 * * *', new Date('2026-03-07T12:00:00Z'), 'America/New_York'),
    ).toBe(23 * 3600);
  });
});

describe('normalizeTimeZone', () => {
  it.each([
    ['UTC', 'UTC'],
    ['america/new_york', 'America/New_York'],
    ['Asia/Kolkata', 'Asia/Calcutta'],
    ['Etc/GMT+5', 'Etc/GMT+5'],
  ])('%s -> %s', (input, canonical) => {
    expect(normalizeTimeZone(input)).toBe(canonical);
  });

  it.each(['', '+05:30', 'Mars/Olympus_Mons', 'America/New York', 'x'.repeat(65)])(
    'rejects %j',
    (input) => {
      expect(() => normalizeTimeZone(input)).toThrow(TimeZoneError);
    },
  );
});
