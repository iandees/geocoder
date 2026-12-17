// Core geocoding: parse the query, look the address key up in the blob (worker/src/blob.js), rank the rows.
//
// There is one lookup path. The key is "<number> <normalized street>"; the blob holds every US address sorted by that key.
//   1. exact key, restricted to the state / ZIP / city the query names
//   2. otherwise rows whose key starts with the typed key (the user is still typing, or the street is spelled longer)
//   3. otherwise the optional fallback (Census geocoder)
// When a ranges blob is given (worker/src/ranges.js), a query that found nothing in steps 1 and 2 is tried against TIGER
// address ranges (interpolated points) before step 3. See tigerMatches().
// A query WITHOUT a house number is a place-name query ("Springfield, IL", "minneap") when a places blob is given: see places.js.
// A query with a house number never reads the places blob.
// The bias point (lat/lon) only ranks rows, after the query's own ZIP / city / state matches; it never filters them.
import { normCity, normCityPlain, addressKey } from './normalize.js';
import { toStateCode } from './states.js';
import { formatParts } from './display.js';
import { rangeKey, interpolate } from './ranges.js';
import { placeMatches } from './places.js';

const EXACT_LIMIT = 5;
const SUGGEST_LIMIT = 8;
const PREFIX_BLOCKS = 3;
const PREFIX_ROWS = 4000;

/** The parser's house_number value -> {number, prefix, suffix}, shaped like the blob's: the key uses `number` only, and the
 *  row's housenumber field is prefix + number [+ " " + suffix], lowercase (national/build_blob.py).
 *    "350" -> 350 | "W6128" -> prefix w | "350B", "350 B", "350-B" -> suffix b | "4400-4498" -> suffix 4498
 *    "21900 1/2" -> suffix 12 | "N20 W29504", "n20w29504" -> prefix n, suffix w29504 (Wisconsin grid) */
export function parseHouseNumber(s) {
  const m = /^([a-z]*)\s*(\d+)(.*)$/i.exec((s || '').trim());
  if (!m) return null;
  const number = parseInt(m[2], 10);
  if (!Number.isSafeInteger(number)) return null;
  return { number, prefix: m[1].toLowerCase(), suffix: m[3].toLowerCase().replace(/[^a-z0-9/]/g, '').replace(/\//g, '') };
}

/** Workaround for a parser fault: the Wisconsin grid number "N61 W28160 Rybeck Ct" is often split as house_number "N61",
 *  street "W", house_number "28160", street "Rybeck Ct", or as house_number "W238", street "N7130 Michele Ln". Join the
 *  pieces back into one house number. Anything else is returned as it was. */
function joinGridNumber(comps) {
  const out = [];
  for (let i = 0; i < comps.length; i++) {
    const c = comps[i], a = comps[i + 1], b = comps[i + 2];
    // a letter prefix read as a street or a name at the start of the query: "H262 Granada" = street "H", house_number "262"
    if (i === 0 && c.label === 'street' && /^[a-z]{1,2}$/i.test(c.value) && a && a.label === 'house_number' && /^\d+$/.test(a.value)) {
      out.push({ label: 'house_number', value: c.value + a.value });
      i += 1;
      continue;
    }
    if (i === 0 && c.label === 'name' && /^[a-z]{1,2}\d+$/i.test(c.value) && a && a.label === 'street') {
      out.push({ label: 'house_number', value: c.value });
      continue;
    }
    // the number cut inside: house_number "W293 S", street "2663 Jarmon Ct" / house_number "N", street "4697 Hwy 55"
    const cut = c.label === 'house_number' && a && a.label === 'street'
      && (/^[nsew]{1,2}\d+\s+[nsew]{1,2}$/i.test(c.value) || /^[nsew]{1,2}$/i.test(c.value)) ? /^(\d+)\s+(\S.*)$/.exec(a.value) : null;
    if (cut) {
      out.push({ label: 'house_number', value: c.value + cut[1] });
      out.push({ label: 'street', value: cut[2] });
      i += 1;
      continue;
    }
    if (c.label === 'house_number' && /^[nsew]{1,2}\d+$/i.test(c.value) && a && a.label === 'street') {
      if (/^[nsew]{1,2}$/i.test(a.value) && b && b.label === 'house_number' && /^\d+$/.test(b.value)) {
        out.push({ label: 'house_number', value: `${c.value} ${a.value}${b.value}` });
        i += 2;
        continue;
      }
      const m = /^([nsew]{1,2}\d+)(?:\s+(.+))?$/i.exec(a.value);
      if (m) {
        out.push({ label: 'house_number', value: `${c.value} ${m[1]}` });
        if (m[2]) out.push({ label: 'street', value: m[2] });
        i += 1;
        continue;
      }
    }
    out.push(c);
  }
  return out;
}

export function parseQuery(parser, q) {
  const parts = {};
  for (const { label, value } of joinGridNumber(parser.parse(q))) if (!(label in parts)) parts[label] = value;
  const out = {
    number: null, hnPrefix: '', hnSuffix: '', street: parts.street ?? null, city: parts.city ?? null, zip: parts.postcode ?? null,
    state: toStateCode(parts.region), partial: false,
    // a spelled-out region that is also a city name ("Washington", "New York") may really be the city
    regionName: parts.region && parts.region.length > 2 ? parts.region : null,
    // a two-letter region may really be the end of the street ("CORN HILL CT 37042" is read as state CT)
    regionAbbr: parts.region && /^[a-z]{2}$/i.test(parts.region.trim()) ? parts.region.trim() : null,
  };
  const hn = parseHouseNumber(parts.house_number);
  if (hn) { out.number = hn.number; out.hnPrefix = hn.prefix; out.hnSuffix = hn.suffix; }
  // v12 tags a ZIP that follows the street as a unit ("1447 5 AVE 10035") when a unit word is missing
  if (!out.zip && /^\d{5}(-\d{4})?$/.test((parts.unit || '').trim())) out.zip = parts.unit.trim();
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

export function feature(r) {
  const d = formatParts(r); // display form: "350 5th Ave, New York, NY 10118"
  return {
    type: 'Feature',
    geometry: point(r.lon, r.lat),
    properties: {
      // source names where the row came from: OpenAddresses, or the National Address Database for the rows only it has
      label: d.label, source: r.dataset === 'nad' ? 'nad' : 'oa', accuracy: 'point', housenumber: d.housenumber, street: d.street,
      city: d.city, state: r.state, postcode: r.zip,
    },
  };
}

// An interpolated result: same shape as an address-point result, but from a TIGER range.
function tigerFeature(r, housenumber) {
  const d = formatParts({ housenumber, street: r.street, city: r.city, state: r.state, zip: r.zip });
  return {
    type: 'Feature',
    geometry: point(Math.round(r.lon * 1e6) / 1e6, Math.round(r.lat * 1e6) / 1e6),
    properties: {
      label: d.label, source: 'census-ranges', accuracy: 'interpolated', housenumber: d.housenumber, street: d.street,
      city: d.city, state: r.state, postcode: r.zip,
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
    properties: { label: m.matchedAddress, source: 'census-geocoder' } }));
}

// strict: keep only rows in the named state / ZIP / city. Then order by how much of the query a row matches, then by
// distance from the bias point (nearest first, if there is one), then by the original order.
//
// The user may still be typing the ZIP or the city ("... Minn", "... 554"), so the filter accepts a row whose ZIP starts with
// the typed digits or whose normalized city starts with the typed city. Scores keep exact matches first:
//   ZIP exact 8, ZIP prefix 4 | city exact 4, city prefix 2 | named state 2 | house number: same prefix and suffix as typed 1,
//   a plain number when the user typed a prefix or suffix 0.5, anything else 0.
//
// A row with no city (13% of addresses, 7% of TIGER ranges) passes a query that names a city only on its ZIP: letting it
// through on the state alone answered "150 Main St Springfield IL" with a street in another town.
function select(rows, p, bias, strict) {
  const zip = (p.zip || '').replace(/\D/g, '').slice(0, 5), city = normCity(p.city || '');
  const rc = p.regionName ? normCity(p.regionName) : '';
  const plainCity = normCityPlain(p.city || ''), plainRc = p.regionName ? normCityPlain(p.regionName) : '';
  const info = new Map(rows.map((r) => [r, { c: normCity(r.city), pc: normCityPlain(r.city), hn: parseHouseNumber(r.housenumber) }]));
  const zipExact = (r) => zip.length === 5 && r.zip.slice(0, 5) === zip;
  const zipPrefix = (r) => zip !== '' && r.zip.startsWith(zip);
  const cityExact = (r) => { const c = info.get(r).c; return c !== '' && (c === city || c === rc); };
  // the typed city starts the stored one, as normalized (jurisdiction words and Saint/Fort/Mount abbreviations folded) or as spelled
  const startsCity = (r, typed, plain) => {
    const i = info.get(r);
    return typed !== '' && i.c !== '' && (i.c.startsWith(typed) || i.pc.startsWith(plain));
  };
  const cityPrefix = (r) => startsCity(r, city, plainCity) || startsCity(r, rc, plainRc);
  if (strict) {
    if (p.state) rows = rows.filter((r) => r.state === p.state || (rc && info.get(r).c === rc));
    else if (rc) { // an unknown region word ("Minn") may be a half-typed city; use it only if some row agrees
      const m = rows.filter((r) => startsCity(r, rc, plainRc));
      if (m.length) rows = m;
    }
    if (zip || city) {
      const f = rows.filter((r) => zipPrefix(r) || startsCity(r, city, plainCity));
      // a short number after the street read as a ZIP ("1447 5 AVE 4904") matches nothing: ignore it
      rows = f.length || zip.length === 5 || city ? f : rows;
    }
  }
  // a short word that may be the start of a street type or direction ("Co" for Court): the row's street must have a word starting with it
  if (strict && p.fragment) rows = rows.filter((r) => r.street.toLowerCase().split(/[^a-z]+/).some((x) => x.startsWith(p.fragment)));
  const typed = { pre: p.hnPrefix || '', suf: p.hnSuffix || '' };
  const hnScore = (r) => {
    const h = info.get(r).hn;
    if (!h) return 0;
    if (h.prefix === typed.pre && h.suffix === typed.suf) return 1;
    return h.prefix === '' && h.suffix === '' ? 0.5 : 0;
  };
  const score = (r) => (zipExact(r) ? 8 : zipPrefix(r) ? 4 : 0) + (cityExact(r) ? 4 : cityPrefix(r) ? 2 : 0)
    + (p.state && r.state === p.state ? 2 : 0) + hnScore(r);
  // squared equirectangular distance in degrees: good enough for ordering, one cosine per call
  const k = bias ? Math.cos(bias.lat * Math.PI / 180) : 0;
  const dist = (r) => (bias ? (r.lat - bias.lat) ** 2 + ((r.lon - bias.lon) * k) ** 2 : 0);
  return rows.map((r, i) => [-score(r), dist(r), i, r])
    .sort((a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]).map((x) => x[3]);
}

const DIRECTIONS = new Set(['n', 's', 'e', 'w', 'ne', 'nw', 'se', 'sw', 'north', 'south', 'east', 'west']);

/** Other readings of a query whose first reading found nothing, most likely first (each costs at most one range read):
 *   1. a two-letter region as the last word of the street, and no state ("CORN HILL CT 37042" read as state CT)
 *   2. a lone direction read as the city, as the end of the street ("183 W 1530 N" read as street "W 1530", city "N")
 *   3. the last one or two words of the street as the start of the city ("4019 Bentley Pearland" read as one street)
 *   4. the last short word of the street as a half-typed street type or direction ("308 Briarlake Co", "945 NC 66 SO"):
 *      look up the street without it as a prefix and keep only rows with a word that starts with it. The same for a short
 *      region or city word right after the street ("4066 Mercy LA"). Nothing else matches, so a real miss stays empty
 *      and can still go to the fallback. */
function retries(p) {
  const out = [];
  if (p.regionAbbr) out.push({ ...p, street: `${p.street} ${p.regionAbbr}`, state: null });
  if (p.city && DIRECTIONS.has(normCity(p.city))) out.push({ ...p, street: `${p.street} ${p.city}`, city: null });
  const w = p.street.trim().split(/\s+/);
  for (let k = 1; k <= 2 && w.length > k; k++) {
    out.push({ ...p, street: w.slice(0, -k).join(' '), city: [...w.slice(-k), p.city].filter(Boolean).join(' ') });
  }
  // a short word tagged as region or city right after the street may be the start of a street type or direction
  // ("4066 Mercy LA", "5314 N 82nd P"): the street stands alone and the word is the fragment
  for (const f of [p.regionAbbr, p.city]) {
    const t = (f || '').toLowerCase().replace(/[^a-z]/g, '');
    if (t.length >= 1 && t.length <= 3 && t === (f || '').toLowerCase().trim()) out.push({ ...p, state: null, city: null, fragment: t });
  }
  const last = w[w.length - 1].toLowerCase().replace(/[^a-z]/g, '');
  if (w.length > 1 && last.length >= 1 && last.length <= 3 && !/\d/.test(w[w.length - 1])) {
    out.push({ ...p, street: w.slice(0, -1).join(' '), fragment: last });
  }
  return out;
}

const TIGER_LIMIT = 5;
const TIGER_BIAS_ONLY_KM = 100; // wide enough for the automatic bias (visitor location rounded to 0.5 degrees)
const TIGER_DUPLICATE_M = 40; // two interpolated points this close, in the same city and ZIP, are one answer (left/right, overlapping ranges)

/** TIGER interpolation for p (number and street, not partial): up to TIGER_LIMIT features, best first. ranges is an openBlob()
 *  result over the ranges blob. Candidates are the range rows of the number's hundred block that contain the number with the
 *  right parity; they go through the same strict filter and score as address rows (select), then the bias
 *  distance. A query that names no state, ZIP or city and has no bias gets nothing: a street name like "Main St" exists in
 *  thousands of towns and any pick would be arbitrary. */
async function tigerMatches(ranges, p, bias) {
  const named = p.state || (p.zip || '').replace(/\D/g, '') || p.city || p.regionName;
  if (!named && !bias) return [];
  const cands = [];
  for (const r of await ranges.exact(rangeKey(p.number, p.street))) {
    const pt = interpolate(r, p.number);
    if (!pt) continue;
    // With only a bias point to choose by, the nearest street of that name can be hundreds of km away in a place the user
    // never meant (measured: 14% of such answers were over 5 km off). Keep only streets near the bias point.
    if (!named && Math.hypot((pt.lon - bias.lon) * Math.cos((bias.lat * Math.PI) / 180), pt.lat - bias.lat) * 111.195 > TIGER_BIAS_ONLY_KM) continue;
    cands.push({ ...r, lon: pt.lon, lat: pt.lat, housenumber: String(p.number) });
  }
  const kept = [];
  const kx = Math.cos(((cands[0]?.lat ?? 0) * Math.PI) / 180) * 111195, ky = 111195;
  for (const r of select(cands, p, bias, true)) {
    const c = normCity(r.city), z = r.zip.slice(0, 5);
    const dup = kept.some((k) => k.z === z && k.c === c && Math.hypot((k.r.lon - r.lon) * kx, (k.r.lat - r.lat) * ky) < TIGER_DUPLICATE_M);
    if (dup) continue;
    const f = tigerFeature(r, String(p.number));
    if (!f.properties.street) continue; // a placeholder street name ("N/a" in Puerto Rico) that displays as nothing
    kept.push({ r, c, z, f });
    if (kept.length === TIGER_LIMIT) break;
  }
  return kept.map((k) => k.f);
}

/** blob: openBlob() result over the address blob. ranges: optional openBlob() result over the ranges blob (parseRangeLine), or an
 *  async function returning one (opened on first use, so requests the address blob answers never touch it). parser: loadParser()
 *  result. fallback: optional async (q) -> features. places: optional openBlob() result over the places blob (parsePlaceLine), or an
 *  async function returning one; used only for queries without a house number. */
export function createGeocoder({ blob, ranges, places, parser, fallback }) {
  const getRanges = typeof ranges === 'function' ? ranges : ranges ? async () => ranges : null;
  const getPlaces = typeof places === 'function' ? places : places ? async () => places : null;
  /** Returns {features, reads}. bias is {lat, lon} (ranking only) or null. reads counts block reads of all blobs. */
  return async function geocode(q, bias = null) {
    const reads0 = blob.reads;
    let rangeReads = 0;
    const p = parseQuery(parser, q);
    if (p.number === null && getPlaces) {
      // no house number: a place name. Best effort like the ranges blob: a failure gives an empty answer, not an error.
      let features = [], placeReads = 0;
      try {
        const pb = await getPlaces();
        const r0 = pb.reads;
        try { features = await placeMatches(pb, q, bias); } finally { placeReads = pb.reads - r0; }
      } catch { /* leave it empty */ }
      return { features, reads: placeReads };
    }
    const lookup = async (p) => {
      const key = addressKey(p.number, p.street);
      let rows = [];
      if (!p.partial && !p.fragment) rows = select(await blob.exact(key), p, bias, true).slice(0, EXACT_LIMIT);
      if (!rows.length) {
        rows = select(await blob.prefix(key, PREFIX_BLOCKS, PREFIX_ROWS), p, bias, !p.partial).slice(0, SUGGEST_LIMIT);
      }
      return rows;
    };
    let rows = [];
    if (p.number !== null && p.street) {
      rows = await lookup(p);
      if (!rows.length && !p.partial) {
        // miss: the parser may have split the address in the wrong place. Retry, in turn, with
        for (const v of retries(p)) {
          rows = await lookup(v);
          if (rows.length) break;
        }
      }
    }
    let features = rows.map(feature);
    // Nothing in the address index, not even suggestions: interpolate from TIGER ranges. (Suggestions come first on purpose: with
    // the index, a query that only matches by prefix is usually a street still being typed or spelled longer, and an
    // interpolated point on a different, shorter street name would replace a right answer; see README.)
    if (!features.length && getRanges && p.number !== null && p.street && !p.partial) {
      try {
        const rb = await getRanges();
        const r0 = rb.reads;
        try { features = await tigerMatches(rb, p, bias); } finally { rangeReads += rb.reads - r0; }
      } catch { /* the ranges blob is best effort: a failure leaves the query to the fallback */ }
    }
    if (!features.length && fallback && p.number !== null && !p.partial) {
      try { features = await fallback(q); } catch { /* fallback is best effort */ }
    }
    return { features, reads: blob.reads - reads0 + rangeReads };
  };
}
