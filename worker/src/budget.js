// The global daily budget counter: one SQLite-backed Durable Object (binding BUDGET, class BudgetCounter, instance name
// "global"). It keeps, per UTC day, the R2 reads and the uncached requests that isolates report (meter.js), and says whether
// today's R2-read budget (var DAILY_R2_READ_BUDGET) is used up. It is called by isolates in the background, never per request.
import { DurableObject } from 'cloudflare:workers';
import { budgetOf } from './meter.js';

const KEEP_DAYS = 62;
const MAX_REPORT = 1e9; // sanity bound on one report
const count = (n) => (Number.isFinite(n) && n > 0 ? Math.min(Math.floor(n), MAX_REPORT) : 0);
const utcDay = (t = Date.now()) => new Date(t).toISOString().slice(0, 10);

export class BudgetCounter extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.sql = ctx.storage.sql;
    ctx.blockConcurrencyWhile(async () => {
      this.sql.exec('CREATE TABLE IF NOT EXISTS daily (day TEXT PRIMARY KEY, reads INTEGER NOT NULL DEFAULT 0, requests INTEGER NOT NULL DEFAULT 0)');
    });
  }

  // Today's totals and the budget state. `over` is true once today's reads reach the budget (never when the budget is 0 = off).
  #state(day) {
    const row = this.sql.exec('SELECT reads, requests FROM daily WHERE day = ?', day).toArray()[0];
    const reads = row ? row.reads : 0, requests = row ? row.requests : 0, budget = budgetOf(this.env);
    return { day, reads, requests, budget, over: budget > 0 && reads >= budget };
  }

  /** Adds an isolate's pending counts to today (zeros are a plain check) and returns the totals. */
  record(reads, requests) {
    const day = utcDay(), r = count(reads), q = count(requests);
    if (r > 0 || q > 0) {
      this.sql.exec('INSERT INTO daily (day, reads, requests) VALUES (?, ?, ?) ON CONFLICT(day) DO UPDATE SET reads = reads + excluded.reads, requests = requests + excluded.requests', day, r, q);
      this.sql.exec('DELETE FROM daily WHERE day < ?', utcDay(Date.now() - KEEP_DAYS * 86400000));
    }
    return this.#state(day);
  }

  /** Today's totals without changing anything (for /v1/usage). */
  usage() {
    return this.#state(utcDay());
  }
}
