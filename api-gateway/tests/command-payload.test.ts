import { describe, expect, it } from 'vitest';
import {
  CommandPayloadError,
  MAX_ARGV_ITEMS,
  commandArgv,
  validateCommandPayload,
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
