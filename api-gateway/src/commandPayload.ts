import { config } from './config';

/** Upper bound on argv length; the 10 kB body limit already caps total size. */
export const MAX_ARGV_ITEMS = 64;

export class CommandPayloadError extends Error {}

/**
 * Return the argument list the worker will run for this `command_payload`.
 *
 * - `{ "argv": ["prog", "an argument with spaces"] }` is used as given.
 * - `{ "command": "prog a b" }` is split on whitespace; no shell, no quoting.
 *
 * Exactly one of the two keys must be present. The worker applies the same
 * rules (worker/main.py `command_argv`), so a payload accepted here runs there.
 */
export function commandArgv(payload: unknown): string[] {
  if (payload === null || typeof payload !== 'object' || Array.isArray(payload)) {
    throw new CommandPayloadError('command_payload must be an object');
  }
  const body = payload as Record<string, unknown>;
  const hasArgv = body.argv !== undefined;
  const hasCommand = body.command !== undefined;

  if (hasArgv && hasCommand) {
    throw new CommandPayloadError(
      'command_payload must contain either command or argv, not both',
    );
  }

  if (hasArgv) {
    const argv = body.argv;
    if (
      !Array.isArray(argv) ||
      argv.length === 0 ||
      argv.length > MAX_ARGV_ITEMS ||
      !argv.every((part) => typeof part === 'string') ||
      !(argv[0] as string).trim()
    ) {
      throw new CommandPayloadError(
        `argv must be a non-empty array of at most ${MAX_ARGV_ITEMS} strings`,
      );
    }
    return [...(argv as string[])];
  }

  if (typeof body.command !== 'string' || !body.command.trim()) {
    throw new CommandPayloadError(
      'command_payload needs a non-empty command string or an argv array',
    );
  }
  return body.command.trim().split(/\s+/);
}

/**
 * Validate a payload and check its executable against COMMAND_ALLOWLIST.
 * An empty allowlist allows every executable.
 */
export function validateCommandPayload(
  payload: unknown,
  allowlist: string[] = config.commandAllowlist,
): void {
  const argv = commandArgv(payload);
  if (allowlist.length > 0 && !allowlist.includes(argv[0])) {
    throw new CommandPayloadError(
      `executable "${argv[0]}" is not in COMMAND_ALLOWLIST`,
    );
  }
}
