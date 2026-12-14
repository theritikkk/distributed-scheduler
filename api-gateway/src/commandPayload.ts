import { config } from './config';

/** Upper bound on argv length; the 10 kB body limit already caps total size. */
export const MAX_ARGV_ITEMS = 64;

/** Limits for HTTP tasks; worker/http_task.py applies the same ones. */
export const HTTP_LIMITS = {
  maxUrlLength: 2048,
  maxHeaders: 32,
  maxHeaderValue: 4096,
  maxBodyBytes: 8192,
  maxTimeoutSec: 300,
} as const;

const HTTP_METHODS = new Set(['GET', 'POST', 'PUT', 'PATCH', 'DELETE']);
const HTTP_FIELDS = new Set(['url', 'method', 'headers', 'body', 'json', 'timeout_sec']);
const RESERVED_HEADERS = new Set([
  'host',
  'content-length',
  'transfer-encoding',
  'connection',
  'idempotency-key',
  'user-agent',
]);
const HEADER_NAME = /^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/;

export class CommandPayloadError extends Error {}

export interface HttpTaskPolicy {
  enabled: boolean;
  allowedHosts: string[];
}

function asObject(payload: unknown, what: string): Record<string, unknown> {
  if (payload === null || typeof payload !== 'object' || Array.isArray(payload)) {
    throw new CommandPayloadError(`${what} must be an object`);
  }
  return payload as Record<string, unknown>;
}

function payloadForms(body: Record<string, unknown>): string[] {
  return ['command', 'argv', 'http'].filter((key) => body[key] !== undefined);
}

/**
 * Return the argument list the worker will run for this `command_payload`.
 *
 * - `{ "argv": ["prog", "an argument with spaces"] }` is used as given.
 * - `{ "command": "prog a b" }` is split on whitespace; no shell, no quoting.
 *
 * The worker applies the same rules (worker/main.py `command_argv`), so a
 * payload accepted here runs there.
 */
export function commandArgv(payload: unknown): string[] {
  const body = asObject(payload, 'command_payload');
  const forms = payloadForms(body);
  if (forms.length > 1) {
    throw new CommandPayloadError(
      'command_payload must contain only one of command, argv or http',
    );
  }

  if (body.argv !== undefined) {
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
      'command_payload needs a non-empty command string, an argv array or an http object',
    );
  }
  return body.command.trim().split(/\s+/);
}

/** True when `host` matches the allowlist; empty allows any host. */
export function httpHostAllowed(host: string, allowed: string[]): boolean {
  if (allowed.length === 0) {
    return true;
  }
  const name = host.toLowerCase().replace(/\.$/, '');
  return allowed.some((entry) =>
    entry.startsWith('*.')
      ? name.endsWith(entry.slice(1)) && name !== entry.slice(2)
      : name === entry,
  );
}

/**
 * Validate an HTTP task spec (`command_payload.http`). Mirrors
 * worker/http_task.py `parse_spec`; the worker also refuses non-public
 * addresses after DNS resolution, which the API cannot check.
 */
export function validateHttpSpec(spec: unknown, allowedHosts: string[]): void {
  const http = asObject(spec, 'http');
  const unknown = Object.keys(http).filter((key) => !HTTP_FIELDS.has(key));
  if (unknown.length > 0) {
    throw new CommandPayloadError(`unknown http fields: ${unknown.sort().join(', ')}`);
  }

  const rawUrl = http.url;
  if (typeof rawUrl !== 'string' || !rawUrl || rawUrl.length > HTTP_LIMITS.maxUrlLength) {
    throw new CommandPayloadError(
      `http.url must be a string of 1-${HTTP_LIMITS.maxUrlLength} characters`,
    );
  }
  let url: URL;
  try {
    url = new URL(rawUrl);
  } catch {
    throw new CommandPayloadError('http.url is not a valid URL');
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new CommandPayloadError('http.url must use http or https');
  }
  if (url.username || url.password) {
    throw new CommandPayloadError('http.url must not contain credentials');
  }
  if (url.hash || rawUrl.includes('#')) {
    throw new CommandPayloadError('http.url must not contain a fragment');
  }
  const host = url.hostname.replace(/^\[|\]$/g, '');
  if (!host) {
    throw new CommandPayloadError('http.url must include a host');
  }
  if (!httpHostAllowed(host, allowedHosts)) {
    throw new CommandPayloadError(`host ${host} is not in HTTP_TASK_ALLOWED_HOSTS`);
  }

  const method = http.method ?? 'POST';
  if (typeof method !== 'string' || !HTTP_METHODS.has(method.toUpperCase())) {
    throw new CommandPayloadError(
      `http.method must be one of ${[...HTTP_METHODS].sort().join(', ')}`,
    );
  }

  const headers = http.headers ?? {};
  if (
    headers === null ||
    typeof headers !== 'object' ||
    Array.isArray(headers) ||
    Object.keys(headers).length > HTTP_LIMITS.maxHeaders
  ) {
    throw new CommandPayloadError(
      `http.headers must be an object with at most ${HTTP_LIMITS.maxHeaders} entries`,
    );
  }
  for (const [name, value] of Object.entries(headers as Record<string, unknown>)) {
    if (!HEADER_NAME.test(name)) {
      throw new CommandPayloadError(`invalid header name: ${name}`);
    }
    const lowered = name.toLowerCase();
    if (RESERVED_HEADERS.has(lowered) || lowered.startsWith('x-scheduler-')) {
      throw new CommandPayloadError(`header ${name} is set by the scheduler`);
    }
    if (
      typeof value !== 'string' ||
      value.length > HTTP_LIMITS.maxHeaderValue ||
      /[\r\n\0]/.test(value)
    ) {
      throw new CommandPayloadError(`invalid value for header ${name}`);
    }
  }

  if (http.body !== undefined && http.json !== undefined) {
    throw new CommandPayloadError('use either http.body or http.json, not both');
  }
  let bodyBytes = 0;
  if (http.json !== undefined) {
    bodyBytes = Buffer.byteLength(JSON.stringify(http.json));
  } else if (http.body !== undefined) {
    if (typeof http.body !== 'string') {
      throw new CommandPayloadError('http.body must be a string');
    }
    bodyBytes = Buffer.byteLength(http.body);
  }
  if (bodyBytes > HTTP_LIMITS.maxBodyBytes) {
    throw new CommandPayloadError(
      `http body must be at most ${HTTP_LIMITS.maxBodyBytes} bytes`,
    );
  }
  const upper = method.toUpperCase();
  if (bodyBytes > 0 && (upper === 'GET' || upper === 'DELETE')) {
    throw new CommandPayloadError(`http.method ${upper} cannot have a body`);
  }

  const timeout = http.timeout_sec;
  if (
    timeout !== undefined &&
    (typeof timeout !== 'number' ||
      !Number.isInteger(timeout) ||
      timeout < 1 ||
      timeout > HTTP_LIMITS.maxTimeoutSec)
  ) {
    throw new CommandPayloadError(
      `http.timeout_sec must be an integer from 1 to ${HTTP_LIMITS.maxTimeoutSec}`,
    );
  }
}

/**
 * Validate a payload: a command is checked against COMMAND_ALLOWLIST (empty
 * allows every executable); an HTTP task against HTTP_TASKS_ENABLED and
 * HTTP_TASK_ALLOWED_HOSTS.
 */
export function validateCommandPayload(
  payload: unknown,
  allowlist: string[] = config.commandAllowlist,
  http: HttpTaskPolicy = {
    enabled: config.httpTasksEnabled,
    allowedHosts: config.httpTaskAllowedHosts,
  },
): void {
  const body = asObject(payload, 'command_payload');
  if (body.http !== undefined && payloadForms(body).length === 1) {
    if (!http.enabled) {
      throw new CommandPayloadError('HTTP tasks are disabled (HTTP_TASKS_ENABLED=false)');
    }
    validateHttpSpec(body.http, http.allowedHosts);
    return;
  }
  const argv = commandArgv(payload);
  if (allowlist.length > 0 && !allowlist.includes(argv[0])) {
    throw new CommandPayloadError(
      `executable "${argv[0]}" is not in COMMAND_ALLOWLIST`,
    );
  }
}
