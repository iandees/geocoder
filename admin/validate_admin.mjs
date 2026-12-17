// Node half of admin/validate_admin.py: answers every query point with the Worker's own reader (worker/src/admin.js) and reports what
// it found and what it cost. Not meant to be run alone.
//   node admin/validate_admin.mjs <blob> <queries.json> <answers.json>
// queries.json: [[lat, lon], ...]. answers.json: {"answers": [[state, county, place, county_subdivision, ...] per query (the geoids of
// the areas of each layer that contain the point, as "|"-joined strings, "" for none)], "reads": [reads per query], "cpu_ms_per_query",
// "wall_ms_per_query", "label_ms"}. The blob is opened with no block cache, so a read is a real range read.
import fs from 'node:fs';
import { openAdminBlob } from '../worker/src/admin.js';

const [blobPath, queriesPath, outPath] = process.argv.slice(2);
const fd = fs.openSync(blobPath, 'r');
const size = fs.fstatSync(fd).size;
const readRange = async (r) => {
  const length = r.suffix !== undefined ? Math.min(r.suffix, size) : r.length;
  const offset = r.suffix !== undefined ? size - length : r.offset;
  const buf = Buffer.alloc(length);
  if (fs.readSync(fd, buf, 0, length, offset) !== length) throw new Error('short read');
  return buf.buffer.slice(buf.byteOffset, buf.byteOffset + length);
};
const blob = await openAdminBlob(readRange, { cacheSize: 0 });
const queries = JSON.parse(fs.readFileSync(queriesPath, 'utf8'));

await blob.areas(40, -100); // warm up the JIT and the gunzip machinery
const answers = [], reads = [];
const cpu0 = process.cpuUsage(), t0 = performance.now();
for (const [lat, lon] of queries) {
  const r0 = blob.reads;
  const hits = await blob.areas(lat, lon);
  reads.push(blob.reads - r0);
  const by = [[], [], [], []];
  for (const h of hits) by[h.layer].push(h.geoid);
  answers.push(by.map((g) => g.join('|')));
}
const wall = performance.now() - t0, cpu = process.cpuUsage(cpu0);
// the label step on top (what blob.at() adds to blob.areas()): measured separately, it is not in the CPU figure above
const t1 = performance.now();
for (const [lat, lon] of queries.slice(0, 2000)) await blob.at(lat, lon);
const atMs = (performance.now() - t1) / Math.min(2000, queries.length);
fs.writeFileSync(outPath, JSON.stringify({
  answers, reads, cpu_ms_per_query: (cpu.user + cpu.system) / 1000 / queries.length, wall_ms_per_query: wall / queries.length, at_ms_per_query: atMs,
}));
