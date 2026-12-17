// Address geocoder Worker: HTTP layer. The geocoding itself is in geocoder.js; the data is one blob in R2 (blob.js).
//   GET /v1/geocode?q=<text>[&lat=<deg>&lon=<deg>]  ->  GeoJSON FeatureCollection of Point features (application/geo+json)
//   properties: label, source ('oa' | 'nad' | 'census-ranges' | 'census-places' | 'census-geocoder'), accuracy ('point' | 'interpolated' |
//   'place'; not for census-geocoder); housenumber, street, city, state, postcode (oa, nad and census-ranges)
//   A query without a house number is a place name ("Springfield, IL", "minneap"): source 'census-places', accuracy 'place', and
//   properties name, state, kind, geoid (Census Reporter form, e.g. 16000US1767000), county, population and wikidata (QID) when
//   known; no street or postcode. The Feature has a GeoJSON bbox [west, south, east, north] when known (west > east: antimeridian).
// A bias point (?lat=&lon=, or Cloudflare's approximate location for US visitors) only ranks results, nearest first, after
// the ZIP / city / state the query names; a query that names those is filtered by them, and the bias never excludes anything.
// The point actually used is reported in the X-Bias header.
//   GET /v1/reverse?lat=<deg>&lon=<deg>[&limit=1..10][&radius=<metres, default 100, max 150>]  ->  the nearest address points
//   (reverse.js), same properties as an address result plus distance (metres); 400 for bad input, 503 if the reverse blob is missing.
import { Hono } from 'hono';
import { cors } from 'hono/cors';
import { cache } from 'hono/cache';
import wasmModule from './addressparser.wasm';
import { openBlob } from './blob.js';
import { parseRangeLine } from './ranges.js';
import { parsePlaceLine } from './places.js';
import { loadParser } from './parser.js';
import { r2Reader, readModel, newRequestStats, requestStats, withRequest, takeStale, StaleBlobError, MissingObjectError } from './edgecache.js';
import { createGeocoder, censusFallback } from './geocoder.js';
import { PLAYGROUND_HTML } from './playground.js';
import { openReverseBlob, reverseLookup, DEFAULT_RADIUS_M, MAX_RADIUS_M, MAX_LIMIT } from './reverse.js';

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

// R2 reads, with the colo's cache in front, are in edgecache.js; it counts time and reads per request.

// The TIGER ranges blob, opened on the first request that has no exact match in the address index (see geocoder.js), so
// requests the address index answers never read it. Same R2 binding; off unless RANGES_KEY is set. A failed open is retried
// on the next request that needs it.
//
// Only finished objects are kept at module level, never a pending promise: the Workers runtime ties a promise to the request
// that created it, and type-ahead clients abort the previous request on every keystroke. If the aborted request owned a pending
// promise it never settles, and every later request awaiting it fails ("This promise was created by a request that has since
// ended"). So requests that arrive during a build each do their own build; the first to finish keeps its result.
let rangesReady;
async function getRanges(env) {
  if (rangesReady) return rangesReady;
  const b = await openBlob(r2Reader(env, env.RANGES_KEY), parseRangeLine);
  rangesReady ??= b;
  return rangesReady;
}

// The places blob (city / town names, places.js), opened on the first request without a house number. Off unless PLACES_KEY is
// set. Same rule as above: a finished object only, never a pending promise at module level.
let placesReady;
async function getPlaces(env) {
  if (placesReady) return placesReady;
  const b = await openBlob(r2Reader(env, env.PLACES_KEY), parsePlaceLine, { suffixBytes: 16 * 1024 }); // its index is 0.4 KB
  placesReady ??= b;
  return placesReady;
}

// The reverse-geocoding blob (reverse.js), opened on the first /v1/reverse request. Off unless REVERSE_KEY is set. Same rule as
// above: a finished object only, never a pending promise at module level; a failed open (including a missing object) is retried
// on the next request and affects nothing else.
let reverseReady;
async function getReverse(env) {
  if (reverseReady) return reverseReady;
  const b = await openReverseBlob(r2Reader(env, env.REVERSE_KEY));
  reverseReady ??= b;
  return reverseReady;
}

// Built once per isolate (finished object only, see above); a failed build is retried on the next request.
let geocoderReady;
async function getGeocoder(env) {
  if (geocoderReady) return geocoderReady;
  const [blob, parser] = await Promise.all([
    openBlob(r2Reader(env, env.BLOB_KEY)),
    readModel(env, 'model.bin').then((m) => loadParser(wasmModule, new Uint8Array(m))),
  ]);
  geocoderReady ??= createGeocoder({ blob, ranges: env.RANGES_KEY ? () => getRanges(env) : null,
    places: env.PLACES_KEY ? () => getPlaces(env) : null, parser, fallback: env.CENSUS_FALLBACK === 'true' ? censusFallback : null });
  return geocoderReady;
}

const resetBlobs = () => { geocoderReady = rangesReady = placesReady = reverseReady = undefined; };

// Opens the places index for a query without digits (a place name), else the ranges index, or with `other` the one the query
// probably does not need. Best effort: null when that blob is off or open already, and a failure is swallowed (the request that
// really needs it opens it again). With the edge cache an open is usually a cache hit; the keeper is the finished blob only.
function openIndex(env, q, other = false) {
  const places = /\d/.test(q) === other;
  const get = places ? env.PLACES_KEY && !placesReady && getPlaces : env.RANGES_KEY && !rangesReady && getRanges;
  return get ? get(env).catch(() => {}) : null;
}

const app = new Hono();

// Browsers on the site call this directly; everything else is same-origin or server-side
app.use('*', (c, next) => cors({ origin: c.env.ALLOWED_ORIGIN || '*', allowMethods: ['GET', 'OPTIONS'] })(c, next));

app.get('/', (c) => c.html(PLAYGROUND_HTML, 200, { 'Cache-Control': 'public, max-age=300' }));

app.get('/health', (c) => c.json({ ok: true }));

const v1 = new Hono();
// per-request R2 counters and execution context for edgecache.js (the blobs are shared by requests, the counters are not)
v1.use('*', (c, next) => withRequest(newRequestStats(c.executionCtx), next));
v1.get(
  '/geocode',
  // an explicit lat/lon is already in the URL; the automatic (Cloudflare) bias is not, so it goes in the cache key
  cache({
    cacheName: 'addressgeocoder-geojson-v16',
    cacheControl: 'public, max-age=86400',
    keyGenerator: (c) => {
      const b = getBias(c);
      return b && b.source === 'auto' ? `${c.req.url}|${b.lat},${b.lon}` : c.req.url;
    },
  }),
  async (c) => {
    const stats = requestStats();
    if (takeStale()) resetBlobs(); // another request found an object overwritten in R2: open them again
    const bias = getBias(c);
    if (bias && bias.error) return geojson(c, collection([], { error: bias.error }), 400);
    const q = (c.req.query('q') || '').trim().slice(0, 200);
    if (q.length < 3) return geojson(c, collection([]));
    const t0 = Date.now(), cold = !geocoderReady;
    // A new isolate opens the index this query will probably need (places without digits, else ranges) while the model and the
    // address index load, and the other one after the response is sent. Each of these only keeps its own finished result.
    const early = cold ? openIndex(c.env, q) : null;
    const geocode = await getGeocoder(c.env);
    const t1 = Date.now();
    let features;
    try {
      ({ features } = await geocode(q, bias));
    } catch (e) {
      if (!(e instanceof StaleBlobError)) throw e;
      takeStale();
      resetBlobs(); // the object was overwritten in R2 after this isolate opened it: open it again, once
      ({ features } = await (await getGeocoder(c.env))(q, bias));
    }
    // init: loading the model and index in a new isolate. r2: time waiting on R2 (desc = number of reads, including init's).
    // edge: time in the colo's Cache API lookups (desc = number of hits; those reads did not go to R2).
    c.header('Server-Timing', `geocode;dur=${Date.now() - t0}, init;dur=${cold ? t1 - t0 : 0}, r2;dur=${stats.r2ms};desc="${stats.r2n} reads", `
      + `edge;dur=${stats.edgems};desc="${stats.edgeHits} hits"`);
    c.header('X-Range-Reads', String(stats.blockReads));
    if (bias) c.header('X-Bias', `${bias.lat},${bias.lon};source=${bias.source}`);
    if (cold) c.executionCtx.waitUntil(Promise.all([early, openIndex(c.env, q, true)]));
    return geojson(c, collection(features));
  },
);

// GET /v1/reverse?lat=&lon=[&limit=1..10][&radius=metres]: the nearest address point(s), see reverse.js. The blob holds a copy of
// every address within 150 m of each block, so radius is capped at 150 and the answer within it is exact.
const unavailable = (c, error) => geojson(c, collection([], { error }), 503);
// A positive number within [min, max] from a query parameter, the default when absent, or null when invalid.
function num(value, dflt, min, max, integer = false) {
  if (value === undefined) return dflt;
  const n = value.trim() === '' ? NaN : Number(value);
  return Number.isFinite(n) && n >= min && n <= max && (!integer || Number.isInteger(n)) ? n : null;
}
v1.get(
  '/reverse',
  cache({ cacheName: 'addressgeocoder-reverse-v1', cacheControl: 'public, max-age=86400' }),
  async (c) => {
    const lat = coord(c.req.query('lat'), 90), lon = coord(c.req.query('lon'), 180);
    if (lat === null || lon === null) return geojson(c, collection([], { error: 'lat and lon are required, as decimal degrees (lat -90..90, lon -180..180)' }), 400);
    const limit = num(c.req.query('limit'), 1, 1, MAX_LIMIT, true);
    if (limit === null) return geojson(c, collection([], { error: `limit must be an integer from 1 to ${MAX_LIMIT}` }), 400);
    const radius = num(c.req.query('radius'), DEFAULT_RADIUS_M, 0.1, MAX_RADIUS_M);
    if (radius === null) return geojson(c, collection([], { error: `radius must be a number of metres from 0.1 to ${MAX_RADIUS_M}` }), 400);
    if (!c.env.REVERSE_KEY) return unavailable(c, 'reverse geocoding is not configured');
    const stats = requestStats();
    if (takeStale()) resetBlobs(); // another request found an object overwritten in R2: open them again
    const t0 = Date.now(), cold = !reverseReady;
    let blob;
    try {
      blob = await getReverse(c.env);
    } catch (err) {
      if (err instanceof MissingObjectError) return unavailable(c, 'reverse geocoding is not available: the reverse blob is not in R2');
      throw err;
    }
    const t1 = Date.now();
    let features;
    try {
      ({ features } = await reverseLookup(blob, lat, lon, { radius, limit }));
    } catch (e) {
      if (!(e instanceof StaleBlobError)) throw e;
      takeStale();
      resetBlobs(); // the object was overwritten in R2 after this isolate opened it: open it again, once
      ({ features } = await reverseLookup(await getReverse(c.env), lat, lon, { radius, limit }));
    }
    c.header('Server-Timing', `reverse;dur=${Date.now() - t0}, init;dur=${cold ? t1 - t0 : 0}, r2;dur=${stats.r2ms};desc="${stats.r2n} reads", `
      + `edge;dur=${stats.edgems};desc="${stats.edgeHits} hits"`);
    c.header('X-Range-Reads', String(stats.blockReads));
    return geojson(c, collection(features));
  },
);
app.route('/v1', v1);

app.onError((err, c) => {
  console.error('geocode failed', err);
  return geojson(c, collection([], { error: 'geocode failed' }), 502);
});

export default app;
