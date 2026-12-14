import { describe, expect, it } from 'vitest';
import {
  CommandPayloadError,
  MAX_ARGV_ITEMS,
  HTTP_LIMITS,
  commandArgv,
  httpHostAllowed,
  validateCommandPayload,
  validateHttpSpec,
} from '../src/commandPayload';

describe('commandArgv', () => {
  it('splits a command string on whitespace without shell parsing', () => {
    expect(commandArgv({ command: '  echo a   "b c" ' })).toEqual([
      'echo',
      'a',
      '"b',
      'c"',
    ]);
  });

  it('uses argv as given, keeping arguments that contain spaces', () => {
    expect(commandArgv({ argv: ['printf', '%s\n', 'two words'] })).toEqual([
      'printf',
      '%s\n',
      'two words',
    ]);
  });

  it.each([
    [{}],
    [{ command: '' }],
    [{ command: '   ' }],
    [{ command: 5 }],
    [{ argv: [] }],
    [{ argv: 'echo hi' }],
    [{ argv: ['echo', 3] }],
    [{ argv: [' '] }],
    [{ argv: Array.from({ length: MAX_ARGV_ITEMS + 1 }, () => 'x') }],
    [{ command: 'echo hi', argv: ['echo', 'hi'] }],
    [{ command: 'echo hi', http: { url: 'https://x/' } }],
    [null],
    [['echo']],
  ])('rejects %j', (payload) => {
    expect(() => commandArgv(payload)).toThrow(CommandPayloadError);
  });
});

describe('validateCommandPayload', () => {
  it('allows everything when the allowlist is empty', () => {
    expect(() => validateCommandPayload({ command: 'anything' }, [])).not.toThrow();
  });

  it('matches the first argument exactly against the allowlist', () => {
    const allow = ['echo', '/usr/bin/printf'];
    expect(() => validateCommandPayload({ command: 'echo hi' }, allow)).not.toThrow();
    expect(() =>
      validateCommandPayload({ argv: ['/usr/bin/printf', 'x'] }, allow),
    ).not.toThrow();
    for (const payload of [
      { command: '/tmp/evil/echo hi' },
      { command: 'printf x' },
      { argv: ['rm', '-rf', '/'] },
    ]) {
      expect(() => validateCommandPayload(payload, allow)).toThrow(
        /COMMAND_ALLOWLIST/,
      );
    }
  });
});

describe('HTTP tasks', () => {
  const on = { enabled: true, allowedHosts: [] as string[] };

  it('are refused while HTTP_TASKS_ENABLED is off', () => {
    expect(() =>
      validateCommandPayload({ http: { url: 'https://example.com/' } }, [], {
        enabled: false,
        allowedHosts: [],
      }),
    ).toThrow(/HTTP_TASKS_ENABLED/);
  });

  it('accept a valid spec and ignore COMMAND_ALLOWLIST', () => {
    expect(() =>
      validateCommandPayload(
        {
          http: {
            url: 'https://example.com/hook?x=1',
            method: 'put',
            headers: { 'X-Team': 'ops' },
            json: { k: 'v' },
            timeout_sec: 30,
          },
        },
        ['echo'],
        on,
      ),
    ).not.toThrow();
  });

  it('check the host against HTTP_TASK_ALLOWED_HOSTS', () => {
    const policy = { enabled: true, allowedHosts: ['api.example.com', '*.hooks.example.com'] };
    expect(() =>
      validateCommandPayload({ http: { url: 'https://api.example.com/' } }, [], policy),
    ).not.toThrow();
    expect(() =>
      validateCommandPayload({ http: { url: 'https://a.hooks.example.com/' } }, [], policy),
    ).not.toThrow();
    expect(() =>
      validateCommandPayload({ http: { url: 'https://evil.com/' } }, [], policy),
    ).toThrow(/HTTP_TASK_ALLOWED_HOSTS/);
  });

  it.each([
    ['api.example.com', [], true],
    ['API.example.com.', ['api.example.com'], true],
    ['a.example.com', ['*.example.com'], true],
    ['example.com', ['*.example.com'], false],
    ['badexample.com', ['*.example.com'], false],
  ])('httpHostAllowed(%s, %j) is %s', (host, allowed, ok) => {
    expect(httpHostAllowed(host, allowed as string[])).toBe(ok);
  });

  it.each([
    ['not an object', 'must be an object'],
    [{}, 'http.url'],
    [{ url: 'nope' }, 'not a valid URL'],
    [{ url: 'ftp://x/' }, 'http or https'],
    [{ url: 'https://user:pw@x/' }, 'credentials'],
    [{ url: 'https://x/#frag' }, 'fragment'],
    [{ url: 'https://x/', method: 'TRACE' }, 'http.method'],
    [{ url: 'https://x/', headers: { Host: 'y' } }, 'set by the scheduler'],
    [{ url: 'https://x/', headers: { 'X-Scheduler-Attempt': '9' } }, 'set by the scheduler'],
    [{ url: 'https://x/', headers: { 'Bad Name': 'v' } }, 'invalid header name'],
    [{ url: 'https://x/', headers: { X: 'a\r\nb' } }, 'invalid value'],
    [{ url: 'https://x/', body: 'a', json: {} }, 'not both'],
    [{ url: 'https://x/', method: 'GET', body: 'a' }, 'cannot have a body'],
    [{ url: 'https://x/', body: 'a'.repeat(HTTP_LIMITS.maxBodyBytes + 1) }, 'at most'],
    [{ url: 'https://x/', timeout_sec: 0 }, 'timeout_sec'],
    [{ url: 'https://x/', timeout_sec: 1.5 }, 'timeout_sec'],
    [{ url: 'https://x/', extra: 1 }, 'unknown http fields'],
  ])('reject %j', (spec, message) => {
    expect(() => validateHttpSpec(spec, [])).toThrow(message);
  });
});
