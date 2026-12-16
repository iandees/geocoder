"""Write the TIGER ranges blob data/ranges.agb from data/tiger_ranges (tiger/build_ranges.py).

usage (repo root):
  uv run --no-project --with duckdb python -I tiger/build_ranges_blob.py [--ranges data/tiger_ranges] [--out data/ranges.agb]
        [--states MN,DC] [--work data/work/ranges_blob] [--block-bytes 262144] [--procs 8] [--max-hundreds 50]

Same container as data/addresses.agb (national/agb.py documents it), one line per street side and hundred-block:
  key \t from_n \t to_n \t parity \t side \t street \t city \t state \t zip \t geom \n
  key  "<hundred block> <street_norm>" with hundred block = floor(n / 100) * 100, e.g. 1234 on "main st" -> "1200 main st"
A range is written once under EVERY hundred block it overlaps (1180-1250 -> "1100 main st" and "1200 main st"). A range that
spans more than --max-hundreds hundred-blocks is skipped and counted (mostly rural placeholder ranges such as 1-99999).
Lines are sorted by key, state, zip. The reader is worker/src/ranges.js (openBlob(readRange, parseRangeLine)).
"""
import argparse
import os
import sys
import time

import duckdb

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'national'))
from agb import write_blob  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument('--ranges', default='data/tiger_ranges')
ap.add_argument('--out', default='data/ranges.agb')
ap.add_argument('--work', default='data/work/ranges_blob')
ap.add_argument('--block-bytes', type=int, default=262144)
ap.add_argument('--procs', type=int, default=8)
ap.add_argument('--memory', default='24GB')
ap.add_argument('--max-hundreds', type=int, default=50)
ap.add_argument('--states', default='ALL', help='comma-separated subset, for small test blobs')
args = ap.parse_args()

if __name__ == '__main__':
    os.makedirs(args.work, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    lines_path = f'{args.work}/lines.tsv'
    t0 = time.time()
    con = duckdb.connect()
    con.execute(f"set memory_limit='{args.memory}'; set threads=8; set temp_directory='{args.work}/duckdb_tmp'")
    if args.states == 'ALL':
        src = f"read_parquet('{args.ranges}/state=*/data.parquet')"
    else:
        src = 'read_parquet([' + ', '.join(f"'{args.ranges}/state={s.strip().upper()}/data.parquet'" for s in args.states.split(',')) + '])'
    clean = lambda col: f"regexp_replace(coalesce({col}, ''), '[\\t\\n\\r\\x1f]', ' ', 'g')"
    M = args.max_hundreds
    con.execute(f"""create view r as
        select *, least(from_n, to_n) // 100 lo, greatest(from_n, to_n) // 100 hi from {src}""")
    total, kept = con.execute(f'select count(*), count(*) filter (hi - lo + 1 <= {M}) from r').fetchone()
    # one row per (range, hundred block it overlaps)
    con.execute(f"""create view e as
        select *, (unnest(generate_series(lo, hi)) * 100)::varchar || ' ' || street_norm as key from r where hi - lo + 1 <= {M}""")
    con.execute(f"""copy (
      select concat_ws(chr(9), key, from_n::varchar, to_n::varchar, parity, side, {clean('street')}, {clean('city')}, state, zip, geom) as line
      from e order by key, state, zip, tlid, side
    ) to '{lines_path}' (format csv, header false, quote '', escape '', delimiter '\x1f')""")
    print(f'sorted lines: {os.path.getsize(lines_path) / 1e9:.2f} GB in {time.time() - t0:.0f}s', flush=True)
    top = con.execute('select key, count(*) n from e group by key order by n desc, key limit 10').fetchall()
    t1 = time.time()
    s = write_blob(lines_path, args.out, args.block_bytes, args.procs)
    os.remove(lines_path)
    big = max(range(s['blocks']), key=lambda i: s['block_gz'][i])
    print(f'range rows read {total}, skipped (span > {M} hundred-blocks) {total - kept}, distinct ranges written {kept}')
    print(f'blob rows (lines) {s["rows"]}, blocks {s["blocks"]}, file {os.path.getsize(args.out) / 1e9:.3f} GB, '
          f'index {s["index_bytes"] / 1e3:.0f} KB gz, raw {s["raw_total"] / 1e9:.2f} GB, write {time.time() - t1:.0f}s')
    print(f'largest block: {s["max_gz"] / 1e3:.0f} KB gz / {s["block_rows"][big]} rows (first key {s["block_keys"][big]!r}); '
          f'most rows in a block: {s["max_rows"]}')
    print('10 keys with the most rows:')
    for k, n in top:
        print(f'  {n:7d}  {k}')
