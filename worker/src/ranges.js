// Interpolation from TIGER address ranges. The ranges blob (data/ranges.agb, written by tiger/build_ranges_blob.py) has
// one line per street side and hundred-block, keyed "<hundred block> <normalized street>", for example "1200 main st".
// Open it with openBlob(readRange, parseRangeLine); look up rangeKey(number, street); interpolate each candidate.
// Line: key \t from_n \t to_n \t parity \t side \t street \t city \t state \t zip \t geom
import { normStreet } from './normalize.js';

const M_PER_DEG = 111195;   // metres per degree of latitude (mean earth radius); longitude is scaled by cos(lat)
const OFFSET_M = 10;        // how far from the street centre line the point is put, toward the row's side

export function parseRangeLine(line) {
  const [key, from, to, parity, side, street, city, state, zip, geom] = line.split('\t');
  return { key, from_n: Number(from), to_n: Number(to), parity, side, street, city, state, zip, geom };
}

/** The blob key of an address: its hundred block and the normalized street. 1234, "Main St" -> "1200 main st". */
export function rangeKey(number, street) {
  return `${Math.floor(number / 100) * 100} ${normStreet(street)}`;
}

/** Encoded polyline (precision 5, lat/lon order) -> [[lon, lat], ...]. */
export function decodePolyline(str) {
  const pts = [];
  let i = 0, lat = 0, lon = 0;
  const next = () => {   // one zigzag, base-32 varint
    let result = 0, shift = 0, b;
    do { b = str.charCodeAt(i++) - 63; result |= (b & 0x1f) << shift; shift += 5; } while (b >= 0x20);
    return result & 1 ? ~(result >> 1) : result >> 1;
  };
  while (i < str.length) {
    lat += next();
    lon += next();
    pts.push([lon / 1e5, lat / 1e5]);
  }
  return pts;
}

/**
 * The point for house `number` on a range row (from parseRangeLine), or null if the number is outside the range or has the
 * wrong parity. The point is at fraction (number - from_n) / (to_n - from_n) of the line's length in metres (0.5 for a
 * single-number range), moved OFFSET_M metres sideways toward the row's side: 'L' is left of the geometry's direction,
 * 'R' right. from_n belongs to the first vertex of the geometry.
 */
export function interpolate(range, number) {
  const { from_n: a, to_n: b, parity, side } = range;
  if (!(number >= Math.min(a, b) && number <= Math.max(a, b))) return null;
  if ((parity === 'E' && number % 2 !== 0) || (parity === 'O' && number % 2 !== 1)) return null;
  // repeated vertices would make zero-length segments with no direction
  const pts = decodePolyline(range.geom).filter((p, i, all) => i === 0 || p[0] !== all[i - 1][0] || p[1] !== all[i - 1][1]);
  if (!pts.length) return null;
  const frac = a === b ? 0.5 : (number - a) / (b - a);

  // work in local metres: x east (scaled by cos of the first latitude), y north
  const kx = M_PER_DEG * Math.cos((pts[0][1] * Math.PI) / 180);
  const xy = pts.map(([lon, lat]) => [lon * kx, lat * M_PER_DEG]);
  const lens = [];
  let total = 0;
  for (let i = 1; i < xy.length; i++) { lens.push(Math.hypot(xy[i][0] - xy[i - 1][0], xy[i][1] - xy[i - 1][1])); total += lens[i - 1]; }
  if (total === 0) return { lon: pts[0][0], lat: pts[0][1] };   // single vertex: no direction to offset

  let want = frac * total, s = 0;
  while (s < lens.length - 1 && want > lens[s]) { want -= lens[s]; s++; }   // the segment holding `want`
  const [x0, y0] = xy[s], [x1, y1] = xy[s + 1];
  const t = Math.min(1, Math.max(0, want / lens[s]));
  const dx = (x1 - x0) / lens[s], dy = (y1 - y0) / lens[s];   // unit direction of this segment
  const sg = side === 'L' ? 1 : -1;                            // left normal is (-dy, dx), right is (dy, -dx)
  const x = x0 + (x1 - x0) * t - sg * dy * OFFSET_M;
  const y = y0 + (y1 - y0) * t + sg * dx * OFFSET_M;
  return { lon: x / kx, lat: y / M_PER_DEG };
}
