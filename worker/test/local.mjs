// Local test of the geocoder against the real blob, with file-backed I/O and no Worker runtime.
//   node worker/test/local.mjs "<query>" [--lat <n> --lon <n>] [--blob path] [--model path] [--ranges path | --no-ranges]
//                              [--places path | --no-places] [--no-index]
//   node worker/test/local.mjs --batch queries.jsonl [--blob path] [--out results.jsonl] [same options]
//     --ranges path   TIGER ranges blob; default data/ranges.agb if that file exists. --no-ranges turns interpolation off.
//     --places path   places blob (city / town names, for queries without a house number); default data/places.agb if that
//                     file exists. --no-places turns place lookup off.
//   node worker/test/local.mjs --reverse "<lat>,<lon>" [--reverse-blob path] [--admin-blob path] [--layers address,admin]
//                              [--radius <m>] [--limit <n>]
//     reverse lookup against the reverse blob (default data/reverse.agb) and the admin blob (default data/admin.agb, skipped if
//     the file is missing); needs no model or other blob. Prints the admin label and areas, then each address and its distance
//     in metres. --layers is as in the endpoint (default both; admin alone needs no reverse blob).
//     --no-index      replace the address blob with an empty one, to measure the TIGER path alone on real addresses.
//     queries.jsonl: one {"q", "lon", "lat", "bias_lat", "bias_lon"} per line; lon/lat are the expected answer, the bias
//     fields are optional. A query is a hit when the top feature is within 0.0005 degrees of lon/lat.
// Run from the repo root.
import fs from 'node:fs';
import { openBlob } from '../src/blob.js';
import { parseRangeLine } from '../src/ranges.js';
import { parsePlaceLine } from '../src/places.js';
import { loadParser } from '../src/parser.js';
import { createGeocoder } from '../src/geocoder.js';
import { openReverseBlob, reverseLookup, DEFAULT_RADIUS_M } from '../src/reverse.js';
import { openAdminBlob } from '../src/admin.js';

const args = process.argv.slice(2);
const opt = (name, dflt) => { const i = args.indexOf(name); return i >= 0 ? args.splice(i, 2)[1] : dflt; };
const flag = (name) => { const i = args.indexOf(name); if (i >= 0) args.splice(i, 1); return i >= 0; };
const noIndex = flag('--no-index');
const noRanges = flag('--no-ranges');
const rangesArg = opt('--ranges', null);
const rangesPath = noRanges ? null : rangesArg ?? (fs.existsSync('data/ranges.agb') ? 'data/ranges.agb' : null);
const noPlaces = flag('--no-places');
const placesArg = opt('--places', null);
const placesPath = noPlaces ? null : placesArg ?? (fs.existsSync('data/places.agb') ? 'data/places.agb' : null);
const blobPath = opt('--blob', 'data/addresses.agb');
const modelPath = opt('--model', 'model/model.bin');
const reverseArg = opt('--reverse', null);
const reverseBlobPath = opt('--reverse-blob', 'data/reverse.agb');
const adminBlobPath = opt('--admin-blob', 'data/admin.agb');
const layerArg = opt('--layers', 'address,admin').split(',').map((s) => s.trim());
if (!layerArg.every((l) => l === 'address' || l === 'admin')) { console.error('--layers is a comma-separated list of: address, admin'); process.exit(2); }
const batchPath = opt('--batch', null);
const outPath = opt('--out', null);
const biasLat = opt('--lat', null);
const biasLon = opt('--lon', null);
const cliBias = biasLat !== null && biasLon !== null && Number.isFinite(Number(biasLat)) && Number.isFinite(Number(biasLon))
  ? { lat: Number(biasLat), lon: Number(biasLon) } : null;
if ((biasLat !== null || biasLon !== null) && !cliBias) { console.error('--lat and --lon must both be given, as numbers'); process.exit(2); }

// file-backed readRange for openBlob
async function fileReader(path) {
  const fh = await fs.promises.open(path, 'r');
  const size = (await fh.stat()).size;
  const readRange = async (r) => {
    const length = r.suffix !== undefined ? Math.min(r.suffix, size) : r.length;   // a suffix longer than the file is the whole file
    const offset = r.suffix !== undefined ? size - length : r.offset;
    const buf = Buffer.alloc(length);
    const { bytesRead } = await fh.read(buf, 0, length, offset);
    if (bytesRead !== length) throw new Error('short read');
    return buf.buffer.slice(buf.byteOffset, buf.byteOffset + length);
  };
  return { readRange, close: () => fh.close() };
}

// Reverse geocoding needs only the reverse blob: no parser, no address index.
if (reverseArg !== null) {
  const m = /^\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*$/.exec(reverseArg);
  if (!m) { console.error('--reverse takes "lat,lon"'); process.exit(2); }
  const lat = Number(m[1]), lon = Number(m[2]);
  const radius = Number(opt('--radius', DEFAULT_RADIUS_M)), limit = Number(opt('--limit', 1));
  const wantAddress = layerArg.includes('address'), wantAdmin = layerArg.includes('admin');
  const file = wantAddress ? await fileReader(reverseBlobPath) : null;
  const adminFile = wantAdmin && fs.existsSync(adminBlobPath) ? await fileReader(adminBlobPath) : null;
  if (wantAdmin && !adminFile) console.error(`no admin blob at ${adminBlobPath}`);
  const rev = file ? await openReverseBlob(file.readRange) : null;
  const adm = adminFile ? await openAdminBlob(adminFile.readRange) : null;
  const s = performance.now();
  // the two lookups run together, as in the Worker
  const [{ features = [], reads = 0 } = {}, admin] = await Promise.all([
    rev ? reverseLookup(rev, lat, lon, { radius, limit }) : undefined, adm ? adm.at(lat, lon) : undefined]);
  console.log(`${features.length} features, ${reads + (admin?.reads ?? 0)} reads, ${(performance.now() - s).toFixed(1)} ms `
    + (rev ? `(${reverseBlobPath}: ${rev.rows} rows, ${rev.blocks} blocks, halo ${rev.haloM} m) ` : '')
    + (adm ? `(${adminBlobPath}: ${adm.blocks} blocks, ${adm.vintage}, simplified ${adm.toleranceDeg} deg)` : ''));
  if (admin) {
    const a = admin.admin;
    console.log('  admin:', a.label ?? '(no administrative area)');
    for (const k of ['state', 'county', 'place', 'county_subdivision']) {
      if (a[k]) console.log(`    ${k}: ${a[k].name}${a[k].abbr ? ` (${a[k].abbr})` : ''}${a[k].kind ? ` [${a[k].kind}]` : ''} ${a[k].geoid}${a[k].functioning === false ? ' (statistical)' : ''}`);
    }
  }
  for (const f of features) console.log(' ', f.properties.label, f.geometry.coordinates.join(','), `${f.properties.source}/${f.properties.accuracy}`, `${f.properties.distance} m`);
  await file?.close();
  await adminFile?.close();
  process.exit(0);
}

const t0 = performance.now();
const wasm = await WebAssembly.compile(fs.readFileSync('worker/src/addressparser.wasm'));
const parser = await loadParser(wasm, new Uint8Array(fs.readFileSync(modelPath)));
const addr = noIndex ? null : await fileReader(blobPath);
const blob = noIndex
  ? { reads: 0, rows: 0, blocks: 0, exact: async () => [], prefix: async () => [] }   // stub: the index never matches
  : await openBlob(addr.readRange);
const rangesFile = rangesPath ? await fileReader(rangesPath) : null;
const ranges = rangesFile ? await openBlob(rangesFile.readRange, parseRangeLine) : null;
const placesFile = placesPath ? await fileReader(placesPath) : null;
const places = placesFile ? await openBlob(placesFile.readRange, parsePlaceLine) : null;
const geocode = createGeocoder({ blob, ranges, places, parser, fallback: null });
console.error(`opened ${noIndex ? 'no address index' : blobPath}: ${blob.rows} rows, ${blob.blocks} blocks; `
  + `ranges ${rangesPath ?? 'off'}${ranges ? ` (${ranges.rows} rows)` : ''}; `
  + `places ${placesPath ?? 'off'}${places ? ` (${places.rows} rows)` : ''}; ${(performance.now() - t0).toFixed(0)} ms`);

if (batchPath) {
  const lines = fs.readFileSync(batchPath, 'utf8').split('\n').filter(Boolean).map((l) => JSON.parse(l));
  let hits = 0, empty = 0, reads = 0, ms = 0;
  const out = [];
  for (const t of lines) {
    const s = performance.now();
    const { features, reads: n } = await geocode(t.q, t.bias_lat != null && t.bias_lon != null ? { lat: t.bias_lat, lon: t.bias_lon } : null);
    ms += performance.now() - s;
    reads += n;
    const top = features[0];
    const hit = !!top && Math.abs(top.geometry.coordinates[0] - t.lon) <= 0.0005 && Math.abs(top.geometry.coordinates[1] - t.lat) <= 0.0005;
    if (hit) hits++;
    if (!features.length) empty++;
    out.push({ ...t, hit, n: features.length, top: top?.properties.label, source: top?.properties.source, accuracy: top?.properties.accuracy,
      coords: top?.geometry.coordinates, ms: performance.now() - s });
  }
  if (outPath) fs.writeFileSync(outPath, out.map((o) => JSON.stringify(o)).join('\n') + '\n');
  const n = lines.length;
  console.log(`queries ${n}  hit ${hits} (${(100 * hits / n).toFixed(1)}%)  empty ${empty}  avg reads ${(reads / n).toFixed(2)}  avg ${(ms / n).toFixed(2)} ms`);
} else {
  const [q] = args;
  if (!q) { console.error('usage: node worker/test/local.mjs "<query>" [--lat <n> --lon <n>]'); process.exit(2); }
  const s = performance.now();
  const { features, reads } = await geocode(q, cliBias);
  console.log(`${features.length} features, ${reads} reads, ${(performance.now() - s).toFixed(1)} ms`);
  // with a bias, also print each result's distance from it (km, haversine) to show the ordering
  const km = (a, b) => {
    const r = Math.PI / 180, h = Math.sin((b.lat - a.lat) * r / 2) ** 2 + Math.cos(a.lat * r) * Math.cos(b.lat * r) * Math.sin((b.lon - a.lon) * r / 2) ** 2;
    return 12742 * Math.asin(Math.sqrt(h));
  };
  for (const f of features) {
    const [lon, lat] = f.geometry.coordinates;
    const p = f.properties;
    const place = p.source === 'census-places' ? `${p.kind} ${p.geoid} pop ${p.population ?? '?'} ${p.wikidata ?? '-'} ${p.county ?? ''}` : '';
    const bbox = f.bbox ? `bbox ${f.bbox.join(',')}` : '';
    console.log(' ', p.label, f.geometry.coordinates.join(','), `${p.source}/${p.accuracy ?? '-'}`, place, bbox, cliBias ? `${km(cliBias, { lat, lon }).toFixed(1)} km` : '');
  }
}
await addr?.close();
await rangesFile?.close();
await placesFile?.close();
