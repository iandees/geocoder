// Accuracy of the TIGER ranges blob against real addresses. Node 22, no dependencies. Run from the repo root.
//   node tiger/validate_ranges.mjs --addresses sample.jsonl [--blob data/ranges.agb] [--out details.jsonl]
// sample.jsonl: one {"number","street","state","zip","lon","lat"} per line (real addresses; street as the source spells it).
// For each address: look up rangeKey(number, street) in the ranges blob (the same call a query makes), keep rows of the
// address's state whose range contains the number with the right parity, interpolate each, then
//   picked   what a real query would answer: the first candidate with the address's ZIP (else the first candidate)
//   nearest  the candidate nearest the true point (only for measuring; a query cannot know it)
import fs from 'node:fs';
import { openBlob } from '../worker/src/blob.js';
import { parseRangeLine, rangeKey, interpolate } from '../worker/src/ranges.js';

const args = process.argv.slice(2);
const opt = (name, dflt) => { const i = args.indexOf(name); return i >= 0 ? args[i + 1] : dflt; };
const blobPath = opt('--blob', 'data/ranges.agb');
const addrPath = opt('--addresses');
const outPath = opt('--out', null);
if (!addrPath) { console.error('usage: node tiger/validate_ranges.mjs --addresses file.jsonl [--blob data/ranges.agb] [--out details.jsonl]'); process.exit(2); }

const fh = await fs.promises.open(blobPath, 'r');
const size = (await fh.stat()).size;
async function readRange(r) {
  const offset = r.suffix !== undefined ? size - r.suffix : r.offset;
  const length = r.suffix !== undefined ? r.suffix : r.length;
  const buf = Buffer.alloc(length);
  const { bytesRead } = await fh.read(buf, 0, length, offset);
  return buf.buffer.slice(buf.byteOffset, buf.byteOffset + bytesRead);
}
const blob = await openBlob(readRange, parseRangeLine);

const dist = (a, b) => {   // metres, equirectangular (fine at these distances)
  const k = 111195, x = (a.lon - b.lon) * Math.cos((a.lat * Math.PI) / 180) * k, y = (a.lat - b.lat) * k;
  return Math.hypot(x, y);
};
const pct = (sorted, p) => (sorted.length ? sorted[Math.min(sorted.length - 1, Math.floor(p * sorted.length))] : NaN);

const addrs = fs.readFileSync(addrPath, 'utf8').split('\n').filter(Boolean).map((l) => JSON.parse(l));
addrs.forEach((a) => { a.key = rangeKey(a.number, a.street); });
addrs.sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));   // neighbours share blocks, so the block cache helps

const by = new Map();   // state -> accumulators
const details = [];
for (const a of addrs) {
  const rows = await blob.exact(a.key);
  const truth = { lon: a.lon, lat: a.lat };
  const cands = [];
  for (const r of rows) {
    if (r.state !== a.state) continue;
    const p = interpolate(r, a.number);
    if (p) cands.push({ r, p, err: dist(p, truth) });
  }
  const zipHit = cands.find((c) => c.r.zip === a.zip);
  const picked = zipHit || cands[0];
  const nearest = cands.reduce((m, c) => (!m || c.err < m.err ? c : m), null);
  const s = by.get(a.state) || { n: 0, matched: 0, zip: 0, ncand: [], zipErr: [], anyErr: [], nearErr: [] };
  by.set(a.state, s);
  s.n++;
  if (cands.length) { s.matched++; s.ncand.push(cands.length); s.anyErr.push(picked.err); s.nearErr.push(nearest.err); }
  if (zipHit) { s.zip++; s.zipErr.push(zipHit.err); }
  details.push({
    state: a.state, number: a.number, street: a.street, zip: a.zip, lon: a.lon, lat: a.lat, key: a.key,
    keyRows: rows.length, keyRowsInState: rows.filter((r) => r.state === a.state).length, ncand: cands.length,
    zipMatch: !!zipHit, errPicked: picked ? Math.round(picked.err) : null, errZip: zipHit ? Math.round(zipHit.err) : null,
    errNearest: nearest ? Math.round(nearest.err) : null,
    picked: picked ? { street: picked.r.street, from: picked.r.from_n, to: picked.r.to_n, par: picked.r.parity, side: picked.r.side, zip: picked.r.zip, city: picked.r.city, lon: picked.p.lon, lat: picked.p.lat } : null,
  });
}
if (outPath) fs.writeFileSync(outPath, details.map((d) => JSON.stringify(d)).join('\n') + '\n');

const sort = (v) => v.slice().sort((x, y) => x - y);
const within = (v, m) => v.filter((e) => e <= m).length;
const f1 = (x) => (Number.isFinite(x) ? x.toFixed(0) : '-');
const row = (name, s) => {
  const z = sort(s.zipErr), any = sort(s.anyErr), nr = sort(s.nearErr);
  return {
    state: name, n: s.n, 'match%': (100 * s.matched / s.n).toFixed(1), 'zip%': (100 * s.zip / s.n).toFixed(1),
    'cand(med/max)': s.ncand.length ? `${pct(sort(s.ncand), 0.5)}/${Math.max(...s.ncand)}` : '-',
    'zipMed': f1(pct(z, 0.5)), 'zipP90': f1(pct(z, 0.9)), 'zipP99': f1(pct(z, 0.99)),
    'zip<=100m%': z.length ? (100 * within(z, 100) / z.length).toFixed(1) : '-',
    'all<=100m%': (100 * within(z, 100) / s.n).toFixed(1),
    'anyMed': f1(pct(any, 0.5)), 'anyP90': f1(pct(any, 0.9)), 'nearMed': f1(pct(nr, 0.5)), 'nearP90': f1(pct(nr, 0.9)),
  };
};
const total = { n: 0, matched: 0, zip: 0, ncand: [], zipErr: [], anyErr: [], nearErr: [] };
const table = [];
for (const [st, s] of [...by].sort()) {
  table.push(row(st, s));
  total.n += s.n; total.matched += s.matched; total.zip += s.zip;
  for (const k of ['ncand', 'zipErr', 'anyErr', 'nearErr']) for (const v of s[k]) total[k].push(v);
}
console.table([row('ALL', total), ...table]);
console.log('columns: match% = some same-state range contains the number; zip% = such a candidate has the address ZIP;');
console.log('zip* = error (m) of the ZIP-picked candidate, among zip% addresses; zip<=100m% of those, all<=100m% of all sampled;');
console.log('any* = picked candidate (ZIP, else first) over all matched; near* = nearest candidate (measuring only);');
console.log(`blob reads: ${blob.reads}`);
