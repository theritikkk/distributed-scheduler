import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { declareTopology } from '../src/queue';

// Shared with coordinator/internal/queue/topology.py and worker/rabbit_topology.py
// through tests/topology/test_queue_topology.py.
const expected = JSON.parse(
  readFileSync(
    resolve(__dirname, '../../tests/topology/expected-topology.json'),
    'utf8',
  ),
);

class RecordingChannel {
  exchanges: Record<string, { type: string; durable: boolean }> = {};
  queues: Record<string, { durable: boolean; arguments: Record<string, unknown> }> = {};
  bindings: string[][] = [];

  async assertExchange(
    name: string,
    type: string,
    options: { durable?: boolean } = {},
  ) {
    this.exchanges[name] = { type, durable: Boolean(options.durable) };
    return { exchange: name };
  }

  async assertQueue(
    name: string,
    options: { durable?: boolean; arguments?: Record<string, unknown> } = {},
  ) {
    this.queues[name] = {
      durable: Boolean(options.durable),
      arguments: { ...(options.arguments ?? {}) },
    };
    return { queue: name, messageCount: 0, consumerCount: 0 };
  }

  async bindQueue(queue: string, exchange: string, routingKey: string) {
    this.bindings.push([queue, exchange, routingKey]);
    return {};
  }
}

describe('declareTopology', () => {
  it.each(['classic', 'quorum'] as const)(
    'matches the shared %s topology definition',
    async (queueType) => {
      const channel = new RecordingChannel();

      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      await declareTopology(channel as any, queueType);

      expect(channel.exchanges).toEqual(expected[queueType].exchanges);
      expect(channel.queues).toEqual(expected[queueType].queues);
      expect([...channel.bindings].sort()).toEqual(
        [...expected[queueType].bindings].sort(),
      );
    },
  );
});
