// Address geocoder Worker: HTTP layer. The geocoding itself is in geocoder.js.
//   GET /v1/geocode?q=<text>[&state=XX]  ->  GeoJSON FeatureCollection of Point features (application/geo+json)
//   properties: label, source ('index' | 'census'), and for index matches dataset ('openaddresses' | 'nad'),
//   housenumber, street, city, state, postcode
// The requester's state (Cloudflare's request region for US visitors, or ?state=) is only a hint for which states to
// search first; a query that names a state or ZIP uses that instead, and nothing is excluded from the search.
import { Hono } from 'hono';
import { cors } from 'hono/cors';
import { cache } from 'hono/cache';
import { geocode } from './geocoder.js';
import { toStateCode } from './states.js';

const collection = (features, extra = {}) => ({ type: 'FeatureCollection', features, ...extra });
const geojson = (c, body, status = 200) => c.body(JSON.stringify(body), status, { 'Content-Type': 'application/geo+json' });

function hintState(c) {
  const explicit = toStateCode(c.req.query('state'));
  if (explicit) return explicit;
  const cf = c.req.raw.cf;
  return cf && cf.country === 'US' ? toStateCode(cf.regionCode) : null;
}

const app = new Hono();

// Browsers on the site call this directly; everything else is same-origin or server-side
app.use('*', (c, next) => cors({ origin: c.env.ALLOWED_ORIGIN || '*', allowMethods: ['GET', 'OPTIONS'] })(c, next));

app.get('/health', (c) => c.json({ ok: true }));

const v1 = new Hono();
v1.get(
  '/geocode',
  // results depend on the requester's state, so it's part of the cache key
  cache({
    cacheName: 'addressgeocoder-geojson-v7',
    cacheControl: 'public, max-age=86400',
    keyGenerator: (c) => `${c.req.url}|${hintState(c) ?? ''}`,
  }),
  async (c) => {
    const q = (c.req.query('q') || '').trim().slice(0, 200);
    if (q.length < 3) return geojson(c, collection([]));
    const t0 = Date.now();
    const { features, reads, exhausted } = await geocode(c.env, q, hintState(c));
    c.header('Server-Timing', `geocode;dur=${Date.now() - t0}`);
    c.header('X-Shard-Reads', String(reads));
    if (exhausted) c.header('X-Search-Truncated', '1');
    return geojson(c, collection(features));
  },
);
app.route('/v1', v1);

app.onError((err, c) => {
  console.error('geocode failed', err);
  return geojson(c, collection([], { error: 'geocode failed' }), 502);
});

export default app;
