// Traffic limits, part 1: a per-client rate limit (Workers Rate Limiting binding, `ratelimits` in wrangler.jsonc).
//
// Middleware for /v1/* that sits AFTER Hono's cache() middleware in each route's chain, so a request answered from the response
// cache never reaches it and never consumes the limit. Only a 200 is stored by cache() and these error responses carry
// Cache-Control: no-store, so a 429 is never cached.
//
// The limit itself (requests and period) is fixed in wrangler.jsonc (ratelimits[].simple); the binding allows a period of 10 or
// 60 seconds only. It is approximate and counted per Cloudflare location. Fails open: no binding, or a binding that throws,
// lets the request through.

// What Retry-After says on a 429: the binding's period in wrangler.jsonc (10 s).
export const RATE_LIMIT_RETRY_AFTER = 10;

/** A GeoJSON FeatureCollection with an `error` member, like the Worker's other errors, never cached. CORS headers come from the cors() middleware. */
export function limitResponse(c, status, error, retryAfter) {
  c.header('Retry-After', String(retryAfter));
  c.header('Cache-Control', 'no-store');
  return c.body(JSON.stringify({ type: 'FeatureCollection', features: [], error }), status, { 'Content-Type': 'application/geo+json' });
}

/** The client key: CF-Connecting-IP; requests without one share a key. */
export const clientKey = (c) => c.req.header('CF-Connecting-IP') || 'unknown';

/** Hono middleware: 429 when this client is over its limit. */
export async function rateLimit(c, next) {
  const limiter = c.env && c.env.RATE_LIMITER;
  if (limiter && typeof limiter.limit === 'function') {
    let ok = true;
    try {
      ok = (await limiter.limit({ key: clientKey(c) })).success !== false;
    } catch (e) {
      console.warn('rate limiter failed, letting the request through', e instanceof Error ? e.message : e);
    }
    if (!ok) return limitResponse(c, 429, 'too many requests from this address, slow down and retry shortly', RATE_LIMIT_RETRY_AFTER);
  }
  await next();
}
