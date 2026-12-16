// Core geocoding: parse the query, look the address key up in the blob (worker/src/blob.js), rank the rows.
//
// There is one lookup path. The key is "<number> <normalized street>"; the blob holds every US address sorted by that key.
//   1. exact key, restricted to the state / ZIP / city the query names
//   2. otherwise rows whose key starts with the typed key (the user is still typing, or the street is spelled longer)
//   3. otherwise the optional fallback (Census geocoder)
// The bias point (lat/lon) only ranks rows, after the query's own ZIP / city / state matches; it never filters them.
import { normCity, addressKey } from './normalize.js';
import { toStateCode } from './states.js';

const EXACT_LIMIT = 5;
const SUGGEST_LIMIT = 8;
const PREFIX_BLOCKS = 3;
const PREFIX_ROWS = 4000;

export function parseQuery(parser, q) {
  const parts = {};
  for (const { label, value } of parser.parse(q)) if (!(label in parts)) parts[label] = value;
  const out = {
    number: null, street: parts.street ?? null, city: parts.city ?? null, zip: parts.postcode ?? null,
    state: toStateCode(parts.region), partial: false,
    // a spelled-out region that is also a city name ("Washington", "New York") may really be the city
    regionName: parts.region && parts.region.length > 2 ? parts.region : null,
    // a two-letter region may really be the end of the street ("CORN HILL CT 37042" is read as state CT)
    regionAbbr: parts.region && /^[a-z]{2}$/i.test(parts.region.trim()) ? parts.region.trim() : null,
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

const point = (lon, lat) => ({ type: 'Point', coordinates: [lon, lat] });

function feature(r) {
  const label = `${r.housenumber} ${r.street}, ${r.city ? r.city + ', ' : ''}${r.state} ${r.zip}`.trim();
  return {
    type: 'Feature',
    geometry: point(r.lon, r.lat),
    properties: {
      label, source: 'index', dataset: r.dataset, housenumber: r.housenumber, street: r.street,
      city: r.city, state: r.state, postcode: r.zip,
    },
  };
}

export async function censusFallback(q) {
  const u = new URL('https://geocoding.geo.census.gov/geocoder/locations/onelineaddress');
  u.search = new URLSearchParams({ address: q, benchmark: 'Public_AR_Current', format: 'json' });
  const r = await fetch(u, { signal: AbortSignal.timeout(3000), headers: { 'User-Agent': 'addressgeocoder' } });
  if (!r.ok) return [];
  const j = await r.json();
  return (j.result?.addressMatches || []).slice(0, 5).map((m) => ({
    type: 'Feature', geometry: point(m.coordinates.x, m.coordinates.y),
    properties: { label: m.matchedAddress, source: 'census' } }));
}

// strict: keep only rows in the named state / ZIP / city. Then order by how much of the query a row matches, then by
// distance from the bias point (nearest first, if there is one), then by the original order.
function select(rows, p, bias, strict) {
  const zip = (p.zip || '').slice(0, 5), city = normCity(p.city || '');
  if (strict) {
    const rn = p.regionName ? normCity(p.regionName) : '';
    if (p.state) rows = rows.filter((r) => r.state === p.state || (rn && normCity(r.city) === rn));
    if (zip || city) rows = rows.filter((r) => (zip && r.zip.slice(0, 5) === zip) || (city && normCity(r.city) === city));
  }
  const rc = p.regionName ? normCity(p.regionName) : '';
  const score = (r) => (zip && r.zip.slice(0, 5) === zip ? 8 : 0) + ((city || rc) && [city, rc].includes(normCity(r.city)) ? 4 : 0)
    + (p.state && r.state === p.state ? 2 : 0)
    + (r.housenumber === r.key.slice(0, r.key.indexOf(' ')) ? 0.5 : 0); // a plain number beats "12 1005"-style prefixes/suffixes
  // squared equirectangular distance in degrees: good enough for ordering, one cosine per call
  const k = bias ? Math.cos(bias.lat * Math.PI / 180) : 0;
  const dist = (r) => (bias ? (r.lat - bias.lat) ** 2 + ((r.lon - bias.lon) * k) ** 2 : 0);
  return rows.map((r, i) => [-score(r), dist(r), i, r])
    .sort((a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]).map((x) => x[3]);
}

/** blob: openBlob() result. parser: loadParser() result. fallback: optional async (q) -> features. */
export function createGeocoder({ blob, parser, fallback }) {
  /** Returns {features, reads}. bias is {lat, lon} (ranking only) or null. */
  return async function geocode(q, bias = null) {
    const reads0 = blob.reads;
    const p = parseQuery(parser, q);
    const lookup = async (p) => {
      const key = addressKey(p.number, p.street);
      let rows = [];
      if (!p.partial) rows = select(await blob.exact(key), p, bias, true).slice(0, EXACT_LIMIT);
      if (!rows.length) {
        rows = select(await blob.prefix(key, PREFIX_BLOCKS, PREFIX_ROWS), p, bias,!p.partial).slice(0, SUGGEST_LIMIT);
      }
      return rows;
    };
    let rows = [];
    if (p.number !== null && p.street) {
      rows = await lookup(p);
      // miss: retry once with the two-letter region read as the last word of the street, and no state
      if (!rows.length && p.regionAbbr && !p.partial) rows = await lookup({ ...p, street: `${p.street} ${p.regionAbbr}`, state: null });
    }
    let features = rows.map(feature);
    if (!features.length && fallback && p.number !== null && !p.partial) {
      try { features = await fallback(q); } catch { /* fallback is best effort */ }
    }
    return { features, reads: blob.reads - reads0 };
  };
}
