// Validate the reverse blob against exact ground truth, and report its size and its largest blocks.
//   node reverse/validate_reverse.mjs [--blob data/reverse.agb] [--queries data/work/reverse/validation_queries.jsonl]
//                                     [--index data/national_index_v2] [--n 24000] [--no-blocks]
// If the queries file is missing it is made first by reverse/make_validation_queries.py (via uv; about 15 GB of RAM, a few
// minutes): sampled query points (jittered addresses, block edges, rural points, empty-area points) and, for each, the 3 nearest
// of ALL addresses by an exact KD-tree search that does not use the blob or Hilbert keys. Run from the repo root.
//
// Per query the blob is opened with no block cache, so "reads" is the true number of range reads per lookup (the open's trailer
// and index reads are not counted). A query is correct when, with radius 150 m and limit 3, the returned distances equal the true
// distances to the 3 nearest addresses that are within 150 m (tolerance 0.06 m: the response rounds to 0.1 m). A query whose true
// nearest address is farther than 150 m must return nothing.
import fs from 'node:fs';
import zlib from 'node:zlib';
import { spawnSync } from 'node:child_process';
import { openReverseBlob, reverseLookup, hilbertKey } from '../worker/src/reverse.js';

const args = process.argv.slice(2);
const opt = (name, dflt) => { const i = args.indexOf(name); return i >= 0 ? args.splice(i, 2)[1] : dflt; };
const flag = (name) => { const i = args.indexOf(name); if (i >= 0) args.splice(i, 1); return i >= 0; };
const blobPath = opt('--blob', 'data/reverse.agb');
const queriesPath = opt('--queries', 'data/work/reverse/validation_queries.jsonl');
const indexDir = opt('--index', 'data/national_index_v2');
const nQueries = opt('--n', '24000');
const skipBlocks = flag('--no-blocks');
const RADIUS = 150, TOL = 0.06;

if (!fs.existsSync(queriesPath)) {
  const r = spawnSync('uv', ['run', '--no-project', '--with', 'duckdb', '--with', 'numpy', '--with', 'scipy', 'python', '-I',
    'reverse/make_validation_queries.py', '--index', indexDir, '--blob', blobPath, '--out', queriesPath, '--n', nQueries], { stdio: 'inherit' });
  if (r.status !== 0) process.exit(r.status ?? 1);
}

const fd = fs.openSync(blobPath, 'r');
const size = fs.fstatSync(fd).size;
let readCalls = 0, readBytes = 0;
const readRange = async (r) => {
  const offset = r.suffix !== undefined ? size - r.suffix : r.offset;
  const length = r.suffix !== undefined ? r.suffix : r.length;
  const buf = Buffer.alloc(length);
  if (fs.readSync(fd, buf, 0, length, offset) !== length) throw new Error('short read');
  readCalls++; readBytes += length;
  return buf.buffer.slice(buf.byteOffset, buf.byteOffset + length);
};

const blob = await openReverseBlob(readRange, { cacheSize: 0 });
const queries = fs.readFileSync(queriesPath, 'utf8').split('\n').filter(Boolean).map((l) => JSON.parse(l));
console.log(`blob ${blobPath}: ${(size / 1e9).toFixed(3)} GB, ${blob.rows} rows, ${blob.blocks} blocks, halo ${blob.haloM} m; ${queries.length} queries`);

// ---- queries
const pct = (a, p) => { const s = [...a].sort((x, y) => x - y); return s[Math.min(s.length - 1, Math.floor(p / 100 * s.length))]; };
const groups = {};
const wall = [];
let cpuUs = 0, nonEmptyBeyond = 0;
const afterOpen = readCalls;
for (const q of queries) {
  const g = (groups[q.kind] ??= { n: 0, within: 0, ok1: 0, okList: 0, beyond: 0, beyondEmpty: 0, reads: 0, fails: [] });
  const c0 = process.cpuUsage(), t0 = performance.now();
  const rb = blob.reads;
  const { features } = await reverseLookup(blob, q.lat, q.lon, { radius: RADIUS, limit: 3 });
  const c1 = process.cpuUsage(c0);
  cpuUs += c1.user + c1.system;
  wall.push(performance.now() - t0);
  g.n++; g.reads += blob.reads - rb;
  const got = features.map((f) => f.properties.distance);
  if (q.d[0] <= RADIUS - 0.1) {
    g.within++;
    const want = q.d.filter((d) => d <= RADIUS - 0.1);
    if (got.length && Math.abs(got[0] - q.d[0]) <= TOL) g.ok1++; else g.fails.push({ lat: q.lat, lon: q.lon, want: q.d[0], got: got[0], key: hilbertKey(q.lon, q.lat) });
    if (got.length >= want.length && want.every((d, i) => Math.abs(got[i] - d) <= TOL)) g.okList++;
  } else if (q.d[0] > RADIUS + 0.1) {
    g.beyond++;
    if (!got.length) g.beyondEmpty++; else nonEmptyBeyond++;
  }
}
const reads = Object.values(groups).reduce((s, g) => s + g.reads, 0);
const total = (k) => Object.values(groups).reduce((s, g) => s + g[k], 0);
console.log('\nreads per query: ' + (reads / queries.length).toFixed(3) + `  (range reads after open: ${readCalls - afterOpen}, ${(readBytes / queries.length / 1e3).toFixed(1)} KB gz per query)`);
console.log(`CPU per query (node, zlib via DecompressionStream, file reads included): ${(cpuUs / 1000 / queries.length).toFixed(2)} ms mean;` +
  ` wall p50 ${pct(wall, 50).toFixed(2)} p90 ${pct(wall, 90).toFixed(2)} p99 ${pct(wall, 99).toFixed(2)} max ${pct(wall, 100).toFixed(2)} ms`);
console.log('\n| kind | queries | true nearest <= 150 m | nearest correct | top-3 correct | true nearest > 150 m | returned nothing | reads/query |');
console.log('| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |');
const row = (k, g) => `| ${k} | ${g.n} | ${g.within} | ${g.ok1} (${(100 * g.ok1 / Math.max(1, g.within)).toFixed(3)}%) | ${g.okList} (${(100 * g.okList / Math.max(1, g.within)).toFixed(3)}%) | ${g.beyond} | ${g.beyondEmpty} | ${(g.reads / g.n).toFixed(2)} |`;
for (const [k, g] of Object.entries(groups)) console.log(row(k, g));
console.log(row('all', { n: queries.length, within: total('within'), ok1: total('ok1'), okList: total('okList'), beyond: total('beyond'), beyondEmpty: total('beyondEmpty'), reads }));
const fails = Object.values(groups).flatMap((g) => g.fails);
if (fails.length) console.log(`\nWRONG nearest: ${fails.length}, first:`, fails.slice(0, 5));
console.log(`beyond 150 m: ${nonEmptyBeyond} queries returned something (must be 0)`);

// ---- blocks: every block's raw and gz size and row count (own + halo rows)
const index = (() => {
  const t = Buffer.alloc(16); fs.readSync(fd, t, 0, 16, size - 16);
  const off = Number(t.readBigUInt64LE(0)), len = t.readUInt32LE(8);
  const b = Buffer.alloc(len); fs.readSync(fd, b, 0, len, off);
  return { ...JSON.parse(zlib.gunzipSync(b).toString()), indexBytes: len };
})();

function hilbertDecode(hex) {   // centre of the cell of a 12-hex key -> [lon, lat]
  const n = 2 ** 24;
  let t = BigInt('0x' + hex), x = 0, y = 0;
  for (let s = 1; s < n; s *= 2) {
    const rx = Number((t / 2n) & 1n), ry = Number((t ^ BigInt(rx)) & 1n);
    if (ry === 0) { if (rx === 1) { x = s - 1 - x; y = s - 1 - y; } [x, y] = [y, x]; }
    x += s * rx; y += s * ry; t /= 4n;
  }
  return [(x + 0.5) / n * 360 - 180, (y + 0.5) / n * 180 - 90];
}

console.log(`\nblob ${(size / 1e9).toFixed(3)} GB (${size} bytes), ${index.keys.length} blocks, index ${(index.indexBytes / 1e3).toFixed(0)} KB gz, ${index.rows} address rows`);
const gzs = index.keys.map((_, i) => index.offsets[i + 1] - index.offsets[i]);
const byGz = gzs.map((g, i) => [g, i]).sort((a, b) => b[0] - a[0]);
console.log(`gz block size: p50 ${(pct(gzs, 50) / 1e3).toFixed(1)} KB, p99 ${(pct(gzs, 99) / 1e3).toFixed(1)} KB, max ${(byGz[0][0] / 1e3).toFixed(1)} KB`);
if (!skipBlocks) {
  const raws = new Array(index.keys.length), nrows = new Array(index.keys.length);
  const buf = Buffer.alloc(byGz[0][0]);
  let rawTotal = 0;
  for (let i = 0; i < index.keys.length; i++) {
    fs.readSync(fd, buf, 0, gzs[i], index.offsets[i]);
    const text = zlib.gunzipSync(buf.subarray(0, gzs[i]));
    raws[i] = text.length; rawTotal += text.length;
    let c = 0; for (let p = text.indexOf(10); p >= 0; p = text.indexOf(10, p + 1)) c++;
    nrows[i] = c;
  }
  const order = raws.map((r, i) => [r, i]).sort((a, b) => b[0] - a[0]);
  console.log(`raw block size: total ${(rawTotal / 1e9).toFixed(2)} GB, p50 ${(pct(raws, 50) / 1e3).toFixed(0)} KB, p99 ${(pct(raws, 99) / 1e3).toFixed(0)} KB, max ${(order[0][0] / 1e3).toFixed(0)} KB;` +
    ` rows per block p50 ${pct(nrows, 50)}, max ${Math.max(...nrows)}; total rows incl. halo copies ${nrows.reduce((a, b) => a + b, 0)}`);
  console.log('largest blocks by raw size (own + halo rows):');
  for (const [r, i] of order.slice(0, 5)) {
    const [lon, lat] = hilbertDecode(index.keys[i]);
    console.log(`  block ${i}: raw ${(r / 1e3).toFixed(0)} KB, gz ${(gzs[i] / 1e3).toFixed(1)} KB, ${nrows[i]} rows, starts at ${lat.toFixed(4)},${lon.toFixed(4)}`);
  }
  console.log('largest blocks by gz size:');
  for (const [g, i] of byGz.slice(0, 5)) {
    const [lon, lat] = hilbertDecode(index.keys[i]);
    console.log(`  block ${i}: gz ${(g / 1e3).toFixed(1)} KB, raw ${(raws[i] / 1e3).toFixed(0)} KB, ${nrows[i]} rows, starts at ${lat.toFixed(4)},${lon.toFixed(4)}`);
  }
}
