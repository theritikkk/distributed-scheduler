import type { LimitDecision, RateLimiter } from './types';

/** FNV-1a 32-bit hash; stable across processes and cheap to compute. */
export function shardHash(value: string): number {
  let hash = 0x811c9dc5;
  for (let i = 0; i < value.length; i += 1) {
    hash ^= value.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return hash >>> 0;
}

/**
 * Spread one logical limiter across N shared buckets. Each shard has
 * capacity/N and refill/N and is stored under `${bucketPrefix}:shard:${i}`.
 *
 * The caller's key (for example a hash of the client address) only chooses
 * the shard: a client always lands on the same shard, different clients are
 * spread across shards, and every client that maps to a shard draws from the
 * same bucket. The sum of all shards therefore bounds total traffic at the
 * configured capacity, and one client is bounded at capacity/N.
 *
 * The reported remaining count is the selected shard's remaining count, which
 * is conservative because other shards may still have tokens.
 */
export class ShardedRateLimiter implements RateLimiter {
  constructor(
    private readonly shards: RateLimiter[],
    private readonly totalCapacity: number,
    private readonly bucketPrefix: string,
    private readonly hash: (value: string) => number = shardHash,
  ) {
    if (shards.length === 0) {
      throw new Error('ShardedRateLimiter requires at least one shard');
    }
    if (!bucketPrefix) {
      throw new Error('ShardedRateLimiter requires a bucket prefix');
    }
  }

  get shardCount(): number {
    return this.shards.length;
  }

  /** Index of the shard that serves this routing key. */
  shardFor(routingKey: string): number {
    return this.hash(routingKey) % this.shards.length;
  }

  async consume(routingKey: string, cost = 1): Promise<LimitDecision> {
    const index = this.shardFor(routingKey);
    const decision = await this.shards[index].consume(
      `${this.bucketPrefix}:shard:${index}`,
      cost,
    );
    return {
      ...decision,
      limit: this.totalCapacity,
    };
  }
}
