// Traffic limits, part 2: the isolate side of the global daily R2-read budget. The counters live in one Durable Object (budget.js).
//
// The request path never waits for the Durable Object. Each isolate counts R2 reads and uncached requests in memory (plain
// numbers, no promises at module level: see the rule in index.js) and flushes them in ctx.waitUntil, at most once per
// FLUSH_INTERVAL_MS or once FLUSH_READS reads are pending, whichever comes first (never more often than MIN_FLUSH_GAP_MS). The
// reply carries today's totals and says whether the budget is used up. Once over budget the isolate remembers "over until <time>"
// (a number), refuses uncached /v1 requests with a 503 until then, and asks again every RECHECK_MS so a raised budget takes
// effect quickly. The memory expires at the next UTC midnight, when the Durable Object starts a new day.
//
// Everything fails open: no binding, no budget, a throwing or slow Durable Object never blocks or fails a request.
import { limitResponse } from './ratelimit.js';

export const FLUSH_INTERVAL_MS = 10_000; // flush at most this long after the first unflushed count
export const FLUSH_READS = 200;          // or as soon as this many reads are pending
export const MIN_FLUSH_GAP_MS = 1_000;   // but never more often than this (a Durable Object that fails is not hammered)
export const RECHECK_MS = 30_000;        // while over budget, ask again this often
export const FLUSH_TIMEOUT_MS = 3_000;   // a flush that takes longer is abandoned (its counts go back to the pending ones)
export const MAX_RETRY_AFTER_S = 3_600;  // Retry-After on a 503 is capped at this

let reads = 0, requests = 0; // pending, not yet sent
let lastFlush = 0;           // ms epoch of the last flush attempt
let flushStartedAt = 0;      // ms epoch while a flush is in flight, else 0 (a number, never a promise)
let overUntil = 0;           // ms epoch: refuse uncached requests until then (0: not over budget)

/** One R2 read happened (called by edgecache.js for every read that really went to R2). */
export const countRead = () => { reads++; };

/** The configured daily budget in reads, 0 when disabled (var unset, "0" or not a positive number). */
export function budgetOf(env) {
  const n = Number(env && env.DAILY_R2_READ_BUDGET);
  return Number.isFinite(n) && n >= 1 ? Math.floor(n) : 0;
}

const nextUtcMidnight = (now) => { const d = new Date(now); return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + 1); };

async function flush(env, now) {
  const r = reads, q = requests;
  reads = 0; requests = 0; lastFlush = now; flushStartedAt = now;
  let timer;
  try {
    const stub = env.BUDGET.get(env.BUDGET.idFromName('global'));
    const timeout = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('budget flush timed out')), FLUSH_TIMEOUT_MS); });
    const reply = await Promise.race([stub.record(r, q), timeout]);
    overUntil = reply && reply.over ? nextUtcMidnight(Date.now()) : 0;
  } catch (e) {
    reads += r; requests += q; // not lost: sent with the next flush
    console.warn('budget flush failed, failing open', e instanceof Error ? e.message : e);
  } finally {
    clearTimeout(timer);
    flushStartedAt = 0;
  }
}

// Starts a flush in ctx.waitUntil when one is due. Never awaited by the request.
function maybeFlush(c, now) {
  if (flushStartedAt && now - flushStartedAt < 2 * FLUSH_TIMEOUT_MS) return; // one in flight (a stale flag is ignored)
  const since = now - lastFlush;
  if (since < MIN_FLUSH_GAP_MS) return;
  const pending = reads > 0 || requests > 0;
  const due = overUntil > now ? since >= RECHECK_MS : pending && (since >= FLUSH_INTERVAL_MS || reads >= FLUSH_READS);
  if (!due) return;
  try { c.executionCtx.waitUntil(flush(c.env, now)); } catch { /* no usable ctx: skip */ }
}

/** Hono middleware, after cache() and rateLimit: 503 while over budget, else counts the request and lets it through. */
export async function budgetGate(c, next) {
  if (!budgetOf(c.env) || !c.env.BUDGET) return next();
  const now = Date.now();
  if (overUntil > now) {
    maybeFlush(c, now);
    const retry = Math.max(1, Math.min(MAX_RETRY_AFTER_S, Math.ceil((nextUtcMidnight(now) - now) / 1000)));
    return limitResponse(c, 503, 'the daily request budget of this service is used up, try again later', retry);
  }
  overUntil = 0;
  requests++;
  maybeFlush(c, now);
  try {
    await next();
  } finally {
    maybeFlush(c, Date.now()); // the reads this request made may have reached FLUSH_READS
  }
}
