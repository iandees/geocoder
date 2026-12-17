// Reverse geocoding: the nearest address(es) to a lat/lon, from the spatial blob written by reverse/build_reverse_blob.py (the
// format is documented there). Same AGB1 container as the forward blob, but the blocks are ordered by a 48-bit Hilbert key of
// (lon, lat) and every block also holds a copy of each address within halo_m (150 m) of the block's region. So a lookup is:
// hilbert key of the query -> binary search of the index -> ONE range read -> scan the block for the nearest rows. The answer is
// exact for any address within halo_m of the query; beyond that the block may not hold the true nearest, so nothing farther than
// halo_m is ever returned.
//
// Result features are made by the forward path's feature() (geocoder.js), plus a `distance` property in metres.
import { feature } from './geocoder.js';

const TRAILER_BYTES = 16;
const SUFFIX_BYTES = 512 * 1024;
const BLOCK_CACHE_SIZE = 16;
const BITS = 24;
const MPD = 111195; // metres per degree of latitude; the same constant the builder's halo uses (reverse/halo.py)

export const DEFAULT_RADIUS_M = 100;
export const MAX_RADIUS_M = 150;
export const MAX_LIMIT = 10;

const gunzip = (buf) => new Response(new Blob([buf]).stream().pipeThrough(new DecompressionStream('gzip'))).text();

/** 48-bit Hilbert index of (lon, lat) on a 2^24 x 2^24 grid over lon [-180, 180), lat [-90, 90), as 12 lowercase hex digits (so
 *  string order is numeric order). The same function as reverse/hilbert.py, which the builder uses. */
export function hilbertKey(lon, lat) {
  const n = 2 ** BITS;
  let x = Math.min(n - 1, Math.max(0, Math.floor(((lon + 180) / 360) * n)));
  let y = Math.min(n - 1, Math.max(0, Math.floor(((lat + 90) / 180) * n)));
  let d = 0;
  for (let s = n / 2; s >= 1; s /= 2) {
    const rx = (x & s) > 0 ? 1 : 0, ry = (y & s) > 0 ? 1 : 0;
    d += s * s * ((3 * rx) ^ ry);
    if (ry === 0) {
      if (rx === 1) { x = n - 1 - x; y = n - 1 - y; }
      const t = x; x = y; y = t;
    }
  }
  return d.toString(16).padStart(12, '0');
}

/** A spatial-blob line as a row shaped like the forward blob's (what feature() takes). */
export function parseReverseLine(line) {
  const [, housenumber, street, city, state, zip, lon, lat, src] = line.split('\t');
  return { housenumber, street, city, state, zip, lon: Number(lon), lat: Number(lat), dataset: src === '1' ? 'nad' : 'openaddresses' };
}

/** Open the spatial blob. readRange({offset, length} | {suffix}) -> Promise<ArrayBuffer> is the only I/O (an R2 range read in the
 *  Worker, a file read in tests). Throws if the file is not a spatial blob. Like blob.js, only finished blocks are cached, never
 *  an in-flight read (a promise created by a request that has since ended never settles). cacheSize 0 (tests) reads every time. */
export async function openReverseBlob(readRange, { cacheSize = BLOCK_CACHE_SIZE } = {}) {
  // one suffix read covers the trailer and the index in front of it (407 KB gzipped), as in blob.js; a larger index costs a second read
  const tail = await readRange({ suffix: SUFFIX_BYTES });
  if (tail.byteLength < TRAILER_BYTES) throw new Error('not an address blob');
  const t = new DataView(tail, tail.byteLength - TRAILER_BYTES, TRAILER_BYTES);
  const magic = String.fromCharCode(t.getUint8(12), t.getUint8(13), t.getUint8(14), t.getUint8(15));
  if (magic !== 'AGB1') throw new Error('not an address blob');
  const indexLength = t.getUint32(8, true);
  const indexBytes = indexLength + TRAILER_BYTES <= tail.byteLength
    ? tail.slice(tail.byteLength - TRAILER_BYTES - indexLength, tail.byteLength - TRAILER_BYTES)
    : await readRange({ offset: Number(t.getBigUint64(0, true)), length: indexLength });
  const index = JSON.parse(await gunzip(indexBytes));
  const sp = index.spatial;
  if (!sp || sp.curve !== 'hilbert' || sp.bits !== BITS) throw new Error('not a spatial (reverse) blob');
  const { keys, offsets } = index;
  const cache = new Map();
  const blob = { reads: 0, rows: index.rows, blocks: keys.length, haloM: sp.halo_m };

  // the last block whose first key is <= key: the one whose region holds the key (block 0 also takes keys below keys[0])
  function blockFor(key) {
    let lo = 0, hi = keys.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (keys[mid] <= key) lo = mid; else hi = mid - 1;
    }
    return lo;
  }

  async function block(i) {
    const hit = cache.get(i);
    if (hit !== undefined) return hit;
    blob.reads++;
    const text = await gunzip(await readRange({ offset: offsets[i], length: offsets[i + 1] - offsets[i] }));
    cache.set(i, text);
    if (cache.size > cacheSize) cache.delete(cache.keys().next().value);
    return text;
  }

  /** Up to `limit` distinct addresses within `radius` metres (clamped to the blob's halo) of the point, nearest first, each a row
   *  plus `distance` in metres. One block read (none if the block is cached). Distances use a local flat-earth approximation,
   *  accurate to well under a millimetre per 150 m. Halo copies and identical addresses at the same point are listed once. */
  blob.near = async (lat, lon, radius = DEFAULT_RADIUS_M, limit = 1) => {
    const text = await block(blockFor(hilbertKey(lon, lat)));
    const r = Math.min(radius, blob.haloM), lim = r * r;
    const kx = Math.cos((lat * Math.PI) / 180) * MPD;
    const hits = [];
    let start = 0;
    while (start < text.length) {
      let end = text.indexOf('\n', start);
      if (end < 0) end = text.length;
      // lon and lat are fields 6 and 7: find them without splitting the whole line
      let p = start;
      for (let f = 0; f < 6; f++) p = text.indexOf('\t', p) + 1;
      const q = text.indexOf('\t', p), e = text.indexOf('\t', q + 1);
      const dx = (Number(text.slice(p, q)) - lon) * kx, dy = (Number(text.slice(q + 1, e)) - lat) * MPD;
      const d2 = dx * dx + dy * dy;
      if (d2 <= lim) hits.push([d2, start, end]);
      start = end + 1;
    }
    hits.sort((a, b) => a[0] - b[0]);
    const out = [], seen = new Set();
    for (const [d2, s, e] of hits) {
      const row = parseReverseLine(text.slice(s, e));
      const id = `${row.housenumber}|${row.street}|${row.city}|${row.state}|${row.zip}|${row.lon}|${row.lat}`;
      if (seen.has(id)) continue;
      seen.add(id);
      out.push({ ...row, distance: Math.sqrt(d2) });
      if (out.length >= limit) break;
    }
    return out;
  };

  return blob;
}

/** The nearest addresses to (lat, lon) as GeoJSON features, nearest first. Each is the forward path's feature() plus
 *  `distance`, metres to 0.1. Empty when nothing is within the radius (or the point is outside the US). */
export async function reverseLookup(blob, lat, lon, { radius = DEFAULT_RADIUS_M, limit = 1 } = {}) {
  const r0 = blob.reads;
  const rows = await blob.near(lat, lon, radius, limit);
  const features = rows.map((r) => {
    const f = feature(r);
    f.properties.distance = Math.round(r.distance * 10) / 10;
    return f;
  });
  return { features, reads: blob.reads - r0 };
}
