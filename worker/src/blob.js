// Reader for the address blob written by national/build_blob.py (the format is documented there).
// readRange({offset, length} | {suffix}) -> Promise<ArrayBuffer> is the only I/O: an R2 range read in the Worker, a file
// read in tests. One lookup is one range read; decoded blocks are kept in a small per-isolate cache.
const TRAILER_BYTES = 16;
const BLOCK_CACHE_SIZE = 16;

const gunzip = (buf) => new Response(new Blob([buf]).stream().pipeThrough(new DecompressionStream('gzip'))).text();

function parseLine(line) {
  const [key, hn, street, city, state, zip, lon, lat, src] = line.split('\t');
  const sp = key.indexOf(' ');
  return {
    key, housenumber: hn || key.slice(0, sp), street, city, state, zip, lon: Number(lon), lat: Number(lat),
    dataset: src === '1' ? 'nad' : 'openaddresses',
  };
}

// Opening reads the last SUFFIX_BYTES of the file in one range read: the trailer and, if it fits, the whole index in front of
// it (the layout is block ... | index | trailer, see national/build_blob.py). Current indexes are 467 KB (addresses), 230 KB
// (ranges) and 0.4 KB (places) gzipped; 512 KiB covers the largest with about 12% to spare. A larger index costs one more read.
// A file shorter than the suffix is returned whole, so the tail is then just shorter.
const SUFFIX_BYTES = 512 * 1024;

export async function openBlob(readRange, parse = parseLine, { suffixBytes = SUFFIX_BYTES } = {}) {
  const tail = await readRange({ suffix: Math.max(suffixBytes, TRAILER_BYTES) });
  if (tail.byteLength < TRAILER_BYTES) throw new Error('not an address blob');
  const t = new DataView(tail, tail.byteLength - TRAILER_BYTES, TRAILER_BYTES);
  const magic = String.fromCharCode(t.getUint8(12), t.getUint8(13), t.getUint8(14), t.getUint8(15));
  if (magic !== 'AGB1') throw new Error('not an address blob');
  const indexLength = t.getUint32(8, true);
  const indexBytes = indexLength + TRAILER_BYTES <= tail.byteLength
    ? tail.slice(tail.byteLength - TRAILER_BYTES - indexLength, tail.byteLength - TRAILER_BYTES)
    : await readRange({ offset: Number(t.getBigUint64(0, true)), length: indexLength });
  const index = JSON.parse(await gunzip(indexBytes));
  const { keys, offsets } = index;
  const cache = new Map();
  const blob = { reads: 0, rows: index.rows, blocks: keys.length };

  // the last block whose first key is <= key: the only block that can hold it
  function blockFor(key) {
    let lo = 0, hi = keys.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (keys[mid] <= key) lo = mid; else hi = mid - 1;
    }
    return lo;
  }

  // Only finished blocks are cached, never an in-flight read. The Workers runtime ties a promise to the request that
  // created it: if that request ends first (type-ahead clients abort on every keystroke), the promise never settles and
  // any other request awaiting it fails. So two requests that want the same uncached block each read it.
  async function lines(i) {
    const hit = cache.get(i);
    if (hit) return hit;
    blob.reads++;
    const text = await gunzip(await readRange({ offset: offsets[i], length: offsets[i + 1] - offsets[i] }));
    const out = text.split('\n');
    cache.set(i, out);
    if (cache.size > BLOCK_CACHE_SIZE) cache.delete(cache.keys().next().value);
    return out;
  }

  /** Every row whose key is exactly `key`. One block. */
  blob.exact = async (key) => {
    const want = key + '\t';
    return (await lines(blockFor(key))).filter((l) => l.startsWith(want)).map(parse);
  };

  /** Rows whose key starts with `prefix`, in key order, reading at most maxBlocks blocks and returning at most maxRows. */
  blob.prefix = async (prefix, maxBlocks, maxRows) => {
    const out = [];
    let i = blockFor(prefix);
    for (let n = 0; n < maxBlocks && i < keys.length; n++, i++) {
      for (const l of await lines(i)) {
        if (l.startsWith(prefix)) { out.push(parse(l)); if (out.length >= maxRows) return out; }
      }
      // later blocks can only match if the next one starts inside the prefix's range
      if (i + 1 >= keys.length || !keys[i + 1].startsWith(prefix)) break;
    }
    return out;
  };

  return blob;
}
