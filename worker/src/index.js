// Address geocoder Worker: HTTP layer. The geocoding itself is in geocoder.js; the data is one blob in R2 (blob.js).
//   GET /v1/geocode?q=<text>[&lat=<deg>&lon=<deg>]  ->  GeoJSON FeatureCollection of Point features (application/geo+json)
//   properties: label, source ('index' | 'census'), and for index matches dataset ('openaddresses' | 'nad'),
//   housenumber, street, city, state, postcode
// A bias point (?lat=&lon=, or Cloudflare's approximate location for US visitors) only ranks results, nearest first, after
// the ZIP / city / state the query names; a query that names those is filtered by them, and the bias never excludes anything.
// The point actually used is reported in the X-Bias header.
import { Hono } from 'hono';
import { cors } from 'hono/cors';
import { cache } from 'hono/cache';
import wasmModule from './addressparser.wasm';
import { openBlob } from './blob.js';
import { loadParser } from './parser.js';
import { createGeocoder, censusFallback } from './geocoder.js';
import { PLAYGROUND_HTML } from './playground.js';

const collection = (features, extra = {}) => ({ type: 'FeatureCollection', features, ...extra });
const geojson = (c, body, status = 200) => c.body(JSON.stringify(body), status, { 'Content-Type': 'application/geo+json' });

// A finite decimal number in [-limit, limit], or null. Accepts numbers and numeric strings only.
function coord(value, limit) {
  if (value === undefined || value === null || String(value).trim() === '') return null;
  const n = Number(value);
  return Number.isFinite(n) && Math.abs(n) <= limit ? n : null;
}

// The point that only ranks results. Returns {lat, lon, source: 'query' | 'auto'}, null (no bias) or {error}.
//   explicit ?lat=&lon= : both required, validated; wins over everything
//   otherwise, for US visitors, Cloudflare's approximate location rounded to 0.5 degree (so nearby visitors share cache entries)
function getBias(c) {
  const rawLat = c.req.query('lat'), rawLon = c.req.query('lon');
  if (rawLat !== undefined || rawLon !== undefined) {
    const lat = coord(rawLat, 90), lon = coord(rawLon, 180);
    if (lat === null || lon === null) return { error: 'lat and lon must be given together, as decimal degrees (lat -90..90, lon -180..180)' };
    return { lat, lon, source: 'query' };
  }
  const cf = c.req.raw.cf;
  if (cf && cf.country === 'US') {
    const lat = coord(cf.latitude, 90), lon = coord(cf.longitude, 180);
    if (lat !== null && lon !== null) return { lat: Math.round(lat * 2) / 2, lon: Math.round(lon * 2) / 2, source: 'auto' };
  }
  return null;
}

// The built geocoder is kept per isolate once it exists. The build itself is never shared between requests as a pending
// promise: the Workers runtime ties a promise to the request that created it, so if that request is aborted mid-build
// every request awaiting the same promise would fail. Requests that arrive during a build each build their own.
let geocoderReady;
async function getGeocoder(env) {
  if (geocoderReady) return geocoderReady;
  const readRange = async (range) => {
    const obj = await env.INDEX.get(env.BLOB_KEY, { range });
    if (!obj) throw new Error(`${env.BLOB_KEY} missing from R2`);
    return obj.arrayBuffer();
  };
  const model = await env.INDEX.get('model.bin');
  if (!model) throw new Error('model.bin missing from R2');
  const [blob, parser] = await Promise.all([
    openBlob(readRange),
    model.arrayBuffer().then((m) => loadParser(wasmModule, new Uint8Array(m))),
  ]);
  geocoderReady ??= createGeocoder({ blob, parser, fallback: env.CENSUS_FALLBACK === 'true' ? censusFallback : null });
  return geocoderReady;
}

const app = new Hono();

// Browsers on the site call this directly; everything else is same-origin or server-side
app.use('*', (c, next) => cors({ origin: c.env.ALLOWED_ORIGIN || '*', allowMethods: ['GET', 'OPTIONS'] })(c, next));

app.get('/', (c) => c.html(PLAYGROUND_HTML, 200, { 'Cache-Control': 'public, max-age=300' }));

app.get('/health', (c) => c.json({ ok: true }));

const v1 = new Hono();
v1.get(
  '/geocode',
  // an explicit lat/lon is already in the URL; the automatic (Cloudflare) bias is not, so it goes in the cache key
  cache({
    cacheName: 'addressgeocoder-geojson-v10',
    cacheControl: 'public, max-age=86400',
    keyGenerator: (c) => {
      const b = getBias(c);
      return b && b.source === 'auto' ? `${c.req.url}|${b.lat},${b.lon}` : c.req.url;
    },
  }),
  async (c) => {
    const bias = getBias(c);
    if (bias && bias.error) return geojson(c, collection([], { error: bias.error }), 400);
    const q = (c.req.query('q') || '').trim().slice(0, 200);
    if (q.length < 3) return geojson(c, collection([]));
    const t0 = Date.now();
    const geocode = await getGeocoder(c.env);
    const { features, reads } = await geocode(q, bias);
    c.header('Server-Timing', `geocode;dur=${Date.now() - t0}`);
    c.header('X-Range-Reads', String(reads));
    if (bias) c.header('X-Bias', `${bias.lat},${bias.lon};source=${bias.source}`);
    return geojson(c, collection(features));
  },
);
app.route('/v1', v1);

app.onError((err, c) => {
  console.error('geocode failed', err);
  return geojson(c, collection([], { error: 'geocode failed' }), 502);
});

export default app;
