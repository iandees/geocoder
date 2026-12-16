"""Build index.json for the Worker: every state's shard keys, plus which states each ZIP prefix belongs to.

usage (from the addressgeocoder repo root):
  uv run --no-project --with duckdb python -I national/build_index_json.py [--states ALL | MN,WI]
        [--index data/national_index] [--shards data/national_shards] [--out data/national_shards/index.json]

index.json: {"states": {"MN": ["ab", "abc", ...]}, "zip3": {"553": ["MN"], "639": ["MO", "AR"]}}
zip3 lists a state only when it has at least MIN_SHARE of that ZIP prefix's addresses, most addresses first. That drops the
odd bad ZIP in a source (e.g. an Oklahoma ZIP on Oklahoma City rows is a different state's prefix) without losing real
border-straddling prefixes.
"""
import argparse
import glob
import json
import os

import duckdb

MIN_SHARE = 0.02

ap = argparse.ArgumentParser()
ap.add_argument('--states', default='ALL')
ap.add_argument('--index', default='data/national_index')
ap.add_argument('--shards', default='data/national_shards')
ap.add_argument('--out', default='data/national_shards/index.json')
args = ap.parse_args()

if args.states == 'ALL':
    states = sorted(os.path.basename(f)[:-5] for f in glob.glob(f'{args.shards}/manifest/*.json'))
else:
    states = [s.strip().upper() for s in args.states.split(',')]

out = {'states': {}, 'zip3': {}}
for st in states:
    out['states'][st] = json.load(open(f'{args.shards}/manifest/{st}.json'))['keys']

paths = ', '.join(f"'{args.index}/state={st}/data.parquet'" for st in states)
con = duckdb.connect()
rows = con.execute(f"""
    select substr(zip, 1, 3) as z3, state, count(*) as n
    from read_parquet([{paths}]) where length(zip) = 5 group by 1, 2""").fetchall()
by_zip = {}
for z3, st, n in rows:
    by_zip.setdefault(z3, []).append((n, st))
for z3, lst in by_zip.items():
    total = sum(n for n, _ in lst)
    keep = [st for n, st in sorted(lst, reverse=True) if n / total >= MIN_SHARE]
    if keep:
        out['zip3'][z3] = keep

os.makedirs(os.path.dirname(args.out), exist_ok=True)
with open(args.out, 'w') as f:
    json.dump(out, f, separators=(',', ':'))
print('states', len(out['states']), 'keys', sum(len(v) for v in out['states'].values()),
      'zip3 prefixes', len(out['zip3']), 'bytes', os.path.getsize(args.out))
