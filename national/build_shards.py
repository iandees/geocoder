"""Turn the national per-state parquet index (national/build_national.py) into Worker-friendly shards.

usage (from the addressgeocoder repo root):
  uv run --no-project --with duckdb python -I national/build_shards.py [--states MN,OK | ALL]
        [--index data/national_index] [--out data/national_shards] [--max-rows 15000] [--procs 4]

Layout: <out>/s/<STATE>/<key>.json.gz and <out>/manifest/<STATE>.json ({"state", "keys": [...sorted...]}).
A shard key is the first N alphanumeric characters of the normalized street (N >= 2, grown until a shard has
<= max_rows rows). A street's shard is the LONGEST manifest key that is a prefix of its alphanumeric name; streets named
exactly like a key stay in that key's shard. The builder asserts that every street is reachable that way.

Each shard is gzipped JSON: {"cities": [...], "state": "MN", "streets": {street_norm: {"d": display, "r": rows}}} where a
row is [number, "prefix|suffix" or "", city index, zip, lon, lat, src] (src: 0 = OpenAddresses, 1 = NAD).
Also writes <out>/report.csv.
"""
import argparse
import csv
import glob
import gzip
import json
import os
import re
import shutil
from multiprocessing import Pool

import duckdb

ap = argparse.ArgumentParser()
ap.add_argument('--states', default='ALL')
ap.add_argument('--index', default='data/national_index')
ap.add_argument('--out', default='data/national_shards')
ap.add_argument('--max-rows', type=int, default=15000)
ap.add_argument('--procs', type=int, default=4)
args = ap.parse_args()


def alnum(s):
    return re.sub(r'[^a-z0-9]', '', s)


def key_of(a, n):
    return a[:n].ljust(2, '_')


def shard_state(state):
    max_rows = args.max_rows
    con = duckdb.connect()
    rows = con.execute(f"""select street_norm, street, number, prefix, suffix, city, zip, lon, lat, src
        from read_parquet('{args.index}/state={state}/data.parquet') order by street_norm, number, city_norm""").fetchall()

    streets = []
    for r in rows:
        if streets and streets[-1]['sn'] == r[0]:
            streets[-1]['rows'].append(r)
        else:
            streets.append({'sn': r[0], 'a': alnum(r[0]), 'display': r[1], 'rows': [r]})
    del rows

    shards = {}

    def build(items, n):
        """items all share their first n characters. Keep them together if small enough; otherwise streets named
        exactly like the key stay here and longer names move to child shards keyed one character deeper."""
        key = key_of(items[0]['a'], n)
        if sum(len(s['rows']) for s in items) <= max_rows or all(len(s['a']) <= n for s in items):
            shards[key] = items
            return
        exact = [s for s in items if len(s['a']) <= n]
        if exact:
            shards[key] = exact
        groups = {}
        for s in items:
            if len(s['a']) > n:
                groups.setdefault(key_of(s['a'], n + 1), []).append(s)
        for g in groups.values():
            build(g, n + 1)

    top = {}
    for s in streets:
        top.setdefault(key_of(s['a'], 2), []).append(s)
    for g in top.values():
        build(g, 2)

    keys = set(shards)
    for k, items in shards.items():
        for s in items:
            a = s['a'].ljust(2, '_')
            longest = max((a[:i] for i in range(2, len(a) + 1) if a[:i] in keys), key=len)
            assert longest == k, (state, s['sn'], k, longest)

    shard_dir = f'{args.out}/s/{state}'
    if os.path.exists(shard_dir):
        shutil.rmtree(shard_dir)
    os.makedirs(shard_dir)
    total_bytes, biggest = 0, (0, '')
    for k, items in shards.items():
        cities, cidx, obj = [], {}, {}
        for s in items:
            rs = []
            for (_, _, number, prefix, suffix, city, zipc, lon, lat, src) in s['rows']:
                city = city or ''
                if city not in cidx:
                    cidx[city] = len(cities)
                    cities.append(city)
                extra = f"{prefix or ''}|{suffix or ''}" if (prefix or suffix) else ''
                rs.append([number, extra, cidx[city], zipc, round(lon, 5), round(lat, 5), src])
            obj[s['sn']] = {'d': s['display'], 'r': rs}
        payload = json.dumps({'cities': cities, 'state': state, 'streets': obj}, separators=(',', ':')).encode()
        gz = gzip.compress(payload, 9)
        with open(f'{shard_dir}/{k}.json.gz', 'wb') as f:
            f.write(gz)
        total_bytes += len(gz)
        if len(gz) > biggest[0]:
            biggest = (len(gz), k)
    os.makedirs(f'{args.out}/manifest', exist_ok=True)
    with open(f'{args.out}/manifest/{state}.json', 'w') as f:
        json.dump({'state': state, 'keys': sorted(shards)}, f)
    n_rows = sum(len(s['rows']) for items in shards.values() for s in items)
    return (state, n_rows, len(shards), total_bytes, biggest[0], biggest[1])


if __name__ == '__main__':
    if args.states == 'ALL':
        states = sorted(d.split('state=')[1] for d in glob.glob(f'{args.index}/state=*'))
    else:
        states = [s.strip().upper() for s in args.states.split(',')]
    os.makedirs(args.out, exist_ok=True)
    results = []
    with Pool(args.procs) as pool:
        for res in pool.imap_unordered(shard_state, states):
            results.append(res)
            print('%s rows=%d shards=%d gz=%.1fMB biggest=%dKB (%s)' % (res[0], res[1], res[2], res[3] / 1e6, res[4] / 1e3, res[5]), flush=True)
    results.sort()
    with open(f'{args.out}/report.csv', 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['state', 'rows', 'shards', 'gz_bytes', 'biggest_bytes', 'biggest_key'])
        w.writerows(results)
    print('total shards %d, %.2f GB gz' % (sum(r[2] for r in results), sum(r[3] for r in results) / 1e9))
