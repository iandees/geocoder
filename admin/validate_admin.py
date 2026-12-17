"""Validate data/admin.agb against exact point-in-polygon on the unsimplified Census boundaries, and report its size.

usage (repo root):
  uv run --no-project --with shapely --with pyshp --with numpy --with duckdb python -I admin/validate_admin.py
        [--blob data/admin.agb] [--raw data/admin_raw] [--places-raw data/places_raw] [--index data/national_index_v2]
        [--n 24000] [--seed 1] [--work data/work/admin]

Query points (--n in all, in the proportions below):
  address   25%  addresses sampled from the national index parquet files (real points: mostly towns, so many places)
  boundary  25%  a random point on the boundary of a random polygon of a random layer, moved 0-60 m in a random direction (the
                 hard case: simplification can only be wrong near a boundary)
  rural     20%  uniform in the lower-48 bounding box, Alaska, Hawaii, Puerto Rico and the Pacific territories' boxes (mostly land
                 away from any address, some ocean and Canada)
  celledge   5%  exactly on a tile edge of the blob's quadtree (depth 6-9 grid lines, in the lower 48): where clipping meets
  outside   25%  boxes over the Atlantic, Pacific, Gulf, Great Lakes, Canada and Mexico (almost all in no area)
Truth: every layer's source polygons exactly as read from the shapefile (shapely STRtree, "within"; a point exactly on a boundary
is in none). The blob's answer for a layer is the list of geoids of its areas that contain the point; it AGREES when it equals the
set of true geoids, or is a subset of it, or when both are empty (two polygons of one layer may overlap within a few metres).
For a disagreement the distance (metres) from the point to the boundary of the true polygon and of the blob's polygon is reported
(the smaller of the two): the simplification tolerance bounds it.

The blob is answered by worker/src/admin.js in Node (admin/validate_admin.mjs) with no block cache, so the reads and CPU per query are
real. Also reported: file size, block count, index size, the distribution of gzipped block sizes and where the largest block is.
"""
import argparse
import gzip
import json
import os
import struct
import subprocess
import sys
import time

import numpy as np
import shapely
from shapely import STRtree
from shapely.affinity import scale as affine_scale

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, '..')
sys.path.insert(0, HERE)
import build_admin_blob as bab  # noqa: E402  (load(): the unsimplified source polygons, the names)

MPD = 111195.0
LAYERS = bab.LAYERS


def sample_addresses(index_dir, n, rng):
    import duckdb
    con = duckdb.connect()
    rows = con.execute(f"select lat, lon from read_parquet('{index_dir}/state=*/*.parquet') using sample {n} rows (reservoir, {int(rng.integers(1 << 30))})").fetchall()
    return np.array(rows, dtype=float)


def sample_boundary(areas, n, rng):
    """Points 0-60 m from a random boundary point of a random polygon, layers equally likely."""
    by_layer = [[a for a in areas if a['layer'] == i] for i in range(4)]
    pts = []
    while len(pts) < n:
        layer = rng.integers(4)
        a = by_layer[layer][rng.integers(len(by_layer[layer]))]
        parts = shapely.get_parts(a['geom'])
        p = parts[rng.integers(len(parts))]
        holes = list(p.interiors)
        ring = p.exterior if (not holes or rng.random() < 0.8) else holes[int(rng.integers(len(holes)))]
        if ring.length == 0:
            continue
        q = ring.interpolate(rng.random(), normalized=True)
        d, b = rng.uniform(0, 60), rng.uniform(0, 2 * np.pi)
        lat = q.y + d * np.cos(b) / MPD
        lon = q.x + d * np.sin(b) / (MPD * np.cos(np.radians(q.y)))
        pts.append((lat, lon))
    return np.array(pts)


def sample_boxes(boxes, n, rng):
    """boxes: [(weight, lon0, lon1, lat0, lat1)]"""
    w = np.array([b[0] for b in boxes], float)
    k = rng.choice(len(boxes), n, p=w / w.sum())
    b = np.array([x[1:] for x in boxes])[k]
    return np.column_stack([rng.uniform(b[:, 2], b[:, 3]), rng.uniform(b[:, 0], b[:, 1])])


RURAL = [(60, -125, -66.5, 24.5, 49.5), (5, -170, -130, 52, 71.5), (1.5, -160, -154.7, 18.9, 22.3), (1, -67.3, -65.2, 17.9, 18.6),
         (0.3, 144.6, 145, 13.2, 13.7), (0.3, -171, -169, -14.6, -14.2), (0.3, 172, 180, 51, 53), (0.3, -65.1, -64.5, 17.6, 18.5)]
OUTSIDE = [(25, -78, -50, 28, 45), (20, -150, -123, 24, 48), (10, -97, -80, 18, 30.5), (15, -92, -76, 41.5, 49), (15, -125, -66, 49.7, 58),
           (10, -117, -97, 17, 31.5), (5, -140, -50, 59, 72)]


def sample_celledge(n, rng):
    """Points exactly on grid lines of the quadtree (lon = -180 + k * 360 / 2^d or lat = -90 + k * 180 / 2^d, d in 6..9) in the lower 48."""
    d = rng.integers(6, 10, n)
    on_lon = rng.random(n) < 0.5
    klon = np.floor((rng.uniform(-125, -66.5, n) + 180) / (360 / 2.0 ** d))
    klat = np.floor((rng.uniform(24.5, 49.5, n) + 90) / (180 / 2.0 ** d))
    lon = np.where(on_lon, -180 + klon * 360 / 2.0 ** d, rng.uniform(-125, -66.5, n))
    lat = np.where(on_lon, rng.uniform(24.5, 49.5, n), -90 + klat * 180 / 2.0 ** d)
    return np.column_stack([lat, lon])


def truth_by_layer(areas, pts):
    """For each layer, per point the set of geoids of the source polygons that contain it, and the STRtree data."""
    geo = shapely.points(pts[:, 1], pts[:, 0])
    res, trees = [], []
    for layer in range(4):
        idx = [a for a in areas if a['layer'] == layer]
        tree = STRtree([a['geom'] for a in idx])
        qi, gi = tree.query(geo, predicate='within')
        sets = [set() for _ in range(len(pts))]
        for q, g in zip(qi, gi):
            sets[q].add(idx[g]['geoid'])
        res.append(sets)
        trees.append({a['geoid']: a['geom'] for a in idx})
    return res, trees


def dist_m(geom, lat, lon):
    g = affine_scale(geom, xfact=np.cos(np.radians(lat)), yfact=1.0, origin=(0, 0))
    return shapely.distance(g, shapely.Point(lon * np.cos(np.radians(lat)), lat)) * MPD


def block_stats(path):
    with open(path, 'rb') as f:
        data = f.read()
    off, ilen, magic = struct.unpack('<QI4s', data[-16:])
    assert magic == b'AGB1'
    index = json.loads(gzip.decompress(data[off:off + ilen]))
    offs = index['offsets']
    meta = index['admin']
    gz = np.array([offs[i + 1] - offs[i] for i in range(len(index['keys']))])
    raw = np.array([len(gzip.decompress(data[offs[i]:offs[i + 1]])) for i in range(len(gz))])
    big = int(np.argmax(gz))
    # cell of the largest block: undo the Morton interleave of its first key
    key, span, D = index['keys'][big], index['admin']['ends'][big] - index['keys'][big], meta['depth']
    d = D - int(round(np.log(span) / np.log(4)))
    x = y = 0
    for l in range(D):
        digit = (key >> (2 * l)) & 3
        x |= (digit >> 1) << l
        y |= (digit & 1) << l
    x >>= (D - d)
    y >>= (D - d)
    w, h = 360 / 2 ** d, 180 / 2 ** d
    return dict(file_bytes=len(data), blocks=len(gz), index_gz_bytes=ilen, gz_p50=float(np.percentile(gz, 50)), gz_p99=float(np.percentile(gz, 99)),
                gz_max=int(gz.max()), raw_at_max_gz=int(raw[big]), raw_max=int(raw.max()), largest_block=big, largest_depth=d,
                largest_cell=[round(-180 + x * w, 4), round(-90 + y * h, 4), round(-180 + (x + 1) * w, 4), round(-90 + (y + 1) * h, 4)],
                depth_hist={int(k): int(v) for k, v in zip(*np.unique(np.round(D - np.log(np.array(index['admin']['ends']) - np.array(index['keys'])) / np.log(4)), return_counts=True))})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--blob', default=os.path.join(ROOT, 'data', 'admin.agb'))
    ap.add_argument('--raw', default=os.path.join(ROOT, 'data', 'admin_raw'))
    ap.add_argument('--places-raw', default=os.path.join(ROOT, 'data', 'places_raw'))
    ap.add_argument('--index', default=os.path.join(ROOT, 'data', 'national_index_v2'))
    ap.add_argument('--work', default=os.path.join(ROOT, 'data', 'work', 'admin'))
    ap.add_argument('--n', type=int, default=24000)
    ap.add_argument('--seed', type=int, default=1)
    args = ap.parse_args()
    os.makedirs(args.work, exist_ok=True)
    rng = np.random.default_rng(args.seed)
    areas, _ = bab.load(args)
    n = args.n
    sets = {'address': sample_addresses(args.index, n // 4, rng), 'boundary': sample_boundary(areas, n // 4, rng),
            'rural': sample_boxes(RURAL, n // 5, rng), 'celledge': sample_celledge(n // 20, rng),
            'outside': sample_boxes(OUTSIDE, n - n // 4 * 2 - n // 5 - n // 20, rng)}
    pts = np.concatenate(list(sets.values()))
    cat = np.concatenate([[k] * len(v) for k, v in sets.items()])
    print(f'{len(pts)} query points: ' + ', '.join(f'{k} {len(v)}' for k, v in sets.items()), flush=True)

    t = time.time()
    truth, polys = truth_by_layer(areas, pts)
    print(f'exact truth: {time.time() - t:.0f} s', flush=True)

    qpath, apath = os.path.join(args.work, 'queries.json'), os.path.join(args.work, 'answers.json')
    with open(qpath, 'w') as f:
        json.dump(pts.tolist(), f)
    subprocess.run(['node', os.path.join(HERE, 'validate_admin.mjs'), args.blob, qpath, apath], check=True)
    with open(apath) as f:
        out = json.load(f)
    ans = out['answers']
    reads = np.array(out['reads'])

    print('\nAgreement with exact point-in-polygon on the unsimplified boundaries (blob answer in the set of true geoids, or both empty):')
    print(f'{"layer":20s}' + ''.join(f'{c:>16s}' for c in [*sets, 'all']))
    far, dist_rows = [], []
    for layer, name in enumerate(LAYERS):
        cells = []
        for c in [*sets, 'all']:
            m = np.ones(len(pts), bool) if c == 'all' else cat == c
            ok = bad = 0
            for i in np.flatnonzero(m):
                got = set(filter(None, ans[i][layer].split('|')))
                want = truth[layer][i]
                if got == want or (got and got <= want):
                    ok += 1
                else:
                    bad += 1
                    if c == 'all':
                        ds = [dist_m(polys[layer][g], *pts[i]) for g in want | got if g in polys[layer]]
                        d = min(ds) if ds else float('nan')
                        dist_rows.append((name, cat[i], pts[i][0], pts[i][1], sorted(want), sorted(got), d))
            cells.append(f'{100 * ok / max(ok + bad, 1):8.3f}% ({bad:4d})')
        print(f'{name:20s}' + ''.join(f'{c:>16s}' for c in cells))
    print('  (disagreements in parentheses)')

    print('\nDisagreements: distance from the point to the nearest boundary of the true polygon or the blob\'s polygon (m):')
    for name in LAYERS:
        d = np.array([r[6] for r in dist_rows if r[0] == name])
        if len(d) == 0:
            print(f'  {name:20s} none')
            continue
        print(f'  {name:20s} n={len(d):4d}  median {np.median(d):5.1f}  p90 {np.percentile(d, 90):5.1f}  max {d.max():5.1f}  over 35 m: {(d > 35).sum()}')
    worst = sorted(dist_rows, key=lambda r: -(r[6] if r[6] == r[6] else 0))[:5]
    for r in worst:
        print(f'  worst: {r[0]} {r[1]} ({r[2]:.5f}, {r[3]:.5f}) true {r[4]} blob {r[5]} {r[6]:.1f} m')

    print(f'\nreads per query: max {reads.max()}, mean {reads.mean():.4f}; {int((reads == 1).sum())} queries read 1 block, {int((reads == 0).sum())} read none (point in no block: ocean, Canada)')
    print(f'Node: {out["cpu_ms_per_query"]:.2f} ms CPU per query (process CPU incl. file read and gunzip, no block cache), {out["wall_ms_per_query"]:.2f} ms wall; '
          f'blob.at() with the label {out["at_ms_per_query"]:.2f} ms wall')
    st = block_stats(args.blob)
    print('\nblob:', json.dumps(st))


if __name__ == '__main__':
    main()
