// Steady-state soak test for the scheduler API.
//
//   BASE_URL=https://<node>:8443 TOKEN=<jwt> k6 run tests/load/soak.js
//   BASE_URL=... TOKEN=... VUS=10 DURATION=20m k6 run tests/load/soak.js
//
// Every task is named soak-<RUN_ID>-<vu>-<iteration>. RUN_ID defaults to the
// start time and is written to the summary, so tests/load/verify_soak.py can
// later count completed executions for exactly this run.
//
// The test submits one-time tasks and reads the task list. It is intentionally
// slower than the short full-stack profile: a soak should expose leaks, queue
// growth, and slow memory/connection drift over tens of minutes, not maximize
// requests per second.
import http from 'k6/http';
import { check, sleep } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';

export const options = {
  scenarios: {
    soak: {
      executor: 'constant-vus',
      vus: Number(__ENV.VUS || 10),
      duration: __ENV.DURATION || '20m',
      gracefulStop: '30s',
    },
  },
  insecureSkipTLSVerify: __ENV.INSECURE !== '0',
  // k6 only reports percentiles that are listed here or used in a threshold.
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
  thresholds: {
    http_req_failed: ['rate<0.01'],
    http_req_duration: ['p(95)<1000', 'p(99)<2500'],
    task_submit_failed: ['rate<0.01'],
    task_read_failed: ['rate<0.01'],
  },
};

const BASE_URL = (__ENV.BASE_URL || 'http://localhost:3000').replace(/\/+$/, '');
const TOKEN = __ENV.TOKEN;
const DELAY_MS = Number(__ENV.DELAY_MS || 2000);
const READ_EVERY = Number(__ENV.READ_EVERY || 10);
const RUN_ID_PATTERN = /^[A-Za-z0-9-]{1,40}$/;

if (!TOKEN) {
  throw new Error('Set TOKEN to a valid JWT before running this test.');
}

const submitted = new Counter('task_submitted');
const submitFailed = new Rate('task_submit_failed');
const readFailed = new Rate('task_read_failed');
const submitDuration = new Trend('task_submit_duration', true);
const readDuration = new Trend('task_read_duration', true);

const authHeaders = {
  'Content-Type': 'application/json',
  Authorization: `Bearer ${TOKEN}`,
};

export function setup() {
  const runId = __ENV.RUN_ID || `${Date.now()}`;
  if (!RUN_ID_PATTERN.test(runId)) {
    throw new Error('RUN_ID may contain only letters, digits and dashes (max 40).');
  }
  return { runId };
}

function submitTask(runId) {
  const payload = JSON.stringify({
    task_name: `soak-${runId}-${__VU}-${__ITER}`,
    command_payload: { command: 'echo soak' },
    schedule_type: 'one-time',
    next_execution_time: new Date(Date.now() + DELAY_MS).toISOString(),
  });
  const res = http.post(`${BASE_URL}/api/v1/tasks`, payload, {
    headers: authHeaders,
    tags: { endpoint: 'task_submit' },
  });
  submitDuration.add(res.timings.duration);
  const ok = check(res, {
    'task submit is 200/201': (r) => r.status === 200 || r.status === 201,
    'task submit returns an id': (r) => {
      if (r.status !== 200 && r.status !== 201) return false;
      try {
        return Boolean(JSON.parse(r.body).id);
      } catch {
        return false;
      }
    },
  });
  if (ok) submitted.add(1);
  submitFailed.add(!ok);
}

function readTasks() {
  const res = http.get(`${BASE_URL}/api/v1/tasks?limit=5`, {
    headers: authHeaders,
    tags: { endpoint: 'task_read' },
  });
  readDuration.add(res.timings.duration);
  const ok = check(res, {
    'task list is 200': (r) => r.status === 200,
    'task list has pagination': (r) => {
      if (r.status !== 200) return false;
      try {
        return Array.isArray(JSON.parse(r.body).tasks);
      } catch {
        return false;
      }
    },
  });
  readFailed.add(!ok);
}

export default function (data) {
  submitTask(data.runId);
  if (READ_EVERY > 0 && __ITER % READ_EVERY === 0) {
    readTasks();
  }
  sleep(Number(__ENV.SLEEP || 0.4));
}

function summaryText(data) {
  const m = data.metrics;
  const line = (name, value) => `  ${name.padEnd(26)} ${value}`;
  return [
    'soak summary',
    line('run_id', data.setup_data?.runId ?? 'unknown'),
    line('http_reqs', m.http_reqs?.values?.count ?? 0),
    line('http_req_failed', `${((m.http_req_failed?.values?.rate ?? 0) * 100).toFixed(2)}%`),
    line('http_req_duration p95', `${(m.http_req_duration?.values?.['p(95)'] ?? 0).toFixed(1)} ms`),
    line('http_req_duration p99', `${(m.http_req_duration?.values?.['p(99)'] ?? 0).toFixed(1)} ms`),
    line('task_submitted', m.task_submitted?.values?.count ?? 0),
    line('task_submit_failed', `${((m.task_submit_failed?.values?.rate ?? 0) * 100).toFixed(2)}%`),
    line('task_read_failed', `${((m.task_read_failed?.values?.rate ?? 0) * 100).toFixed(2)}%`),
    line('iterations', m.iterations?.values?.count ?? 0),
    line('vus_max', m.vus_max?.values?.max ?? 0),
  ].join('\n');
}

export function handleSummary(data) {
  const out = [];
  if (__ENV.OUT_DIR) {
    out.push([`${__ENV.OUT_DIR}/soak-summary.json`, JSON.stringify(data, null, 2)]);
  }
  const runId = data.setup_data?.runId;
  const next = runId
    ? `\nverify completion: python3 tests/load/verify_soak.py --summary <OUT_DIR>/soak-summary.json\n` +
      `  (or --run-id ${runId} --expected ${data.metrics.task_submitted?.values?.count ?? 0})\n`
    : '';
  return Object.fromEntries([
    ...out,
    ['stdout', `${summaryText(data)}\n${next}`],
  ]);
}
