# Traffic limits

The geocoder is public and unauthenticated, so a traffic spike or an abusive client could run up the Workers and R2
bill. Two limits in the Worker bound the part of the bill that grows with R2 reads. A third, outside the Worker, bounds
the rest (see [What is not bounded](#what-is-not-bounded)).

| limit | what it caps | where it is enforced |
| --- | --- | --- |
| per-client rate limit | uncached `/v1/*` requests per client IP | Workers Rate Limiting binding `RATE_LIMITER` |
| daily R2 read budget | R2 reads (Class B operations) per UTC day, all clients together | Durable Object `BudgetCounter`, binding `BUDGET` |

Both apply only to requests the response cache did not answer. `/v1/*` responses are cached for a day by Hono's
`cache()` middleware (`worker/src/index.js`); both limits sit after it in each route, so a cached response is served
without consuming the rate limit, without counting toward the budget, and while the budget is used up. `/`, `/health`
and the cached `/v1/usage` are never limited. A 429 or 503 is never stored in the response cache (only a 200 is, and
these carry `Cache-Control: no-store`).

## Defaults and where to change them

| setting | default | where |
| --- | --- | --- |
| requests per client per period | 60 | `ratelimits[0].simple.limit` in `worker/wrangler.jsonc` |
| period | 10 seconds (the binding allows only 10 or 60) | `ratelimits[0].simple.period` in `worker/wrangler.jsonc` |
| daily R2 read budget | `"1000000"`; `"0"`, empty or the var removed disables the budget (the Durable Object is then never called) | var `DAILY_R2_READ_BUDGET` in `worker/wrangler.jsonc` |
| flush every | 10 s or 200 reads, whichever first (never more often than 1 s) | `FLUSH_INTERVAL_MS`, `FLUSH_READS`, `MIN_FLUSH_GAP_MS` in `worker/src/meter.js` |
| re-check while over budget | 30 s | `RECHECK_MS` in `worker/src/meter.js` |
| `Retry-After` on a 503 | seconds to UTC midnight, at most 3600 | `MAX_RETRY_AFTER_S` in `worker/src/meter.js` |
| `Retry-After` on a 429 | 10 | `RATE_LIMIT_RETRY_AFTER` in `worker/src/ratelimit.js` (keep equal to the period) |

The binding's limit and period are not variables: Cloudflare reads them from the config at deploy time, so changing
them means editing `wrangler.jsonc` and running `wrangler deploy`. 60 per 10 s leaves room for type-ahead with a
200 ms debounce, which peaks near 50 requests per 10 s. The budget can be changed the same way; isolates that are over
budget notice within about 30 seconds of the new deploy.

## Per-client rate limit

`worker/src/ratelimit.js`. The key is the `CF-Connecting-IP` header; requests without one share the key `unknown`. The
Cloudflare docs describe the binding as approximate and eventually consistent, counted separately in each Cloudflare
location, so a client that reaches several locations can exceed the limit somewhat, and one NAT'd address (an office, a
mobile carrier) shares one allowance. The Cloudflare docs also advise against IP addresses as keys for exactly this
reason; here it is the only identity available. The limiter fails open: with no binding, or if `limit()` throws, the
request goes through.

## Daily R2 read budget

`worker/src/meter.js` (isolate side) and `worker/src/budget.js` (the Durable Object).

- `edgecache.js` calls `countRead()` for every read that really goes to R2 (a Cache API hit is not a read). `budgetGate`
  counts each uncached `/v1/geocode` and `/v1/reverse` request.
- The request path never waits for the Durable Object. The isolate keeps its counts in memory and flushes them in
  `ctx.waitUntil` when 10 s have passed since the last flush or 200 reads are pending. The Durable Object adds them to
  today's row (one SQLite row per UTC day, rows older than 62 days are deleted) and replies with today's totals and
  whether the budget is used up.
- When the reply says the budget is used up, the isolate remembers "over budget until the next UTC midnight" as a plain
  number, and uncached `/v1/geocode` and `/v1/reverse` requests get a 503 without touching R2. While over budget it asks
  again every 30 s (one Durable Object call), so a raised budget takes effect within about a minute of deploying it.
  Isolates that are not over budget learn it at their next flush, at most 10 s later.
- Everything fails open. A Durable Object error or a flush that takes more than 3 s is logged and ignored; the counts
  are kept and sent with the next flush. Nothing at module level is a pending promise (a project rule: a promise owned
  by an aborted request never settles).

### Worst-case overshoot

The cap is approximate. An isolate reports at most 10 s or 200 reads late, so with N isolates that are serving traffic
when the budget runs out:

- reads still unreported when the Durable Object crosses the budget: at most about N x 200, plus the reads of requests
  in flight (a lookup makes 1 to 2 reads, 3 or 4 on a new isolate);
- reads made before every isolate has learned the answer: each isolate learns it at its next flush, at most 10 s plus
  the 3 s flush timeout later, so at most the global read rate times about 13 s.

For example 1,000 busy isolates overshoot by at most about 250,000 reads, 25 % of one day's budget, or $0.09 at the
price below. The opposite error also exists: an idle isolate that is evicted loses up to 199 unreported reads, so the
count can also be a little low. Doing better would put a Durable Object call on the request path, which this design
deliberately avoids.

## What clients see

Both errors are a GeoJSON FeatureCollection with no features and an `error` member (like the Worker's other errors),
`Cache-Control: no-store` and the normal CORS headers:

| status | when | `Retry-After` |
| --- | --- | --- |
| 429 | the client IP is over its rate limit | 10 |
| 503 | the daily budget is used up | seconds until UTC midnight, at most 3600 |

The playground shows the `error` text for any non-2xx response, so it displays both messages as they are. No
`RateLimit-*` headers are sent: the standard for them is still an IETF draft and the binding does not expose its
counters, so there is nothing cheap and accurate to report.

## Usage endpoint

`GET /v1/usage` returns today's (UTC) totals as JSON, cached for 60 s and rate limited like the lookups but never
refused for the budget:

```json
{"enabled":true,"day":"2026-12-17","r2Reads":8,"uncachedRequests":44,"budget":100000,"overBudget":false,"resetsAt":"2026-12-18T00:00:00.000Z"}
```

The totals trail the real ones by up to one flush interval of traffic per isolate. With the budget disabled (or no
`BUDGET` binding) it returns `{"enabled":false,"budget":0}` and counts nothing. `/health` stays trivial and uncounted.

## Cost arithmetic

Prices read on 2026-12-16 from
[Workers pricing](https://developers.cloudflare.com/workers/platform/pricing/),
[R2 pricing](https://developers.cloudflare.com/r2/pricing/) and
[Durable Objects pricing](https://developers.cloudflare.com/durable-objects/platform/pricing/). Re-check them before
relying on the numbers.

| item | Workers Free | Workers Paid |
| --- | --- | --- |
| Worker requests | 100,000 per day | 10 million per month included, then $0.30 per million |
| Worker CPU time | 10 ms per invocation | 30 million ms per month included, then $0.02 per million ms |
| R2 Class B (reads), Standard | 10 million per month free | 10 million per month free, then $0.36 per million |
| R2 egress | free | free |
| Durable Object requests | (free-tier daily limits apply) | 1 million per month included, then $0.15 per million |
| Durable Object rows written | 100,000 per day | 50 million per month included, then $1.00 per million |

The Workers Paid plan has a $5 per month minimum. The geocoder makes no R2 writes (Class A) per request.

**R2 reads, bounded by the budget.** At the default 1,000,000 reads per day the most R2 can charge in a 31-day month
is 31,000,000 reads. 10,000,000 are free, so 21,000,000 x $0.36 per million = **$7.56 per month**, plus the overshoot
above (about $0.09 per 250,000 reads, once per day at worst, about $2.80 per month in the extreme example). R2 storage
(about 10 GB of blobs, $0.0185 per GB-month after 10 GB free) is a fixed cost that the traffic does not change.

**Durable Object, bounded by flush frequency.** An isolate flushes at most once per 10 s while it has counts, so an
isolate that is busy all day makes at most 8,640 calls per day. 100 busy isolates make at most 26 million calls per
month: (26 - 1) x $0.15 = about $3.75, and about 1 to 3 rows written per call stays inside the 50 million included. The
typical case is a handful of isolates and costs nothing. The database is a few rows (tens of KB).

## What is not bounded

- **Worker invocations.** Cloudflare bills every invocation, including one that answers 429 or 503, and cached
  responses and `/`. Past the 10 million included per month a request costs $0.30 per million plus the CPU time (a
  429 or a cache hit takes about a millisecond, about $0.02 per million), so roughly $0.32 per million requests, or
  $32 for each further 100 million. A flood of 1,000 requests per second for a month is about 2.6 billion requests,
  about $800. The Worker cannot stop this because by the time it runs the invocation is already billed.
- Requests answered by Cloudflare before they reach the Worker (a WAF block) are not billed as Worker requests, so the
  complement is a WAF rule. Both steps below are manual and not done by this repository.

### Recommended: a WAF rate limiting rule on the mapki.com zone

Dashboard, the mapki.com zone, Security, Security rules, Create rule, Rate limiting rule. The Free plan allows 1 rule
with a 10 s counting period and a 10 s mitigation timeout, counting by IP (per the
[rate limiting rules docs](https://developers.cloudflare.com/waf/rate-limiting-rules/), read 2026-12-16). Suggested
rule:

- Expression (edit as an expression): `(http.host eq "geocoder.mapki.com" and starts_with(http.request.uri.path, "/v1/"))`
- Characteristics: IP. Period: 10 seconds. Requests: 150. Action: Block, duration 10 seconds.

The WAF counts every request, including cached ones, which the Worker's limit does not, so the threshold is higher
than the Worker's 60 per 10 s. Pro and Business plans allow longer periods and mitigation timeouts (for example a 1
hour block for a client that keeps hitting the limit).

### Recommended: a usage notification

Dashboard, Notifications, Add, choose the usage based billing notification (the name can differ by account type; this
step was not checked against the docs) and set thresholds for Workers requests and R2 operations. It warns of a spike
the limits above do not cover. No repository change creates or needs it.

## First deploy

`wrangler deploy` applies the migration `v1` (`new_sqlite_classes: ["BudgetCounter"]`), which creates the Durable Object
namespace; nothing else has to be created. The rate limiter's `namespace_id` ("4210") only has to be a string integer
unique in the account; change it if another Worker in the account already uses it. Counting starts from zero. The
`migrations` array is the older way to declare a Durable Object class; Cloudflare's current docs prefer an `exports`
block, but both work and a Worker cannot use both.
