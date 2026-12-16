"""Build the single address blob the Worker reads with R2 range requests.

usage (from the addressgeocoder repo root):
  uv run --no-project --with duckdb python -I national/build_blob.py [--index data/national_index_v2]
        [--out data/addresses.agb] [--work <scratch dir>] [--block-bytes 262144] [--procs 8]

Input: the deduped per-state parquet files from build_national.py.

Every address becomes one line, and all lines are sorted by key (bytes):
  key \t housenumber \t street \t city \t state \t zip \t lon \t lat \t src \n
  key          "<number> <normalized street>", e.g. "350 5 ave" (worker/src/normalize.js addressKey)
  housenumber  only when it isn't just the number (a prefix or suffix, e.g. "350 b"), else empty
  street, city as the source spelled them; src 0 = OpenAddresses, 1 = NAD

File layout:
  block 0 | block 1 | ... | block N-1 | index | trailer
  block    gzip of consecutive lines, about --block-bytes before compression. A block always ends at a key boundary, so all
           rows of one key are in one block.
  index    gzip of JSON {"version": 1, "rows": R, "keys": [first key of each block], "offsets": [N+1 byte offsets]}
           block i is bytes offsets[i] .. offsets[i+1]-1
  trailer  16 bytes: index offset (uint64 LE), index length (uint32 LE), magic "AGB1"

Lookup: read the trailer and index once; binary-search keys for the last block whose first key <= the wanted key; read
that block with one range request; scan its lines.
"""
import argparse
import gzip
import json
import multiprocessing
import os
import struct
import time

import duckdb

ap = argparse.ArgumentParser()
ap.add_argument('--index', default='data/national_index_v2')
ap.add_argument('--out', default='data/addresses.agb')
ap.add_argument('--work', default='/private/tmp/claude-501/s/048195673843/scratchpad/blob_work')
ap.add_argument('--block-bytes', type=int, default=262144)
ap.add_argument('--procs', type=int, default=8)
ap.add_argument('--memory', default='24GB')
ap.add_argument('--states', default='ALL', help='comma-separated subset, for small test blobs')
args = ap.parse_args()


def sorted_lines(path):
    """Write every address as one line, sorted by key, to path."""
    con = duckdb.connect()
    con.execute(f"set memory_limit='{args.memory}'; set threads=8; set temp_directory='{args.work}/duckdb_tmp'")
    if args.states == 'ALL':
        src = f"read_parquet('{args.index}/state=*/data.parquet')"
    else:
        files = ', '.join(f"'{args.index}/state={s.strip().upper()}/data.parquet'" for s in args.states.split(','))
        src = f"read_parquet([{files}])"
    clean = lambda col: f"regexp_replace(coalesce({col}, ''), '[\\t\\n\\r\\x1f]', ' ', 'g')"
    con.execute(f"""
    copy (
      select concat_ws(chr(9), key, hn, street, city, state, zip, lon, lat, src) as line
      from (
        select number::varchar || ' ' || street_norm as key,
               case when prefix <> '' or suffix <> ''
                    then prefix || number::varchar || case when suffix <> '' then ' ' || suffix else '' end
                    else '' end as hn,
               {clean('street')} as street, {clean('city')} as city, state, zip,
               lon::varchar as lon, lat::varchar as lat, src::varchar as src
        from {src}
      )
      order by key, state, zip, city, lon, lat
    ) to '{path}' (format csv, header false, quote '', escape '', delimiter '\x1f')""")


def blocks(path, target):
    """Yield (first_key, raw_bytes) for consecutive blocks of about target bytes, each ending at a key boundary."""
    with open(path, 'rb') as f:
        while True:
            buf = f.read(target)
            if not buf:
                return
            buf += f.readline()
            last = buf[buf.rfind(b'\n', 0, len(buf) - 1) + 1:].split(b'\t', 1)[0]
            while True:
                pos = f.tell()
                line = f.readline()
                if not line:
                    break
                if line.split(b'\t', 1)[0] != last:
                    f.seek(pos)
                    break
                buf += line
            yield buf.split(b'\t', 1)[0], buf


def compress(item):
    first, raw = item
    return first, gzip.compress(raw, 6, mtime=0), len(raw), raw.count(b'\n')


if __name__ == '__main__':
    os.makedirs(args.work, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    lines_path = f'{args.work}/lines.tsv'
    t0 = time.time()
    sorted_lines(lines_path)
    print(f'sorted lines: {os.path.getsize(lines_path) / 1e9:.2f} GB in {time.time() - t0:.0f}s', flush=True)

    t1 = time.time()
    keys, offsets, rows, raw_total, max_gz, max_rows, prev = [], [0], 0, 0, 0, 0, None
    with open(args.out, 'wb') as out, multiprocessing.Pool(args.procs) as pool:
        for first, gz, raw_len, n in pool.imap(compress, blocks(lines_path, args.block_bytes), chunksize=4):
            assert prev is None or first > prev, (prev, first)   # keys must be strictly increasing across blocks
            prev = first
            keys.append(first.decode('ascii'))                    # the normalizer only emits ASCII
            out.write(gz)
            offsets.append(offsets[-1] + len(gz))
            rows += n
            raw_total += raw_len
            max_gz = max(max_gz, len(gz))
            max_rows = max(max_rows, n)
        index = gzip.compress(json.dumps({'version': 1, 'rows': rows, 'keys': keys, 'offsets': offsets},
                                         separators=(',', ':')).encode(), 9, mtime=0)
        out.write(index)
        out.write(struct.pack('<QI4s', offsets[-1], len(index), b'AGB1'))
    os.remove(lines_path)
    print(f'blob: {os.path.getsize(args.out) / 1e9:.2f} GB, {rows} rows, {len(keys)} blocks, index {len(index) / 1e3:.0f} KB gz, '
          f'largest block {max_gz / 1e3:.0f} KB gz / {max_rows} rows, raw {raw_total / 1e9:.2f} GB, {time.time() - t1:.0f}s', flush=True)
