// Address geocoder Worker: parse with addressparser (wasm), normalize, read a few small R2 shards, rank.
//   GET /v1/geocode?q=<text>  ->  GeoJSON FeatureCollection of Point features (application/geo+json)
//   properties: label, source ('index' | 'census'), and for index matches housenumber, street, city, state, postcode
import { Hono } from 'hono';
import { cors } from 'hono/cors';
import { cache } from 'hono/cache';
import wasmModule from './addressparser.wasm';
import { AddressParser } from './addressparser.mjs';
import { normStreet, normCity, alnum } from './normalize.js';

const MAX_SHARDS = 4;        // shards read per query
const SUGGEST_SCAN = 4000;   // rows scanned before ranking, as in the Python prototype
const SUGGEST_LIMIT = 8;

let parserPromise, manifestPromise;
const shardCache = new Map(); // per-isolate; shards are immutable between index builds

function getParser(env) {
  parserPromise ??= (async () => {
    const obj = await env.INDEX.get('model.bin');
    if (!obj) throw new Error('model.bin missing from R2');
    const m = new Uint8Array(await obj.arrayBuffer());
    const { exports: x } = await WebAssembly.instantiate(wasmModule, {});
    const p = x.ap_alloc(m.length);
    new Uint8Array(x.memory.buffer, p, m.length).set(m);
    const err = x.ap_load(p, m.length);
    x.ap_free(p, m.length);
    if (err) throw new Error('addressparser: ' + new TextDecoder().decode(new Uint8Array(x.memory.buffer, x.ap_out_ptr(), err)));
    return new AddressParser(x);
  })().catch((e) => { parserPromise = undefined; throw e; });
  return parserPromise;
}

function getManifest(env) {
  manifestPromise ??= env.INDEX.get('manifest.json')
    .then(async (o) => {
      const keys = (await o.json()).keys;
      return { keys, set: new Set(keys), maxLen: Math.max(...keys.map((k) => k.length)) };
    })
    .catch((e) => { manifestPromise = undefined; throw e; });
  return manifestPromise;
}

async function getShard(env, key) {
  if (shardCache.has(key)) return shardCache.get(key);
  const p = (async () => {
    const o = await env.INDEX.get(`s/${key}.json.gz`);
    if (!o) return null;
    const text = await new Response(o.body.pipeThrough(new DecompressionStream('gzip'))).text();
    return JSON.parse(text);
  })();
  shardCache.set(key, p);
  if (shardCache.size > 64) shardCache.delete(shardCache.keys().next().value);
  return p;
}

// Which shards can hold streets named like `a` (alphanumeric)? A street lives in the LONGEST manifest key that is a
// prefix of its name (shallower keys only hold streets named exactly that key). While the user is still typing
// (prefixMode), the street may also be in any deeper key that starts with what they've typed.
function candidateKeys(man, a, prefixMode) {
  const out = [];
  for (let n = Math.min(a.length, man.maxLen); n >= 2; n--) {
    if (man.set.has(a.slice(0, n))) { out.push(a.slice(0, n)); break; }
  }
  if (!out.length && a.length < 2 && man.set.has(a.padEnd(2, '_'))) out.push(a.padEnd(2, '_'));
  if (prefixMode) {
    for (const k of man.keys) if (k.length > a.length && k.startsWith(a)) out.push(k);
  }
  return [...new Set(out)].sort().slice(0, MAX_SHARDS);
}

function parseQuery(parser, q) {
  const parts = {};
  for (const { label, value } of parser.parse(q)) if (!(label in parts)) parts[label] = value;
  const out = { number: null, street: parts.street ?? null, city: parts.city ?? null, zip: parts.postcode ?? null, partial: false };
  const m = /^\d+/.exec(parts.house_number || '');
  if (m) out.number = parseInt(m[0], 10);
  if (out.number !== null && !out.street) {
    // half-typed street: the parser tags the leftover words as a city or region
    out.street = parts.city ?? parts.region ?? parts.district ?? null;
    out.city = null;
    out.partial = true;
  }
  return out;
}

function rank(rows, p) {
  const city = normCity(p.city || ''), zip = (p.zip || '').slice(0, 5);
  const score = (r) => (zip && r.zip.slice(0, 5) === zip ? -2 : 0) + (city && r.cityNorm === city ? -1 : 0);
  return rows.map((r, i) => [score(r), i, r]).sort((a, b) => a[0] - b[0] || a[1] - b[1]).map((x) => x[2]);
}

function row(shard, street, r) {
  const [number, extra, ci, zip, lon, lat] = r;
  const [pfx = '', sfx = ''] = extra ? extra.split('|') : [];
  const city = shard.cities[ci];
  const num = `${pfx}${number}${sfx ? ' ' + sfx : ''}`;
  return { number, housenumber: num, street: street.d, city, cityNorm: normCity(city), zip, lon, lat, state: shard.state,
    label: `${num} ${street.d}, ${city}, ${shard.state} ${zip}`.trim() };
}

const point = (lon, lat) => ({ type: 'Point', coordinates: [lon, lat] });
const feature = (r) => ({
  type: 'Feature',
  geometry: point(r.lon, r.lat),
  properties: { label: r.label, source: 'index', housenumber: r.housenumber, street: r.street, city: r.city, state: r.state, postcode: r.zip },
});
const collection = (features, extra = {}) => ({ type: 'FeatureCollection', features, ...extra });

async function exact(env, p) {
  const sn = normStreet(p.street);
  const man = await getManifest(env);
  const rows = [];
  for (const k of candidateKeys(man, alnum(sn), false)) {
    const shard = await getShard(env, k);
    const st = shard?.streets[sn];
    if (st) for (const r of st.r) if (r[0] === p.number) rows.push(row(shard, st, r));
  }
  if (!rows.length) return [];
  const ranked = rank(rows, p);
  const city = normCity(p.city || ''), zip = (p.zip || '').slice(0, 5);
  const top = ranked[0];
  // a named city or ZIP that matches nothing means it's a different address
  if ((zip || city) && !((zip && top.zip.slice(0, 5) === zip) || (city && top.cityNorm === city))) return [];
  return ranked.slice(0, 5);
}

async function suggest(env, p) {
  const sn = normStreet(p.street);
  if (sn.length < 2) return [];
  const man = await getManifest(env);
  const rows = [];
  outer: for (const k of candidateKeys(man, alnum(sn), true)) {
    const shard = await getShard(env, k);
    if (!shard) continue;
    for (const [name, st] of Object.entries(shard.streets)) {
      if (!name.startsWith(sn)) continue;
      for (const r of st.r) {
        if (p.number !== null && !String(r[0]).startsWith(String(p.number))) continue;
        rows.push(row(shard, st, r));
        if (rows.length >= SUGGEST_SCAN) break outer;
      }
    }
  }
  return rank(rows, p).slice(0, SUGGEST_LIMIT);
}

async function censusFallback(q) {
  const u = new URL('https://geocoding.geo.census.gov/geocoder/locations/onelineaddress');
  u.search = new URLSearchParams({ address: q, benchmark: 'Public_AR_Current', format: 'json' });
  const r = await fetch(u, { signal: AbortSignal.timeout(3000), headers: { 'User-Agent': 'addressgeocoder' } });
  if (!r.ok) return [];
  const j = await r.json();
  return (j.result?.addressMatches || []).slice(0, 5).map((m) => ({
    type: 'Feature', geometry: point(m.coordinates.x, m.coordinates.y),
    properties: { label: m.matchedAddress, source: 'census' } }));
}

async function geocode(env, q) {
  const parser = await getParser(env);
  const p = parseQuery(parser, q);
  let features = [];
  if (p.street) {
    if (p.number !== null && !p.partial) features = (await exact(env, p)).map((r) => feature(r));
    if (!features.length) features = (await suggest(env, p)).map((r) => feature(r));
  }
  if (!features.length && env.CENSUS_FALLBACK === 'true' && p.number !== null && !p.partial) {
    try { features = await censusFallback(q); } catch { /* fallback is best effort */ }
  }
  return features;
}

const app = new Hono();

// Browsers on the site call this directly; everything else is same-origin or server-side
app.use('*', (c, next) => cors({ origin: c.env.ALLOWED_ORIGIN || '*', allowMethods: ['GET', 'OPTIONS'] })(c, next));

app.get('/health', (c) => c.json({ ok: true }));

const geojson = (c, body, status = 200) => c.body(JSON.stringify(body), status, { 'Content-Type': 'application/geo+json' });

const v1 = new Hono();
v1.get('/geocode', cache({ cacheName: 'addressgeocoder-geojson-v2', cacheControl: 'public, max-age=86400' }), async (c) => {
  const q = (c.req.query('q') || '').trim().slice(0, 200);
  if (q.length < 3) return geojson(c, collection([]));
  const t0 = Date.now();
  const features = await geocode(c.env, q);
  c.header('Server-Timing', `geocode;dur=${Date.now() - t0}`);
  return geojson(c, collection(features));
});
app.route('/v1', v1);

app.onError((err, c) => {
  console.error('geocode failed', err);
  return geojson(c, collection([], { error: 'geocode failed' }), 502);
});

export default app;
