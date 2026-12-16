// Core geocoding: parse the query, decide which states to search, read the few shards that can hold the street, rank.
//
// R2 layout (see national/build_shards.py and national/build_index_json.py):
//   index.json                     {"states": {"MN": [shard keys...]}, "zip3": {"553": ["MN"]}}
//   s/<STATE>/<key>.json.gz        gzipped JSON shard, see build_shards.py
//   model.bin                      the addressparser model
//
// States are searched in tiers, stopping at the first tier that produces results:
//   1. the state named in the query (region token) and the states its ZIP's first three digits belong to
//   2. the requester's own state, then its neighbors (hint: Cloudflare's request region or ?state=)
//   3. every other state, largest first
// Within a tier the states are searched in parallel. A state is skipped without any read when its manifest has no shard
// key that could hold the street, and a per-request budget caps the number of shard reads.
import wasmModule from './addressparser.wasm';
import { AddressParser } from './addressparser.mjs';
import { normStreet, normCity, alnum } from './normalize.js';
import { toStateCode, neighborsOf } from './states.js';

const MAX_SHARDS_PER_STATE = 4;
const SUGGEST_SCAN = 4000;      // rows scanned per state before ranking, as in the Python prototype
const SUGGEST_LIMIT = 8;
const EXACT_LIMIT = 5;
const TIER_BATCH = 10;          // states searched in parallel
const SHARD_CACHE_SIZE = 24;    // parsed shards kept per isolate (each can be a few MB once parsed)
const DEFAULT_READ_BUDGET = 150;

let parserPromise, indexPromise;
const shardCache = new Map();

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

function getIndex(env) {
  indexPromise ??= env.INDEX.get('index.json')
    .then(async (o) => {
      if (!o) throw new Error('index.json missing from R2');
      const j = await o.json();
      const states = {};
      for (const [st, keys] of Object.entries(j.states)) {
        let maxLen = 0;
        for (const k of keys) if (k.length > maxLen) maxLen = k.length;
        states[st] = { keys, set: new Set(keys), maxLen };
      }
      // the largest states first: a sensible order for the "everything else" tier
      const all = Object.keys(states).sort((a, b) => states[b].keys.length - states[a].keys.length);
      return { states, zip3: j.zip3 || {}, all };
    })
    .catch((e) => { indexPromise = undefined; throw e; });
  return indexPromise;
}

async function getShard(env, state, key, budget) {
  const id = `${state}/${key}`;
  if (shardCache.has(id)) return shardCache.get(id);
  if (budget.reads >= budget.max) { budget.exhausted = true; return null; }
  budget.reads++;
  const p = (async () => {
    const o = await env.INDEX.get(`s/${id}.json.gz`);
    if (!o) return null;
    const text = await new Response(o.body.pipeThrough(new DecompressionStream('gzip'))).text();
    return JSON.parse(text);
  })();
  shardCache.set(id, p);
  if (shardCache.size > SHARD_CACHE_SIZE) shardCache.delete(shardCache.keys().next().value);
  return p;
}

// Which of one state's shards can hold streets named like `a` (alphanumeric)? A street lives in the LONGEST manifest key
// that is a prefix of its name (shallower keys only hold streets named exactly that key). While the user is still typing
// (prefixMode) the street may also be in any deeper key that starts with what they've typed.
function candidateKeys(man, a, prefixMode) {
  const out = [];
  for (let n = Math.min(a.length, man.maxLen); n >= 2; n--) {
    if (man.set.has(a.slice(0, n))) { out.push(a.slice(0, n)); break; }
  }
  if (!out.length && a.length < 2 && man.set.has(a.padEnd(2, '_'))) out.push(a.padEnd(2, '_'));
  if (prefixMode) {
    for (const k of man.keys) if (k.length > a.length && k.startsWith(a)) out.push(k);
  }
  return [...new Set(out)].sort().slice(0, MAX_SHARDS_PER_STATE);
}

export function parseQuery(parser, q) {
  const parts = {};
  for (const { label, value } of parser.parse(q)) if (!(label in parts)) parts[label] = value;
  const out = {
    number: null, street: parts.street ?? null, city: parts.city ?? null, zip: parts.postcode ?? null,
    state: toStateCode(parts.region), partial: false,
  };
  const m = /^\d+/.exec(parts.house_number || '');
  if (m) out.number = parseInt(m[0], 10);
  if (out.number !== null && !out.street) {
    // half-typed street: the parser tags the leftover words as a city or region
    out.street = parts.city ?? parts.region ?? parts.district ?? null;
    out.city = null;
    out.partial = true;
    if (out.street === parts.region) out.state = null;
  }
  return out;
}

// States to search, in tiers of decreasing likelihood.
export function stateTiers(idx, p, hintState) {
  const seen = new Set();
  const tiers = [];
  const add = (list) => {
    const t = [];
    for (const s of list) if (idx.states[s] && !seen.has(s)) { seen.add(s); t.push(s); }
    if (t.length) tiers.push(t);
  };
  if (p.state) add([p.state]);
  const zip3 = (p.zip || '').replace(/\D/g, '').slice(0, 3);
  if (zip3.length === 3) add(idx.zip3[zip3] || []);
  // a complete address that names its state or ZIP is only searched there; a miss goes to the fallback, not a 52-state scan
  if (tiers.length && !p.partial) return tiers;
  if (hintState) { add([hintState]); add(neighborsOf(hintState)); }
  add(idx.all);
  return tiers;
}

function rank(rows, p) {
  const city = normCity(p.city || ''), zip = (p.zip || '').slice(0, 5);
  const score = (r) => (zip && r.zip.slice(0, 5) === zip ? -2 : 0) + (city && r.cityNorm === city ? -1 : 0);
  return rows.map((r, i) => [score(r), i, r]).sort((a, b) => a[0] - b[0] || a[1] - b[1]).map((x) => x[2]);
}

function row(shard, street, r) {
  const [number, extra, ci, zip, lon, lat, src] = r;
  const [pfx = '', sfx = ''] = extra ? extra.split('|') : [];
  const city = shard.cities[ci];
  const num = `${pfx}${number}${sfx ? ' ' + sfx : ''}`;
  return {
    number, housenumber: num, street: street.d, city, cityNorm: normCity(city), zip, lon, lat, state: shard.state,
    dataset: src === 1 ? 'nad' : src === 0 ? 'openaddresses' : undefined,
    label: `${num} ${street.d}, ${city ? city + ', ' : ''}${shard.state} ${zip}`.trim(),
  };
}

// Sources spell numbered streets both ways ("5th Ave" in most, "5 Ave" in e.g. New York City), so a street is searched
// under every spelling: ordinal suffix stripped ("5th ave" -> "5 ave") and added ("5 ave" -> "5th ave").
function ordinal(n) {
  const v = n % 100;
  if (v >= 11 && v <= 13) return 'th';
  return ['th', 'st', 'nd', 'rd'][n % 10 > 3 ? 0 : n % 10];
}
export function streetVariants(sn) {
  const out = new Set([sn]);
  out.add(sn.replace(/\b(\d+)(?:st|nd|rd|th)\b/g, '$1'));
  out.add(sn.replace(/\b(\d{1,3})\b(?!\w)/g, (m, d) => d + ordinal(Number(d))));
  return [...out];
}

async function exactInState(env, idx, st, sn, p, budget) {
  const rows = [];
  for (const k of candidateKeys(idx.states[st], alnum(sn), false)) {
    const shard = await getShard(env, st, k, budget);
    const street = shard?.streets[sn];
    if (street) for (const r of street.r) if (r[0] === p.number) rows.push(row(shard, street, r));
  }
  return rows;
}

async function suggestInState(env, idx, st, sn, p, budget) {
  const rows = [];
  outer: for (const k of candidateKeys(idx.states[st], alnum(sn), true)) {
    const shard = await getShard(env, st, k, budget);
    if (!shard) continue;
    for (const [name, street] of Object.entries(shard.streets)) {
      if (!name.startsWith(sn)) continue;
      for (const r of street.r) {
        if (p.number !== null && !String(r[0]).startsWith(String(p.number))) continue;
        rows.push(row(shard, street, r));
        if (rows.length >= SUGGEST_SCAN) break outer;
      }
    }
  }
  return rows;
}

// One mode ('exact' or 'suggest') over one tier's states, in parallel batches; returns ranked rows (maybe empty).
async function searchTier(env, idx, tier, p, mode, budget) {
  const sn = normStreet(p.street);
  if (mode === 'suggest' && sn.length < 2) return [];
  const city = normCity(p.city || ''), zip = (p.zip || '').slice(0, 5);
  // a named city or ZIP means only addresses in that city or ZIP count, except while the street is still being typed
  const strict = (zip || city) && (mode === 'exact' || !p.partial);
  // (state, street spelling) pairs; skip those with no shard key that could hold the street (no read needed)
  const jobs = [];
  for (const st of tier) {
    for (const v of streetVariants(sn)) {
      if (candidateKeys(idx.states[st], alnum(v), mode === 'suggest').length > 0) jobs.push([st, v]);
    }
  }
  let rows = [];
  for (let i = 0; i < jobs.length; i += TIER_BATCH) {
    const results = await Promise.all(jobs.slice(i, i + TIER_BATCH).map(([st, v]) =>
      mode === 'exact' ? exactInState(env, idx, st, v, p, budget) : suggestInState(env, idx, st, v, p, budget)));
    let found = results.flat();
    if (strict) found = found.filter((r) => (zip && r.zip.slice(0, 5) === zip) || (city && r.cityNorm === city));
    rows.push(...found);
    if (rows.length) break; // found something in this batch; don't read the rest of the tier
  }
  return rank(rows, p).slice(0, mode === 'exact' ? EXACT_LIMIT : SUGGEST_LIMIT);
}

// For each mode in turn ('exact', then 'suggest'), walk the tiers nearest first; the first tier with a hit decides. An exact
// match anywhere therefore beats prefix suggestions near the user, and a nearer exact match beats a farther one. Shards
// read by the exact pass stay in the isolate cache, so the suggest pass over the same states costs no extra reads.
async function searchTiers(env, idx, tiers, p, modes, budget) {
  for (const mode of modes) {
    for (const tier of tiers) {
      const rows = await searchTier(env, idx, tier, p, mode, budget);
      if (rows.length) return rows;
    }
  }
  return [];
}

const point = (lon, lat) => ({ type: 'Point', coordinates: [lon, lat] });
const feature = (r) => ({
  type: 'Feature',
  geometry: point(r.lon, r.lat),
  properties: {
    label: r.label, source: 'index', dataset: r.dataset, housenumber: r.housenumber, street: r.street,
    city: r.city, state: r.state, postcode: r.zip,
  },
});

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

/** Returns {features, reads, exhausted}. hintState is the requester's state (two letters) or null. */
export async function geocode(env, q, hintState) {
  const parser = await getParser(env);
  const idx = await getIndex(env);
  const p = parseQuery(parser, q);
  const budget = { reads: 0, max: Number(env.MAX_SHARD_READS) || DEFAULT_READ_BUDGET, exhausted: false };
  let features = [];
  if (p.street) {
    const tiers = stateTiers(idx, p, toStateCode(hintState));
    const modes = p.number !== null && !p.partial ? ['exact', 'suggest'] : ['suggest'];
    features = (await searchTiers(env, idx, tiers, p, modes, budget)).map(feature);
  }
  if (!features.length && env.CENSUS_FALLBACK === 'true' && p.number !== null && !p.partial) {
    try { features = await censusFallback(q); } catch { /* fallback is best effort */ }
  }
  return { features, reads: budget.reads, exhausted: budget.exhausted };
}
