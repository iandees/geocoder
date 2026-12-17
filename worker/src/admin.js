// Administrative areas of a point (state, county, place, county subdivision) from the blob written by admin/build_admin_blob.py (the
// block format is documented there). Same AGB1 container as the other blobs. The world is a quadtree of cells, one block per
// cell; a cell holds every area of every layer that touches it, as a clipped polygon or as "covers the whole cell". So a lookup is:
// Morton key of the point -> binary search of the index -> ONE range read -> point-in-polygon on the few areas whose box holds
// the point (even-odd ray casting over all rings of an area, so holes and multipolygons are right). A point in no block is in no
// area (open ocean, Canada, Mexico).
//
// The polygons are Census cartographic boundaries (1:500,000), simplified by `tolerance_deg` (33 m), quantized to 1.1 m, so an answer
// can differ from the exact polygons only for a point within about that distance of a boundary.
const TRAILER_BYTES = 16;
const SUFFIX_BYTES = 64 * 1024; // the index is under 10 KB gzipped
const BLOCK_CACHE_SIZE = 16;
const LAYERS = ['state', 'county', 'place', 'county_subdivision'];

const gunzip = async (buf) => new Uint8Array(await new Response(new Blob([buf]).stream().pipeThrough(new DecompressionStream('gzip'))).arrayBuffer());
const utf8 = new TextDecoder();

/** Morton key of (lon, lat) at `depth`: the cell (x, y) of the 2^depth x 2^depth quadtree grid over lon [-180, 180), lat [-90, 90),
 *  with the bits interleaved, the digit at each level being x bit * 2 + y bit. A number (below 2^36 at depth 18). The builder
 *  (admin/build_admin_blob.py) writes its blocks in this order. */
export function mortonKey(lon, lat, depth) {
  const n = 2 ** depth;
  const x = Math.min(n - 1, Math.max(0, Math.floor(((lon + 180) / 360) * n)));
  const y = Math.min(n - 1, Math.max(0, Math.floor(((lat + 90) / 180) * n)));
  let key = 0;
  for (let l = depth - 1; l >= 0; l--) key = key * 4 + ((Math.floor(x / 2 ** l) & 1) * 2 + (Math.floor(y / 2 ** l) & 1));
  return key;
}

// A cursor over a block's bytes.
function cursor(bytes, pos = 0) {
  return {
    pos,
    varint() {
      let n = 0, m = 1, b;
      do { b = bytes[this.pos++]; n += (b & 0x7f) * m; m *= 128; } while (b & 0x80);
      return n;
    },
    zigzag() { const n = this.varint(); return n % 2 ? -(n + 1) / 2 : n / 2; },
  };
}

/** Even-odd test of point (px, py) against the rings at bytes[start..]: nrings, then per ring npoints, the first point relative to the
 *  block origin and zigzag deltas. Rings are implicitly closed. All rings of an area count together, so a hole (a ring inside
 *  another) and the parts of a multipolygon need no special case. */
function insideRings(bytes, start, px, py) {
  const c = cursor(bytes, start);
  const nrings = c.varint();
  let inside = false;
  for (let k = 0; k < nrings; k++) {
    const n = c.varint();
    let x = 0, y = 0, fx = 0, fy = 0, prx = 0, pry = 0;
    for (let i = 0; i < n; i++) {
      x += c.zigzag(); y += c.zigzag();
      if (i === 0) { fx = x; fy = y; } else if ((pry > py) !== (y > py) && px < ((prx - x) * (py - y)) / (pry - y) + x) inside = !inside;
      prx = x; pry = y;
    }
    if ((pry > py) !== (fy > py) && px < ((prx - fx) * (py - fy)) / (pry - fy) + fx) inside = !inside; // the closing edge
  }
  return inside;
}

/** The areas of a decoded block that contain the point. */
function areasAt(bytes, lon, lat, scale) {
  const c = cursor(bytes);
  const ox = c.varint(), oy = c.varint(), n = c.varint();
  const px = Math.round((lon + 180) * scale) - ox, py = Math.round((lat + 90) * scale) - oy;
  const hits = [];
  for (let i = 0; i < n; i++) {
    const flags = bytes[c.pos++], kind = bytes[c.pos++], gl = bytes[c.pos++];
    const geoid = String.fromCharCode(...bytes.subarray(c.pos, c.pos + gl));
    c.pos += gl;
    const nl = c.varint();
    const name = utf8.decode(bytes.subarray(c.pos, c.pos + nl));
    c.pos += nl;
    let hit = true;
    if (!(flags & 8)) { // not "covers the whole cell": test the box, then the rings
      const x0 = c.zigzag(), y0 = c.zigzag(), x1 = c.zigzag(), y1 = c.zigzag();
      const len = c.varint();
      hit = px >= x0 && px <= x1 && py >= y0 && py <= y1 && insideRings(bytes, c.pos, px, py);
      c.pos += len;
    }
    if (hit) hits.push({ layer: flags & 3, functioning: !!(flags & 4), kind, geoid, name });
  }
  return hits;
}

/** Open the admin blob. readRange({offset, length} | {suffix}) -> Promise<ArrayBuffer> is the only I/O. Throws if the file is not an
 *  admin blob (the reverse blob and the others have no `admin` member in their index). Only finished blocks are cached, never an
 *  in-flight read: a promise created by a request that has since ended never settles (see blob.js). cacheSize 0 reads every time. */
export async function openAdminBlob(readRange, { cacheSize = BLOCK_CACHE_SIZE } = {}) {
  const tail = await readRange({ suffix: SUFFIX_BYTES });
  if (tail.byteLength < TRAILER_BYTES) throw new Error('not an address blob');
  const t = new DataView(tail, tail.byteLength - TRAILER_BYTES, TRAILER_BYTES);
  const magic = String.fromCharCode(t.getUint8(12), t.getUint8(13), t.getUint8(14), t.getUint8(15));
  if (magic !== 'AGB1') throw new Error('not an address blob');
  const indexLength = t.getUint32(8, true);
  const indexBytes = indexLength + TRAILER_BYTES <= tail.byteLength
    ? tail.slice(tail.byteLength - TRAILER_BYTES - indexLength, tail.byteLength - TRAILER_BYTES)
    : await readRange({ offset: Number(t.getBigUint64(0, true)), length: indexLength });
  const index = JSON.parse(utf8.decode(await gunzip(indexBytes)));
  const meta = index.admin;
  if (!meta || meta.format !== 'admin-tiles-1') throw new Error('not an admin blob');
  const { keys, offsets } = index;
  const { ends, depth, scale, kinds, states } = meta;
  const cache = new Map();
  const blob = { reads: 0, rows: index.rows, blocks: keys.length, vintage: meta.vintage, toleranceDeg: meta.tolerance_deg };

  async function block(i) {
    const hit = cache.get(i);
    if (hit !== undefined) return hit;
    blob.reads++;
    const bytes = await gunzip(await readRange({ offset: offsets[i], length: offsets[i + 1] - offsets[i] }));
    cache.set(i, bytes);
    if (cache.size > cacheSize) cache.delete(cache.keys().next().value);
    return bytes;
  }

  /** The raw areas containing the point, from at most one block: [{layer 0..3, functioning, kind, geoid, name}]. */
  blob.areas = async (lat, lon) => {
    const key = mortonKey(lon, lat, depth);
    let lo = 0, hi = keys.length - 1; // the last block whose first key is <= key
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (keys[mid] <= key) lo = mid; else hi = mid - 1;
    }
    if (key < keys[lo] || key >= ends[lo]) return []; // between blocks: in no area
    return areasAt(await block(lo), lon, lat, scale);
  };

  /** The admin object of a point (see summarize()), {} when the point is in no area; and the block reads it took (0 or 1). */
  blob.at = async (lat, lon) => {
    const r0 = blob.reads;
    const admin = summarize(await blob.areas(lat, lon), kinds, states);
    return { admin, reads: blob.reads - r0 };
  };
  return blob;
}

// A county name that only repeats the place's ("Richmond" / "Richmond city", "Anchorage" / "Anchorage Municipality") or the state's
// (District of Columbia) is left out of the label.
const COUNTY_SUFFIX = /^(?:| county| parish| municipality| municipio| borough| city| city and borough)$/;
const redundant = (county, name) => {
  const c = county.toLowerCase(), n = name.toLowerCase();
  return c.startsWith(n) && COUNTY_SUFFIX.test(c.slice(n.length));
};

/** Raw areas -> {label, state, county, place, county_subdivision}; a member is left out when the point is in none of that layer,
 *  and the result is {} when the point is in no area at all. The first area of a layer wins (the polygons of a layer do not
 *  overlap). The state also comes from the first two digits of a county, place or subdivision geoid when the state polygon itself
 *  missed (a point within the tolerance of the coast). `kinds` and `states` are the blob's tables. */
export function summarize(areas, kinds, states) {
  const by = {};
  for (const a of areas) by[LAYERS[a.layer]] ??= a;
  const first = by.state ?? by.county ?? by.place ?? by.county_subdivision;
  if (!first) return {};
  const fips = first.geoid.slice(0, 2);
  const [abbr, stateName] = states[fips] ?? ['', first.name];
  const out = { state: { name: stateName, abbr, geoid: `04000US${fips}` } };
  const kind = (a) => (a.kind ? { kind: kinds[a.kind - 1] } : {});
  if (by.county) out.county = { name: by.county.name, geoid: `05000US${by.county.geoid}` };
  if (by.place) out.place = { name: by.place.name, ...kind(by.place), geoid: `16000US${by.place.geoid}` };
  const cs = by.county_subdivision;
  if (cs) out.county_subdivision = { name: cs.name, ...kind(cs), geoid: `06000US${cs.geoid}`, functioning: cs.functioning };

  // label: the place, else a functioning county subdivision, then the county, then the state
  let head = null;
  if (out.place) head = out.place.name;
  else if (cs && cs.functioning) head = out.county_subdivision.kind === 'township' ? `${cs.name} Township` : cs.name;
  const parts = head ? [head] : [];
  if (out.county && !(head && (redundant(out.county.name, head) || out.county.name === stateName))) parts.push(out.county.name);
  parts.push(abbr || stateName);
  return { label: parts.join(', '), ...out };
}
