// Local test of the geocoder against the real blob, with file-backed I/O and no Worker runtime.
//   node worker/test/local.mjs "<query>" [STATE]
//   node worker/test/local.mjs --batch queries.jsonl [--blob path] [--out results.jsonl]
//     queries.jsonl: one {"q", "state", "lon", "lat"} per line; a query is a hit when the top feature is within 0.0005 degrees.
// Run from the repo root.
import fs from 'node:fs';
import { openBlob } from '../src/blob.js';
import { loadParser } from '../src/parser.js';
import { createGeocoder } from '../src/geocoder.js';

const args = process.argv.slice(2);
const opt = (name, dflt) => { const i = args.indexOf(name); return i >= 0 ? args.splice(i, 2)[1] : dflt; };
const blobPath = opt('--blob', 'data/addresses.agb');
const modelPath = opt('--model', '/private/tmp/claude-501/s/048195673843/scratchpad/model/model.bin');
const batchPath = opt('--batch', null);
const outPath = opt('--out', null);

const fh = await fs.promises.open(blobPath, 'r');
const size = (await fh.stat()).size;
async function readRange(r) {
  const offset = r.suffix !== undefined ? size - r.suffix : r.offset;
  const length = r.suffix !== undefined ? r.suffix : r.length;
  const buf = Buffer.alloc(length);
  const { bytesRead } = await fh.read(buf, 0, length, offset);
  if (bytesRead !== length) throw new Error('short read');
  return buf.buffer.slice(buf.byteOffset, buf.byteOffset + length);
}

const t0 = performance.now();
const wasm = await WebAssembly.compile(fs.readFileSync('worker/src/addressparser.wasm'));
const parser = await loadParser(wasm, new Uint8Array(fs.readFileSync(modelPath)));
const blob = await openBlob(readRange);
const geocode = createGeocoder({ blob, parser, fallback: null });
console.error(`opened ${blobPath}: ${blob.rows} rows, ${blob.blocks} blocks in ${(performance.now() - t0).toFixed(0)} ms`);

if (batchPath) {
  const lines = fs.readFileSync(batchPath, 'utf8').split('\n').filter(Boolean).map((l) => JSON.parse(l));
  let hits = 0, empty = 0, reads = 0, ms = 0;
  const out = [];
  for (const t of lines) {
    const s = performance.now();
    const { features, reads: n } = await geocode(t.q, t.state || null);
    ms += performance.now() - s;
    reads += n;
    const top = features[0];
    const hit = !!top && Math.abs(top.geometry.coordinates[0] - t.lon) <= 0.0005 && Math.abs(top.geometry.coordinates[1] - t.lat) <= 0.0005;
    if (hit) hits++;
    if (!features.length) empty++;
    out.push({ ...t, hit, n: features.length, top: top?.properties.label, ms: performance.now() - s });
  }
  if (outPath) fs.writeFileSync(outPath, out.map((o) => JSON.stringify(o)).join('\n') + '\n');
  const n = lines.length;
  console.log(`queries ${n}  hit ${hits} (${(100 * hits / n).toFixed(1)}%)  empty ${empty}  avg reads ${(reads / n).toFixed(2)}  avg ${(ms / n).toFixed(2)} ms`);
} else {
  const [q, state] = args;
  if (!q) { console.error('usage: node worker/test/local.mjs "<query>" [STATE]'); process.exit(2); }
  const s = performance.now();
  const { features, reads } = await geocode(q, state || null);
  console.log(`${features.length} features, ${reads} reads, ${(performance.now() - s).toFixed(1)} ms`);
  for (const f of features) console.log(' ', f.properties.label, f.geometry.coordinates.join(','), f.properties.dataset);
}
await fh.close();
