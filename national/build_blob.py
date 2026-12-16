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
import os
import sys
import time

import duckdb

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # -I does not add the script's directory
from agb import write_blob  # noqa: E402  (the block writer and the container format, shared with tiger/build_ranges_blob.py)

ap = argparse.ArgumentParser()
ap.add_argument('--index', default='data/national_index_v2')
ap.add_argument('--out', default='data/addresses.agb')
ap.add_argument('--work', default='data/work/blob')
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


if __name__ == '__main__':
    os.makedirs(args.work, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    lines_path = f'{args.work}/lines.tsv'
    t0 = time.time()
    sorted_lines(lines_path)
    print(f'sorted lines: {os.path.getsize(lines_path) / 1e9:.2f} GB in {time.time() - t0:.0f}s', flush=True)

    t1 = time.time()
    s = write_blob(lines_path, args.out, args.block_bytes, args.procs)
    os.remove(lines_path)
    print(f'blob: {os.path.getsize(args.out) / 1e9:.2f} GB, {s["rows"]} rows, {s["blocks"]} blocks, index {s["index_bytes"] / 1e3:.0f} KB gz, '
          f'largest block {s["max_gz"] / 1e3:.0f} KB gz / {s["max_rows"]} rows, raw {s["raw_total"] / 1e9:.2f} GB, {time.time() - t1:.0f}s', flush=True)
