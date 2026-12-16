// Normalize strings for the index build with the same code the Worker uses at request time.
// usage: node national/normalize_cli.mjs street|city|cityplain < in.jsonl > out.jsonl
// stdin: one JSON string per line. stdout: one JSON string per line (the normalized value), in the same order.
// city = normCity (Saint/Fort/Mount folded to st/ft/mt), cityplain = normCityPlain (as spelled); places/build_places.py uses both.
import { createInterface } from 'node:readline';
import { normStreet, normCity, normCityPlain } from '../worker/src/normalize.js';

const fn = { street: normStreet, city: normCity, cityplain: normCityPlain }[process.argv[2]];
if (!fn) {
  console.error('usage: normalize_cli.mjs street|city|cityplain');
  process.exit(2);
}
const out = [];
const flush = () => { if (out.length) { process.stdout.write(out.join('\n') + '\n'); out.length = 0; } };
for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
  if (!line) continue;
  out.push(JSON.stringify(fn(JSON.parse(line))));
  if (out.length >= 10000) flush();
}
flush();
