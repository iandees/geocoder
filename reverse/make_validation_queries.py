"""Sample query points for validate_reverse.mjs and compute their ground truth by exact search over every address.

usage (repo root): uv run --no-project --with duckdb --with numpy --with scipy python -I reverse/make_validation_queries.py
        [--index data/national_index_v2] [--blob data/reverse.agb] [--out data/work/reverse/validation_queries.jsonl]
        [--n 24000] [--seed 1]

Query kinds (counts are shares of --n):
  jitter   50%  a random address (uniform over all rows, so dense cities dominate) moved 0-300 m in a random direction
  edge     20%  a random block edge: the first or last cell of a random block of the blob, moved 0-150 m in a random direction.
                These are the points where a missing halo copy would show up first.
  rural    15%  a random address moved 0-300 m, from rows in the sparsest 10% of 0.1-degree cells (the far-from-everything case)
  empty    15%  uniform random points in the lat/lon box of the lower 48 states: mostly empty land, some water, some towns

Ground truth: the 3 nearest addresses to each query among ALL rows, by a KD-tree over 3D unit-sphere coordinates (exact nearest
neighbours by chord length, then converted to great-circle metres; no use of Hilbert keys or the blob). One JSON line per query:
  {"kind", "lat", "lon", "d": [metres to the 1st, 2nd, 3rd nearest address], "nlon", "nlat": the nearest address's coordinates}
"""
import argparse
import gzip
import json
import os
import struct
import sys
import time

import duckdb
import numpy as np
from scipy.spatial import cKDTree

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, here)
from hilbert import hilbert_decode  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument('--index', default='data/national_index_v2')
ap.add_argument('--blob', default='data/reverse.agb')
ap.add_argument('--out', default='data/work/reverse/validation_queries.jsonl')
ap.add_argument('--n', type=int, default=24000)
ap.add_argument('--seed', type=int, default=1)
args = ap.parse_args()
t0 = time.time()
R = 6371008.8
MPD = 111195.0


def log(*a):
    print(f'[{time.time() - t0:5.0f}s]', *a, flush=True)


def xyz(lon, lat):
    lo, la = np.radians(lon), np.radians(lat)
    return np.column_stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)])


def jitter(lon, lat, rng, max_m):
    d = rng.uniform(0, max_m, len(lon))
    a = rng.uniform(0, 2 * np.pi, len(lon))
    return lon + d * np.cos(a) / (MPD * np.cos(np.radians(lat))), lat + d * np.sin(a) / MPD


rng = np.random.default_rng(args.seed)
con = duckdb.connect()
con.execute("set threads=8; set memory_limit='12GB'")
t = con.sql(f"select lon, lat from read_parquet('{args.index}/state=*/data.parquet')").fetchnumpy()
lon, lat = t['lon'], t['lat']
n = len(lon)
log('rows', n)

# block edges from the blob's index
with open(args.blob, 'rb') as f:
    f.seek(-16, 2)
    off, ln, magic = struct.unpack('<QI4s', f.read(16))
    assert magic == b'AGB1'
    f.seek(off)
    idx = json.loads(gzip.decompress(f.read(ln)))
keys = [int(k, 16) for k in idx['keys']]
log('blob blocks', len(keys))

n_edge, n_rural, n_empty = int(args.n * .20), int(args.n * .15), int(args.n * .15)
n_jit = args.n - n_edge - n_rural - n_empty
qs = []   # (kind, lon, lat)


def add(kind, lo, la):
    qs.extend(zip([kind] * len(lo), lo.tolist(), la.tolist()))


i = rng.integers(0, n, n_jit)
add('jitter', *jitter(lon[i], lat[i], rng, 300))

b = rng.integers(1, len(keys), n_edge)
cells = [keys[j] if rng.random() < .5 else keys[j] - 1 for j in b]
c = np.array([hilbert_decode(k) for k in cells])
add('edge', *jitter(c[:, 0], c[:, 1], rng, 150))

cx, cy = np.floor(lon * 10).astype(np.int64), np.floor(lat * 10).astype(np.int64)
cell = (cx + 5000) * 4000 + (cy + 1000)
u, inv, cnt = np.unique(cell, return_inverse=True, return_counts=True)
sparse = np.flatnonzero(cnt[inv] <= np.percentile(cnt, 10))
i = sparse[rng.integers(0, len(sparse), n_rural)]
add('rural', *jitter(lon[i], lat[i], rng, 300))
del cx, cy, cell, inv

add('empty', rng.uniform(-125, -66.5, n_empty), rng.uniform(24.5, 49.5, n_empty))

q = np.array([(x, y) for _, x, y in qs])
qlon, qlat = np.round(q[:, 0], 6), np.round(q[:, 1], 6)   # as a client would send them
log('queries', len(qs), 'building KD-tree')
tree = cKDTree(xyz(lon, lat), leafsize=32, balanced_tree=False, compact_nodes=False)
log('tree built, querying')
chord, ix = tree.query(xyz(qlon, qlat), k=3, workers=8)
dist = 2 * R * np.arcsin(np.minimum(chord, 2.0) / 2)

os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
with open(args.out, 'w') as f:
    for j, (kind, _, _) in enumerate(qs):
        f.write(json.dumps({'kind': kind, 'lat': float(qlat[j]), 'lon': float(qlon[j]),
                            'd': [round(float(x), 3) for x in dist[j]], 'nlon': float(lon[ix[j, 0]]), 'nlat': float(lat[ix[j, 0]])}) + '\n')
log('wrote', args.out)
for kind in ('jitter', 'edge', 'rural', 'empty'):
    d1 = np.array([dist[j, 0] for j, (k, _, _) in enumerate(qs) if k == kind])
    log(f'{kind}: {len(d1)} queries, nearest within 150 m: {100 * np.mean(d1 <= 150):.1f}%, median nearest {np.median(d1):.0f} m')
