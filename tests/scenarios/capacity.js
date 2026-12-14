// Constant-arrival-rate task submission for capacity.py.
// Env: BASE_URL, TOKEN, RATE (tasks/s), DURATION (e.g. 60s), RUN_ID.
import http from 'k6/http';
import { check } from 'k6';

export const options = {
  scenarios: {
    submit: {
      executor: 'constant-arrival-rate',
      rate: Number(__ENV.RATE || 20),
      timeUnit: '1s',
      duration: __ENV.DURATION || '60s',
      preAllocatedVUs: 50,
      maxVUs: 200,
    },
  },
  summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'p(99)', 'max'],
};

export default function () {
  const res = http.post(
    `${__ENV.BASE_URL}/api/v1/tasks`,
    JSON.stringify({
      task_name: `capacity-${__ENV.RUN_ID}-${__VU}-${__ITER}`,
      command_payload: { command: 'true' },
      schedule_type: 'one-time',
      next_execution_time: new Date().toISOString(),
    }),
    {
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${__ENV.TOKEN}`,
      },
    },
  );
  check(res, { created: (r) => r.status === 201 });
}
