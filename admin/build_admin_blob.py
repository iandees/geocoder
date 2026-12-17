"""Write the administrative-area blob data/admin.agb: which state, county, place (city, town, CDP) and county subdivision
(township, town, CCD) contain a point, for /v1/reverse.

usage (repo root; run with uv, the packages are only needed here):
  uv run --no-project --with shapely --with pyshp --with numpy python -I admin/build_admin_blob.py
        [--raw data/admin_raw] [--places-raw data/places_raw] [--out data/admin.agb]
        [--tolerance 0.0003] [--max-raw 100000] [--max-depth 18] [--scale 100000] [--procs 8]

Sources (US Census Bureau, public domain), downloaded once into --raw and reused:
  https://www2.census.gov/geo/tiger/GENZ2025/shp/cb_2025_us_{state,county,place,cousub}_500k.zip   cartographic boundaries 1:500,000,
      clipped to the shoreline (so the open ocean and the Great Lakes are in no area). place and cousub are also looked up in
      <places-raw>/cb2025, where places/build_places.py keeps them.
  https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2026_Gazetteer/2026_Gaz_cousubs_national.zip
      only for FUNCSTAT: A is a county subdivision that is a functioning government (towns and townships of New England, NY, NJ,
      PA and the Midwest); the rest (C, F, N, S, ...) are flagged not functioning and kept: CCDs and other statistical areas, the
      "city" subdivision of a state where a city is also a place (F), a town consolidated with a city (C). A subdivision missing from
      the Gazetteer (the 2025 boundary vintage has some it lacks) is functioning when it is a township, town, village, borough or
      plantation of a state.
A download is data, never code: it is read with pyshp and the standard zipfile module only.

Names are the display names of the places blob: places/build_places.py clean_place() ("Minneapolis city" -> "Minneapolis", kind
"city"), clean_subdivision() ("Scio township" -> "Scio", "township"). Counties and states keep their Census names ("Hennepin
County", "Orleans Parish", "Anchorage Municipality"). The geoid is the Census Reporter form: 04000US27, 05000US27053,
16000US2743000, 06000US2705343000. Only the digits after "US" are stored (GEOID); the layer gives the prefix.

Tiling. The world [-180, 180) x [-90, 90) is a quadtree. A cell is split (children in the order of the 2-bit digit
(x bit << 1 | y bit)) until what it holds is at most --max-raw bytes before compression, or --max-depth is reached. A cell holds
every area of every layer that intersects it: a polygon clipped to the cell (shapely clip_by_rect) or, when the polygon covers the
whole cell, only its attributes ("covers"). Cells holding nothing (the ocean, Canada) are not written. A cell is one block of the
AGB1 container, so ONE range read answers a query for all four layers. Blocks come in Morton (Z-order) key order. The key of a
point is its (x, y) cell index at --max-depth with the bits interleaved (digit at each level = x bit << 1 | y bit), 2 * depth bits,
so every cell is a contiguous key range [first, end): the index has both, and a key that falls in a gap between blocks is nowhere.

Geometry is simplified once per layer before tiling with shapely.coverage_simplify (--tolerance degrees, 0.0003 = 33 m of
latitude), which keeps the shared borders of neighbouring polygons identical, so the simplified polygons of a layer leave no gap
and no overlap. Then it is clipped and quantized to --scale units per degree (1e5: 1.1 m).

Block (gzip of): varint ox, oy (the cell's south-west corner in units: round((lon + 180) * scale), round((lat + 90) * scale)),
varint nfeatures, then per feature, sorted by layer then geoid:
  u8 flags (bits 0-1 layer: 0 state, 1 county, 2 place, 3 county subdivision; bit 2 functioning; bit 3 covers the whole cell)
  u8 kind (0 none, else 1 + index into the index's "kinds")
  u8 n, n ASCII bytes: the GEOID digits   |   varint n, n UTF-8 bytes: the name
  if not covers: 4 zigzag varints (min x, min y, max x, max y of the clipped polygon relative to ox, oy), varint length of the
  rest in bytes, then the rest: varint nrings, per ring varint npoints, the first point as zigzag varints relative to ox, oy, then
  zigzag deltas; a ring is not repeated at its end. A point is inside the feature when an even number of its rings' edges
  lie to its right (even-odd: holes and multipolygons need nothing more).
Index extras ("admin"): format, scale, depth, ends (end key of each block; the index's keys are the first keys), layers, kinds,
states ({fips: [abbr, name]}), vintage, tolerance. worker/src/admin.js refuses a blob without it; the reverse reader refuses
this blob (it has no "spatial").
"""
import argparse
import gzip
import json
import multiprocessing
import os
import re
import struct
import sys
import time

import numpy as np
import shapefile
import shapely
from shapely.geometry import shape

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, '..')
sys.path.insert(0, os.path.join(ROOT, 'national'))
sys.path.insert(0, os.path.join(ROOT, 'places'))
from agb import write_index  # noqa: E402
import build_places as bp  # noqa: E402  (clean_place, clean_subdivision, fetch, ...: one set of name rules)

GENZ = 'https://www2.census.gov/geo/tiger/GENZ2025/shp/'
GAZ_COUSUBS = 'https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2026_Gazetteer/2026_Gaz_cousubs_national.zip'
LAYERS = ['state', 'county', 'place', 'cousub']
STATE_LAYER, COUNTY_LAYER, PLACE_LAYER, COUSUB_LAYER = range(4)


def locate(name, raw, places_raw):
    """Path of cb_2025_us_<name>_500k.zip: in raw, else in places_raw/cb2025, else downloaded into raw."""
    fn = f'cb_2025_us_{name}_500k.zip'
    for d in (raw, os.path.join(places_raw, 'cb2025')):
        if os.path.exists(os.path.join(d, fn)):
            bp.check_shp_zip(os.path.join(d, fn))
            return os.path.join(d, fn)
    dest = os.path.join(raw, fn)
    bp.fetch(GENZ + fn, dest, bp.check_shp_zip)
    return dest


def read_layer(path):
    r = shapefile.Reader(path)
    fields = [f[0] for f in r.fields[1:]]
    for rec, shp in zip(r.records(), r.shapes()):
        yield dict(zip(fields, rec)), shape(shp.__geo_interface__)


def cousub_name_kind(name, namelsad, lsad, state=''):
    """(display name, kind) of a county subdivision: township / town / plantation like the places blob, a city / village /
    borough like a place, else the Census name with its LSAD as the kind ("CCD" -> "ccd", "unorganized territory", ...)."""
    c = bp.clean_subdivision(namelsad)
    if c:
        return c
    m = bp.PLACE_RE.match(namelsad.strip())
    if m and lsad != '22':
        return bp.clean_place(namelsad, lsad, state)
    rest = namelsad[len(name):].strip().lower() if namelsad.startswith(name) else ''
    return name, rest or None


def load(args):
    """areas: list of dicts layer, name, kind, geoid, functioning, geom (unsimplified); states: {fips: [abbr, name]}."""
    gaz = os.path.join(args.places_raw, '2026_Gaz_cousubs_national.zip')
    if not os.path.exists(gaz):
        gaz = os.path.join(args.raw, '2026_Gaz_cousubs_national.zip')
        bp.fetch(GAZ_COUSUBS, gaz, bp.check_zip)
    funcstat = {r['GEOID']: r['FUNCSTAT'] for r in bp.read_gaz(gaz, None)}
    areas, states, kinds_fallback = [], {}, 0
    for r, g in read_layer(locate('state', args.raw, args.places_raw)):
        states[r['GEOID']] = [r['STUSPS'], r['NAME']]
        areas.append(dict(layer=STATE_LAYER, name=r['NAME'], kind=None, geoid=r['GEOID'], functioning=False, geom=g))
    for r, g in read_layer(locate('county', args.raw, args.places_raw)):
        areas.append(dict(layer=COUNTY_LAYER, name=r['NAMELSAD'], kind=None, geoid=r['GEOID'], functioning=False, geom=g))
    for r, g in read_layer(locate('place', args.raw, args.places_raw)):
        c = bp.clean_place(r['NAMELSAD'], r['LSAD'], r['STUSPS'])
        if not c:
            c, kinds_fallback = (r['NAME'], 'city'), kinds_fallback + 1
        areas.append(dict(layer=PLACE_LAYER, name=c[0], kind=c[1], geoid=r['GEOID'], functioning=False, geom=g))
    n_nogaz = n_guess = 0
    for r, g in read_layer(locate('cousub', args.raw, args.places_raw)):
        c = cousub_name_kind(r['NAME'], r['NAMELSAD'], r['LSAD'], r['STUSPS']) or (r['NAME'], None)
        f = funcstat.get(r['GEOID'])
        if f is None:
            # The 2025 boundary vintage has subdivisions the 2026 Gazetteer lacks (110 Arkansas townships, Guam, the Virgin Islands,
            # American Samoa, ...): a township, town, village, borough or plantation of a state is taken as functioning, the rest not
            n_nogaz += 1
            functioning = r['STATEFP'] <= '56' and c[1] in ('township', 'town', 'village', 'borough', 'plantation')
            n_guess += functioning
        else:
            functioning = f == 'A'
        areas.append(dict(layer=COUSUB_LAYER, name=c[0], kind=c[1], geoid=r['GEOID'], functioning=functioning, geom=g))
    print(f'loaded {len(areas)} areas ' + ', '.join(f'{sum(a["layer"] == i for a in areas)} {n}' for i, n in enumerate(LAYERS))
          + f'; {kinds_fallback} place names not cleaned; {n_nogaz} county subdivisions not in the 2026 Gazetteer ({n_guess} taken as functioning by their kind)', flush=True)
    return areas, states


def simplify_layers(areas, tol):
    """coverage_simplify per layer (shared borders stay shared). A layer whose coverage is not valid is simplified polygon by
    polygon instead (topology preserved, but neighbours may then differ by up to the tolerance)."""
    for layer, name in enumerate(LAYERS):
        idx = [i for i, a in enumerate(areas) if a['layer'] == layer]
        geoms = shapely.make_valid(np.array([areas[i]['geom'] for i in idx], dtype=object))
        before = shapely.get_num_coordinates(geoms).sum()
        if tol > 0:
            if shapely.coverage_is_valid(geoms):
                geoms = shapely.coverage_simplify(geoms, tol)
            else:
                print(f'  {name}: not a valid coverage, simplifying one by one', flush=True)
                geoms = shapely.simplify(geoms, tol, preserve_topology=True)
        for i, g in zip(idx, geoms):
            areas[i]['geom'] = g
        print(f'  {name}: {len(idx)} polygons, {before} -> {shapely.get_num_coordinates(geoms).sum()} vertices', flush=True)


# ---- encoding ------------------------------------------------------------------------------------------------------------

def varint(n, out):
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)


def zigzag(n):
    return (n << 1) ^ (n >> 63) if n < 0 else n << 1


def polys(g):
    """Polygon parts of a clip result (it can also hold lines or points where a polygon only touches the cell edge)."""
    return [p for p in shapely.get_parts(g) if p.geom_type == 'Polygon' and not p.is_empty]


def quant_ring(coords, ox, oy, scale):
    """Ring coordinates -> list of integer (x, y) relative to (ox, oy), the closing point dropped, repeats removed."""
    a = np.asarray(coords)
    x = np.rint((a[:, 0] + 180) * scale).astype(np.int64) - ox
    y = np.rint((a[:, 1] + 90) * scale).astype(np.int64) - oy
    pts = np.stack([x, y], 1)[:-1]
    if len(pts) > 1:
        keep = np.ones(len(pts), bool)
        keep[1:] = (np.diff(pts, axis=0) != 0).any(1)
        pts = pts[keep]
        if len(pts) > 1 and (pts[0] == pts[-1]).all():
            pts = pts[:-1]
    return pts


def encode_geometry(g, ox, oy, scale):
    """(bbox, bytes) of the rings of g, or None when nothing is left after quantizing."""
    rings = []
    for p in polys(g):
        for ring in (p.exterior, *p.interiors):
            pts = quant_ring(ring.coords, ox, oy, scale)
            if len(pts) >= 3:
                rings.append(pts)
    if not rings:
        return None
    allp = np.concatenate(rings)
    bbox = (int(allp[:, 0].min()), int(allp[:, 1].min()), int(allp[:, 0].max()), int(allp[:, 1].max()))
    out = bytearray()
    varint(len(rings), out)
    for pts in rings:
        varint(len(pts), out)
        d = np.diff(pts, axis=0, prepend=np.zeros((1, 2), np.int64))   # first point: relative to the origin
        for dx, dy in d.tolist():
            varint(zigzag(dx), out)
            varint(zigzag(dy), out)
    return bbox, bytes(out)


def est_bytes(g, scale):
    """Cheap size estimate of a clipped geometry: bytes of the zigzag varint deltas of all its coordinates."""
    c = shapely.get_coordinates(g)
    if len(c) < 2:
        return 8
    q = np.rint(c * scale).astype(np.int64)
    z = np.abs(np.diff(q, axis=0)).ravel() * 2
    return int(len(z) + (z >= 128).sum() + (z >= 16384).sum() + (z >= 2097152).sum()) + 8


def encode_block(feats, ox, oy, scale, kinds):
    """feats: list of (area, geometry or None for covers). Returns raw bytes, or None if nothing to write."""
    body, n = bytearray(), 0
    for a, g in sorted(feats, key=lambda f: (f[0]['layer'], f[0]['geoid'])):
        enc = None
        if g is not None:
            enc = encode_geometry(g, ox, oy, scale)
            if enc is None:
                continue
        flags = a['layer'] | (4 if a['functioning'] else 0) | (8 if g is None else 0)
        body.append(flags)
        body.append(0 if a['kind'] is None else 1 + kinds[a['kind']])
        gid = a['geoid'].encode('ascii')
        body.append(len(gid))
        body += gid
        nm = a['name'].encode('utf-8')
        varint(len(nm), body)
        body += nm
        if g is not None:
            bbox, geom = enc
            for v in bbox:
                varint(zigzag(v), body)
            varint(len(geom), body)
            body += geom
        n += 1
    if n == 0:
        return None
    head = bytearray()
    varint(ox, head)
    varint(oy, head)
    varint(n, head)
    return bytes(head + body), n


# ---- tiling --------------------------------------------------------------------------------------------------------------

def tile(areas, args, kinds):
    """Depth-first quadtree split. Yields (first_key, end_key, raw, nfeatures, depth) in key order."""
    D, scale = args.max_depth, args.scale
    geoms = np.array([a['geom'] for a in areas], dtype=object)
    out = []

    def cell_box(ix, iy, d):
        w, h = 360 / 2 ** d, 180 / 2 ** d
        return -180 + ix * w, -90 + iy * h, -180 + (ix + 1) * w, -90 + (iy + 1) * h

    def visit(ix, iy, d, key, items):
        """items: list of (area index, geometry piece or None = covers this cell)."""
        if not items:
            return
        x0, y0, x1, y1 = cell_box(ix, iy, d)
        est = sum(30 + len(areas[i]['name']) + (0 if g is None else est_bytes(g, scale)) for i, g in items)
        if est <= args.max_raw or d >= D:
            ox, oy = round((x0 + 180) * scale), round((y0 + 90) * scale)
            r = encode_block([(areas[i], g) for i, g in items], ox, oy, scale, kinds)
            if r:
                out.append((key, key + 4 ** (D - d), r[0], r[1], d))
            return
        mx, my = (x0 + x1) / 2, (y0 + y1) / 2
        for dig in range(4):
            cx, cy = ix * 2 + (dig >> 1), iy * 2 + (dig & 1)
            bx0, by0, bx1, by1 = cell_box(cx, cy, d + 1)
            sub = []
            for i, g in items:
                if g is None:
                    sub.append((i, None))
                    continue
                gx0, gy0, gx1, gy1 = shapely.bounds(g)
                if gx0 >= bx1 or gx1 <= bx0 or gy0 >= by1 or gy1 <= by0:
                    continue
                if gx0 >= bx0 and gx1 <= bx1 and gy0 >= by0 and gy1 <= by1:
                    piece = g
                else:
                    piece = shapely.clip_by_rect(g, bx0, by0, bx1, by1)
                    ps = polys(piece)
                    if not ps:
                        continue
                    piece = ps[0] if len(ps) == 1 else shapely.multipolygons(ps)
                if abs(shapely.area(piece) - (bx1 - bx0) * (by1 - by0)) <= 1e-9 * (bx1 - bx0) * (by1 - by0):
                    piece = None
                sub.append((i, piece))
            visit(cx, cy, d + 1, key + dig * 4 ** (D - d - 1), sub)

    visit(0, 0, 0, 0, [(i, g) for i, g in enumerate(geoms)])
    return out


def compress(item):
    return gzip.compress(item, 9, mtime=0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--raw', default=os.path.join(ROOT, 'data', 'admin_raw'))
    ap.add_argument('--places-raw', default=os.path.join(ROOT, 'data', 'places_raw'))
    ap.add_argument('--out', default=os.path.join(ROOT, 'data', 'admin.agb'))
    ap.add_argument('--tolerance', type=float, default=0.0003, help='simplification tolerance in degrees (0 = none)')
    ap.add_argument('--max-raw', type=int, default=100000, help='split a cell holding more than this many bytes (estimate, before gzip)')
    ap.add_argument('--max-depth', type=int, default=18)
    ap.add_argument('--scale', type=int, default=100000, help='coordinate units per degree')
    ap.add_argument('--procs', type=int, default=8)
    args = ap.parse_args()
    t0 = time.time()
    os.makedirs(args.raw, exist_ok=True)
    areas, states = load(args)
    print(f'simplifying (tolerance {args.tolerance} deg)', flush=True)
    simplify_layers(areas, args.tolerance)
    kinds = {k: i for i, k in enumerate(sorted({a['kind'] for a in areas if a['kind']}))}
    print(f'tiling ({time.time() - t0:.0f} s)', flush=True)
    cells = tile(areas, args, kinds)
    print(f'{len(cells)} blocks, compressing ({time.time() - t0:.0f} s)', flush=True)
    keys, ends, offsets, nfeat, raw_sizes, gz_sizes = [], [], [0], 0, [], []
    with open(args.out, 'wb') as out, multiprocessing.Pool(args.procs) as pool:
        for (k, e, raw, n, d), gz in zip(cells, pool.imap(compress, [c[2] for c in cells], chunksize=16)):
            assert not keys or k >= ends[-1]
            keys.append(k)
            ends.append(e)
            out.write(gz)
            offsets.append(offsets[-1] + len(gz))
            nfeat += n
            raw_sizes.append(len(raw))
            gz_sizes.append(len(gz))
        extra = {'admin': {
            'format': 'admin-tiles-1', 'scale': args.scale, 'depth': args.max_depth, 'ends': ends, 'layers': LAYERS,
            'kinds': sorted(kinds, key=kinds.get), 'states': states, 'vintage': 'Census cartographic boundaries GENZ2025 1:500,000',
            'tolerance_deg': args.tolerance}}
        index_bytes = write_index(out, nfeat, keys, offsets, extra)
    gz = np.array(gz_sizes)
    depth = np.array([c[4] for c in cells])
    size = os.path.getsize(args.out)
    stats = dict(file_bytes=size, blocks=len(cells), features=nfeat, index_bytes=index_bytes,
                 gz_mean=float(gz.mean()), gz_p50=float(np.percentile(gz, 50)), gz_p99=float(np.percentile(gz, 99)),
                 gz_max=int(gz.max()), raw_max=int(max(raw_sizes)), largest_block=int(np.argmax(gz)),
                 largest_block_key=int(keys[int(np.argmax(gz))]), depth_hist={int(d): int((depth == d).sum()) for d in sorted(set(depth))},
                 tolerance_deg=args.tolerance, seconds=round(time.time() - t0))
    with open(args.out + '.stats.json', 'w') as f:
        json.dump(stats, f, indent=1)
    print(json.dumps(stats), flush=True)


if __name__ == '__main__':
    main()
