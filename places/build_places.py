"""Write the places blob data/places.agb: US cities, towns, villages, CDPs and functioning county subdivisions, for
geocoding a query that has no street address ("Springfield, IL", "saint paul", "minneap").

usage (repo root; standard library only, plus node for the normalizer):
  uv run --no-project python -I places/build_places.py [--raw data/places_raw] [--out data/places.agb]
        [--work data/work/places] [--block-bytes 262144] [--gaz-year 2026] [--acs-year 2024]

Sources (US Census Bureau, public domain), downloaded once into --raw (untracked) and reused on the next run:
  - Gazetteer national files, https://www2.census.gov/geo/docs/maps-data/data/gazetteer/<year>_Gazetteer/:
    <year>_Gaz_place_national.zip (incorporated places and CDPs) and <year>_Gaz_cousubs_national.zip (county subdivisions).
    Pipe-delimited: name, FUNCSTAT, land area, internal point.
  - Population: ACS 5-year table B01003 (total population), column B01003_E001, from the table-based summary file
    https://www2.census.gov/programs-surveys/acs/summary_file/<year>/table-based-SF/data/5YRData/acsdt5y<year>-b01003.dat
    (one file, every geography, joined on the Gazetteer's GEOIDFQ). The ACS API (api.census.gov) answers every request with a
    redirect to "missing key" since 2026, so it cannot be used without an API key; the summary file holds the same estimates.
    A row with no estimate gets an empty population (unknown), never a made-up number.

  - Wikidata (CC0), places/wikidata_fetch.py: the item (QID, sitelink count) of every row, joined on the GNIS Feature ID (Gazetteer
    ANSICODE = P590), with the FIPS 55-3 place code (P774) as a second candidate for places; responses cached in
    <raw>/wikidata/, so a rerun is offline. Without a cache and without network the build still succeeds, with no QIDs/sitelinks.
  - Census cartographic boundary files cb_<year>_us_place_500k.zip and cb_<year>_us_cousub_500k.zip (GENZ<year>): the bounding box
    of each polygon, read from the .shp record headers with the standard library (no geometry), joined on GEOID.

Rows: every place (all FUNCSTAT values), plus county subdivisions with FUNCSTAT A (towns and townships that govern, as in
New England, NY, NJ, PA, the Midwest). A subdivision with the same normalized name as a place in the same state and an internal
point within 15 km (25 km if the same county) is the same community, and only the place is kept, with the larger population of
the two and the Wikidata item with more sitelinks. Census suffixes are stripped from the name
("Springfield city" -> "Springfield", "Scio township" -> "Scio", "Nashville-Davidson metropolitan government (balance)" ->
"Nashville") and kept as `kind`: city, town, village, borough, township, municipality, plantation, cdp, comunidad, zona urbana.

Same container as data/addresses.agb (national/agb.py documents it), one line per place and key:
  key \t name \t state \t kind \t geoid \t population \t land_km2 \t lon \t lat \t wikidata \t sitelinks \t county \t qualifier
      \t west \t south \t east \t north \n   (qualifier: county, or "kind, county", put in the label of every place but the most
      important one of a (normalized name, state); box: 5 decimals, empty if unknown, west > east across the antimeridian)
  key         lowercase ASCII words joined by spaces, from the normalizer (worker/src/normalize.js, through
              national/normalize_cli.mjs, so build and request agree). A place is written under EVERY distinct key of
              normCity(name) ("st paul": Saint/Fort/Mount folded), normCityPlain(name) (as spelled) and, because the Gazetteer
              spells "St. Paul", the plain key with st/ft/mt spelled out ("saint paul", so the half-typed "sain" finds it).
  name        display name, accents kept ("La Canada Flintridge" is stored "La Cañada Flintridge")
  geoid       Census Reporter form: 16000US<7-digit place GEOID> for places, 06000US<10-digit> for county subdivisions
  population  ACS 5-year estimate, empty if unknown
Lines are sorted by key, then importance descending (importance() below; the Worker computes the same number), then name and geoid. The reader is worker/src/places.js
(openBlob(readRange, parsePlaceLine)).
"""
import argparse
import collections
import json
import math
import os
import random
import re
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'national'))
from agb import write_blob  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wikidata_fetch  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
UA = 'Mozilla/5.0 (compatible; addressgeocoder-build)'
# A county subdivision and a place of the same state with the same normalized name are the same community when their internal
# points are within SAME_COMMUNITY_KM, or within SAME_COMMUNITY_FAR_KM and in the same county (README, "Place names").
SAME_COMMUNITY_KM = 15.0
SAME_COMMUNITY_FAR_KM = 25.0
SPELLED = {'st': 'saint', 'ft': 'fort', 'mt': 'mount'}


def fetch(url, dest, check):
    """Download url to dest unless it exists; check(path) must raise if the file is not what it claims. Sequential, with a
    pause between downloads and a back-off on HTTP 429/503."""
    if os.path.exists(dest):
        check(dest)
        return
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    for attempt in range(6):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=120) as r, open(dest + '.part', 'wb') as f:
                while chunk := r.read(1 << 20):
                    f.write(chunk)
            check(dest + '.part')
            os.replace(dest + '.part', dest)
            print(f'downloaded {url} ({os.path.getsize(dest)} bytes)', flush=True)
            time.sleep(2)
            return
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503):
                raise
            wait = 10 * 2 ** attempt
            print(f'HTTP {e.code} for {url}, waiting {wait}s', flush=True)
            time.sleep(wait)
    raise RuntimeError(f'could not download {url}')


def check_zip(path):
    with zipfile.ZipFile(path) as z:
        bad = z.testzip()
        if bad or not z.namelist():
            raise RuntimeError(f'{path}: not a valid zip ({bad})')


def check_acs(path):
    with open(path, encoding='utf-8') as f:
        head = f.readline().strip()
    if head != 'GEO_ID|B01003_E001|B01003_M001':
        raise RuntimeError(f'{path}: unexpected header {head!r}')


def read_gaz(zip_path, out_dir):
    """The one .txt in the zip as a list of dicts (pipe-delimited, header row)."""
    with zipfile.ZipFile(zip_path) as z:
        name = [n for n in z.namelist() if n.endswith('.txt')][0]
        text = z.read(name).decode('utf-8')
    lines = text.splitlines()
    cols = [c.strip() for c in lines[0].split('|')]
    return [dict(zip(cols, (v.strip() for v in l.split('|')))) for l in lines[1:] if l.strip()]


# Census suffixes of a place name, longest first, with the kind each gives. The first group are consolidated governments,
# whose names may carry the county ("Nashville-Davidson", "Louisville/Jefferson County").
CONSOLIDATED = ('consolidated government', 'metropolitan government', 'metro government', 'unified government',
                'urban county')
PLACE_SUFFIXES = [(s, 'city') for s in CONSOLIDATED] + [
    ('city and borough', 'city'), ('zona urbana', 'zona urbana'), ('comunidad', 'comunidad'),
    ('municipality', 'municipality'), ('corporation', 'town'), ('borough', 'borough'), ('village', 'village'),
    ('town', 'town'), ('city', 'city'), ('cdp', 'cdp'),
]
PLACE_RE = re.compile(r'^(.*?\S)\s+(' + '|'.join(re.escape(s) for s, _ in sorted(PLACE_SUFFIXES, key=lambda t: -len(t[0]))) + r')$', re.I)
KIND_OF = {s: k for s, k in PLACE_SUFFIXES}
SUB_RE = re.compile(r'^(.*\S)\s+(charter township|township|town|plantation)$', re.I)
SUB_KIND = {'charter township': 'township', 'township': 'township', 'town': 'town', 'plantation': 'plantation'}
LEADING_OF = re.compile(r'^(?:village|town|city|township|borough) of (?=\S+)', re.I)


def clean_place(name, lsad, state=''):
    """(display name, kind) of a Gazetteer place name, or None."""
    n = name.strip()
    n = re.sub(r'\s*\(balance\)$', '', n, flags=re.I)
    balance = n != name.strip()
    n = re.sub(r'\s*\([^)]*\)', '', n)                  # "Hartford (Croton) village": the alternate name
    kind, suffix = None, None
    m = PLACE_RE.match(n)
    if m:
        n, suffix = m.group(1), m.group(2).lower()
        kind = KIND_OF[suffix]
    consolidated = balance or suffix in CONSOLIDATED or lsad in ('00', 'UG', 'UC', 'CG', 'MG')
    if kind is None:
        kind = 'city' if consolidated else None
    if consolidated:
        # "Nashville-Davidson", "Louisville/Jefferson County", "Butte-Silver Bow", "Lynchburg, Moore County": the first part
        m = re.match(r'^(.+?)\s*(?:[-/]|,\s*)\s*(?:.+ County|Silver Bow|Fayette|Davidson)$', n) or re.match(r'^([^-/]+)[-/].+$', n)
        if m:
            n = m.group(1).strip()
    if kind == 'city' and lsad == '25' and re.match(r'^[A-Z][A-Za-z. ]+ Town$', n) and state == 'MA':
        n = n[:-5]                                      # Massachusetts: "Amherst Town city" is the city-form town Amherst
    if n == 'Urban Honolulu':
        n = 'Honolulu'
    n = re.sub(r',\s*Village of Islands$', '', n)       # "Islamorada, Village of Islands"
    n = LEADING_OF.sub('', n).strip()
    return (n, kind or 'city') if n else None


def clean_subdivision(name):
    m = SUB_RE.match(name.strip())
    if not m:
        return None
    n = LEADING_OF.sub('', re.sub(r'\s*\([^)]*\)', '', m.group(1))).strip()
    if not n or re.search(r'\d', n):                    # "Township 1", "District 4": a number, not a name
        return None
    return n, SUB_KIND[m.group(2).lower()]


def node_normalize(mode, values, work):
    """values -> normalized values, with national/normalize_cli.mjs (the code the Worker runs)."""
    inp = os.path.join(work, f'norm_{mode}_in.jsonl')
    with open(inp, 'w', encoding='utf-8') as f:
        f.write('\n'.join(json.dumps(v, ensure_ascii=False) for v in values) + '\n')
    with open(inp, 'rb') as f:
        r = subprocess.run(['node', os.path.join(ROOT, 'national', 'normalize_cli.mjs'), mode], stdin=f,
                           capture_output=True, check=True)
    out = [json.loads(l) for l in r.stdout.decode('utf-8').splitlines()]
    assert len(out) == len(values), (mode, len(out), len(values))
    return out


def km(a, b):
    r = math.pi / 180
    h = math.sin((b[0] - a[0]) * r / 2) ** 2 + math.cos(a[0] * r) * math.cos(b[0] * r) * math.sin((b[1] - a[1]) * r / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


CELL = 0.25   # degrees, grid cell of the county lookup


def build_grid(subs):
    """County-subdivision internal points by (state, cell): every subdivision (all FUNCSTAT) of the Gazetteer, whose GEOID
    starts with the 5-digit county FIPS."""
    g = {}
    for r in subs:
        lat, lon = float(r['INTPTLAT']), float(r['INTPTLONG'])
        g.setdefault((r['USPS'], int(lat // CELL), int(lon // CELL)), []).append((lat, lon, r['GEOID'][:5]))
    return g


def nearest_county(grid, st, lat, lon):
    """(county FIPS, unsure) for a point: the county of the nearest county subdivision's internal point in the state. The
    Gazetteer has no county for a place, and the repo has no county polygons, so this is an approximation: it is wrong for a
    place near a county line whose neighbouring subdivision centroid is nearer. unsure is True when the nearest subdivision
    of a different county is less than 1.5x as far as the nearest one."""
    kx, ky = 111.32 * math.cos(math.radians(lat)), 110.57
    ci, cj = int(lat // CELL), int(lon // CELL)
    for rad in range(1, 40):
        cand = []
        for i in range(ci - rad, ci + rad + 1):
            for j in range(cj - rad, cj + rad + 1):
                cand += grid.get((st, i, j), [])
        if not cand:
            continue
        d = sorted((math.hypot((la - lat) * ky, (lo - lon) * kx), c) for la, lo, c in cand)
        if d[0][0] <= rad * CELL * min(kx, ky):          # nothing outside the searched square can be nearer
            other = next((x for x, c in d if c != d[0][1]), None)
            return d[0][1], other is not None and other < 1.5 * d[0][0]
    return None, True


SETTLEMENT_RE = re.compile(r'city|town|village|borough|township|census-designated|unincorporated|human settlement|municipality|'
                           r'hamlet|community|locality|settlement|plantation|county subdivision|civil|parish|metropolis|capital', re.I)


def pick_item(cands):
    """The Wikidata item for a GNIS id when there are several: prefer one whose instance-of is a settlement kind (city, town,
    township, CDP, ...) over a school or a post office that shares the id, then the one with more sitelinks."""
    return max(cands, key=lambda it: (it.get('fips', False) or any(SETTLEMENT_RE.search(l) for _, l in it['types']),
                                      it['sitelinks'], -int(it['qid'][1:])))


def check_shp_zip(path):
    check_zip(path)
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
    if not any(n.endswith('.shp') for n in names) or not any(n.endswith('.dbf') for n in names):
        raise RuntimeError(f'{path}: no .shp/.dbf inside')


def read_boxes(zip_path):
    """{GEOID: (west, south, east, north)} from a Census cartographic boundary shapefile zip, with the standard library. Each
    polygon record carries its own bounding box, so no geometry is processed, except for a record that spans more than 180
    degrees of longitude (it crosses the antimeridian: the Aleutians): there the box is computed from the points as west =
    the smallest longitude east of the meridian, east = the largest longitude west of it, so west > east (GeoJSON convention)."""
    with zipfile.ZipFile(zip_path) as z:
        shp = z.read([n for n in z.namelist() if n.endswith('.shp')][0])
        dbf = z.read([n for n in z.namelist() if n.endswith('.dbf')][0])
    nrec, hlen, rlen = struct.unpack('<IHH', dbf[4:12])
    fields, off, pos = {}, 0, 32
    while dbf[pos] != 0x0D:
        fname = dbf[pos:pos + 11].split(b'\0')[0].decode('ascii')
        fields[fname] = (1 + off, int(dbf[pos + 16]))
        off += dbf[pos + 16]
        pos += 32
    if 'GEOID' not in fields:
        raise RuntimeError(f'{zip_path}: no GEOID field')
    go, gl = fields['GEOID']
    geoids = [dbf[hlen + i * rlen + go: hlen + i * rlen + go + gl].decode('ascii').strip() for i in range(nrec)]
    out, p, i = {}, 100, 0
    while p + 8 <= len(shp) and i < nrec:
        (clen,) = struct.unpack('>i', shp[p + 4:p + 8])
        body = p + 8
        (stype,) = struct.unpack('<i', shp[body:body + 4])
        if stype in (5, 15, 25):                         # polygon, polygonZ, polygonM
            w, s, e, n = struct.unpack('<4d', shp[body + 4:body + 36])
            if e - w > 180:
                nparts, npts = struct.unpack('<2i', shp[body + 36:body + 44])
                pts = struct.unpack(f'<{2 * npts}d', shp[body + 44 + 4 * nparts: body + 44 + 4 * nparts + 16 * npts])
                lons = pts[0::2]
                east_side = [x for x in lons if x >= 0]
                west_side = [x for x in lons if x < 0]
                if east_side and west_side:
                    w, e = min(east_side), max(west_side)
            out[geoids[i]] = (w, s, e, n)
        p = body + 2 * clen
        i += 1
    if i != nrec:
        raise RuntimeError(f'{zip_path}: {i} shape records, {nrec} dbf records')
    return out


SITELINK_WEIGHT = 2.0
SITELINK_FLOOR = 20            # about the median item of a US place: fewer sitelinks (or no item) earns no bonus and no penalty
KIND_PENALTY = {'township': 3.0, 'cdp': 0.5, 'comunidad': 0.5, 'zona urbana': 0.5}


def importance(pop, sitelinks, kind, has_item=None):
    """ln(1 + population) + 2 ln(max(sitelinks, 20) / 20) - kind penalty. The same number is computed by worker/src/places.js
    (which documents the measurements behind it); here it orders the lines of one key, so the Worker's row cap keeps the best."""
    return (math.log1p(pop or 0) + SITELINK_WEIGHT * math.log(max(sitelinks or 0, SITELINK_FLOOR) / SITELINK_FLOOR)
            - KIND_PENALTY.get(kind, 0.0))


def report(rows, all_rows, same, n_pop_carried, conflicts, wd, wd_stats, cb, args, n_hgroups, n_hunres, nc):
    pct = lambda a, b: f'{a}/{b} = {100 * a / b:.1f}%' if b else '0/0'
    print(f'merged {len(same)} subdivisions into same-named places within {SAME_COMMUNITY_KM:g} km (or {SAME_COMMUNITY_FAR_KM:g} km in the same '
          f'county); population carried over from the subdivision for {n_pop_carried} places')
    # Wikidata
    if wd:
        for label, sel in (('places (before merge)', [r for r in all_rows if not r['sub']]),
                           ('county subdivisions (before merge)', [r for r in all_rows if r['sub']]),
                           ('final rows', rows)):
            print(f'wikidata item, {label}: {pct(sum(1 for r in sel if r["item"]), len(sel))}')
        top = sorted(rows, key=lambda r: -(r['pop'] or 0))[:2000]
        print(f'wikidata item, 2,000 most populous final rows: {pct(sum(1 for r in top if r["item"]), len(top))}')
        multi = sum(1 for r in all_rows if r['n_items'] > 1)
        print(f'GNIS ids with more than one item: {multi}; items claimed by two rows: {len(conflicts)} (kept for the row whose name '
              f'matches the label): {conflicts[:6]}')
        def norm(s):
            return re.sub(r'[^a-z0-9]', '', (s or '').lower())
        bad = [r for r in all_rows if r['item'] and r['item']['label'] and norm(r['name']) not in norm(r['item']['label'])
               and norm(r['item']['label']) not in norm(r['name'])]
        print(f'joins where the item label and our name do not contain each other: {len(bad)} of {sum(1 for r in all_rows if r["item"])}; first 25:')
        for r in bad[:25]:
            print(f'   {r["raw"]}, {r["state"]} ({r["gnis"]}) -> {r["item"]["qid"]} {r["item"]["label"]!r} {[l for _, l in r["item"]["types"]][:2]}')
        rnd = random.Random(1)
        pool = [r for r in rows if r['item']]
        print('spot check, 30 random joins (our name, state, kind -> QID, label, sitelinks, types):')
        for r in rnd.sample(pool, 30):
            print(f'   {r["name"]}, {r["state"]} [{r["kind"]}] -> {r["item"]["qid"]} {r["item"]["label"]!r} sl={r["item"]["sitelinks"]} {[l for _, l in r["item"]["types"]][:2]}')
        sizes = sorted(r['item']['sitelinks'] for r in rows if r['item'])
        print(f'sitelinks: median {sizes[len(sizes) // 2]}, p90 {sizes[int(len(sizes) * .9)]}, p99 {sizes[int(len(sizes) * .99)]}, max {sizes[-1]}')
    # counties
    with_c = sum(1 for r in rows if r['county'])
    unsure = sum(1 for r in rows if not r['sub'] and r['county_unsure'])
    print(f'county name: {pct(with_c, len(rows))} rows; places whose county came from the nearest subdivision and is unsure: '
          f'{pct(unsure, sum(1 for r in rows if not r["sub"]))}')
    print(f'same name and state: {n_hgroups} groups with more than one place; {n_hunres} still have two rows with the same county/kind; '
          f'rows with a county in the label: {sum(1 for r in rows if r["qual"])}')
    # boxes
    for label, sel in (('places', [r for r in all_rows if not r['sub']]), ('county subdivisions', [r for r in all_rows if r['sub']]),
                       ('final rows', rows)):
        print(f'bounding box, {label} (Cartographic Boundary {args.cb_year}): {pct(sum(1 for r in sel if r.get("box")), len(sel))}')
    nobox = [r for r in rows if not r['box']]
    print(f'rows with no box: {len(nobox)}; by state: ' + ', '.join(f'{k} {v}' for k, v in sorted(
        collections.Counter(r['state'] for r in nobox).items(), key=lambda kv: -kv[1])[:12]) + '; first 8: '
        + '; '.join(f'{r["name"]}, {r["state"]} [{r["kind"]}] {r["geoid"]}' for r in nobox[:8]))
    boxed = [r for r in rows if r['box']]
    def area(r):
        w, s, e, n = r['box']
        return ((e - w) % 360) * (n - s) * 111.32 * 110.57 * math.cos(math.radians((s + n) / 2))
    print('antimeridian rows (west > east): ' + '; '.join(f'{r["name"]}, {r["state"]} {r["box"]}' for r in boxed if r['box'][0] > r['box'][2]))
    print('10 largest boxes (km2):')
    for r in sorted(boxed, key=lambda r: -area(r))[:10]:
        print(f'   {area(r):>10,.0f}  {r["name"]}, {r["state"]} [{r["kind"]}] land {r["area"]:,.0f}')
    print('10 largest box area / land area (land >= 1 km2):')
    for r in sorted([r for r in boxed if r['area'] >= 1], key=lambda r: -area(r) / r['area'])[:10]:
        print(f'   {area(r) / r["area"]:>8,.0f}x  {r["name"]}, {r["state"]} [{r["kind"]}] box {area(r):,.0f} land {r["area"]:,.1f}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--raw', default='data/places_raw')
    ap.add_argument('--out', default='data/places.agb')
    ap.add_argument('--work', default='data/work/places')
    ap.add_argument('--block-bytes', type=int, default=262144)
    ap.add_argument('--gaz-year', default='2026')
    ap.add_argument('--acs-year', default='2024')
    ap.add_argument('--cb-year', default='2025', help='vintage of the cartographic boundary files (bounding boxes)')
    ap.add_argument('--no-wikidata', action='store_true', help='skip the Wikidata fetch (sitelinks and QIDs left empty)')
    ap.add_argument('--procs', type=int, default=4)
    args = ap.parse_args()
    os.makedirs(args.work, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    t0 = time.time()

    gy, ay = args.gaz_year, args.acs_year
    gbase = f'https://www2.census.gov/geo/docs/maps-data/data/gazetteer/{gy}_Gazetteer'
    place_zip = f'{args.raw}/gaz{gy}/{gy}_Gaz_place_national.zip'
    sub_zip = f'{args.raw}/gaz{gy}/{gy}_Gaz_cousubs_national.zip'
    acs_path = f'{args.raw}/acs{ay}/acsdt5y{ay}-b01003.dat'
    fetch(f'{gbase}/{gy}_Gaz_place_national.zip', place_zip, check_zip)
    fetch(f'{gbase}/{gy}_Gaz_cousubs_national.zip', sub_zip, check_zip)
    fetch(f'https://www2.census.gov/programs-surveys/acs/summary_file/{ay}/table-based-SF/data/5YRData/acsdt5y{ay}-b01003.dat',
          acs_path, check_acs)
    cy = args.cb_year
    cb = {}
    for kind in ('place', 'cousub'):
        zp = f'{args.raw}/cb{cy}/cb_{cy}_us_{kind}_500k.zip'
        try:
            fetch(f'https://www2.census.gov/geo/tiger/GENZ{cy}/shp/cb_{cy}_us_{kind}_500k.zip', zp, check_shp_zip)
            cb[kind] = read_boxes(zp)
        except Exception as e:                      # offline without the cache: no boxes, the rest of the build goes on
            print(f'WARNING: no cartographic boundary file for {kind} ({e}); bounding boxes will be empty', flush=True)
            cb[kind] = {}

    pop = {}
    with open(acs_path, encoding='utf-8') as f:
        next(f)
        for line in f:
            g, e, _ = line.rstrip('\n').split('|')
            if g.startswith(('1600000US', '0600000US')) and e.lstrip('-').isdigit() and int(e) >= 0:
                pop[g] = int(e)

    rows = []   # dicts: name, kind, state, geoid, geoidfq, lat, lon, area, from_sub
    places, subs = read_gaz(place_zip, args.work), read_gaz(sub_zip, args.work)
    dropped_names = []
    for r in places:
        c = clean_place(r['NAME'], r['LSAD'], r['USPS'])
        if not c:
            dropped_names.append(r['NAME'])
            continue
        rows.append(dict(name=c[0], kind=c[1], state=r['USPS'], geoid='16000US' + r['GEOID'], fq=r['GEOIDFQ'], raw=r['NAME'],
                         lat=float(r['INTPTLAT']), lon=float(r['INTPTLONG']), area=int(r['ALAND']) / 1e6, sub=False,
                         gnis=r['ANSICODE'].lstrip('0'), gid=r['GEOID']))
    n_places = len(rows)
    sub_rows = []
    n_sub_a = 0
    for r in subs:
        if r['FUNCSTAT'] != 'A':
            continue
        n_sub_a += 1
        c = clean_subdivision(r['NAME'])
        if not c:
            dropped_names.append(r['NAME'])
            continue
        sub_rows.append(dict(name=c[0], kind=c[1], state=r['USPS'], geoid='06000US' + r['GEOID'], fq=r['GEOIDFQ'], raw=r['NAME'],
                             lat=float(r['INTPTLAT']), lon=float(r['INTPTLONG']), area=int(r['ALAND']) / 1e6, sub=True,
                             gnis=r['ANSICODE'].lstrip('0'), gid=r['GEOID'], county5=r['GEOID'][:5]))

    # Wikidata: the item of every place and subdivision, joined on the GNIS Feature ID (Gazetteer ANSICODE = Wikidata P590)
    wd, wd_stats, county_names, fips = {}, None, {}, {}
    if not args.no_wikidata:
        gnis_ids = {r['ANSICODE'] for r in places} | {r['ANSICODE'] for r in subs if r['FUNCSTAT'] == 'A'}
        wd, wd_stats = wikidata_fetch.fetch_all(gnis_ids, f'{args.raw}/wikidata')
        county_names = wikidata_fetch.fetch_counties(f'{args.raw}/wikidata')
        fips, fips_missing = wikidata_fetch.fetch_fips_places({r['GEOID'][:2] for r in places}, f'{args.raw}/wikidata')
        wd_stats['requests_missing'] += fips_missing
        if wd_stats['dead'] or wd_stats['requests_missing']:
            print(f'WARNING: Wikidata incomplete ({wd_stats}); rows without an item have no sitelinks and rank on population alone', flush=True)
        if not wd:
            print('WARNING: no Wikidata data (offline, no cache): the importance signal is absent from this build', flush=True)
    item_of = {}
    n_fips_better = 0
    for r in rows + sub_rows:
        c = list(wd.get(r['gnis'], []))
        r['n_items'] = len(c)
        gnis_pick = pick_item(c) if c else None
        if not r['sub']:                      # FIPS 55-3 place code "SS-PPPPP" (state FIPS, place FIPS = the GEOID)
            c += [dict(it, fips=True) for it in fips.get(f'{r["gid"][:2]}-{r["gid"][2:]}', [])]
        r['item'] = pick_item(c) if c else None
        if r['item'] and gnis_pick and r['item']['qid'] != gnis_pick['qid']:
            n_fips_better += 1
            r['gnis_item'] = gnis_pick
        elif r['item'] and not gnis_pick:
            r['gnis_item'] = None
    print(f'Wikidata item chosen through the FIPS place code instead of (or because there was none by) the GNIS id: '
          f'{sum(1 for r in rows + sub_rows if "gnis_item" in r)}; replacing a GNIS item: {n_fips_better}; first 12 replacements: '
          + '; '.join(f'{r["raw"]} {r["state"]}: {r["gnis_item"]["qid"]} sl={r["gnis_item"]["sitelinks"]} -> {r["item"]["qid"]} sl={r["item"]["sitelinks"]}'
                      for r in [r for r in rows + sub_rows if r.get('gnis_item')][:12]))
    # one place per item: an item claimed by two rows stays with the row whose name is closest to the item's label
    claims = {}
    for r in rows + sub_rows:
        if r['item']:
            claims.setdefault(r['item']['qid'], []).append(r)
    conflicts = []
    for q, rs in claims.items():
        if len(rs) > 1:
            conflicts.append((q, [(r['raw'], r['state']) for r in rs]))
            lab = (rs[0]['item']['label'] or '').lower()
            keep = max(enumerate(rs), key=lambda t: (t[1]['name'].lower() == lab, not t[1]['sub'], -t[0]))[1]
            for r in rs:
                if r is not keep:
                    r['item'] = None

    # county: a subdivision's is in its GEOID; a place's is that of the nearest subdivision internal point (approximate)
    grid = build_grid(subs)
    for r in rows:
        r['county5'], r['county_unsure'] = nearest_county(grid, r['state'], r['lat'], r['lon'])
    for r in sub_rows:
        r['county_unsure'] = False
    all_rows = rows + sub_rows      # before subdivisions are merged into places (for the report)

    # normalize every distinct display name once, both spellings
    names = sorted({r['name'] for r in rows + sub_rows})
    nc = dict(zip(names, node_normalize('city', names, args.work)))
    npl = dict(zip(names, node_normalize('cityplain', names, args.work)))

    # a county subdivision is the same community as a place of the same state, normalized name and a point within 5 km
    for r in rows + sub_rows:
        r['pop'] = pop.get(r['fq'])
    # a place with no population estimate that duplicates one that has it ("Louisville city", inactive, next to the
    # consolidated "Louisville/Jefferson County metro government (balance)") is dropped
    by_name = {}
    for r in rows:
        by_name.setdefault((r['state'], nc[r['name']]), []).append(r)
    twins_dropped = [r for r in rows if r['pop'] is None and any(
        o is not r and o['pop'] is not None and km((o['lat'], o['lon']), (r['lat'], r['lon'])) <= 25
        for o in by_name[(r['state'], nc[r['name']])])]
    rows = [r for r in rows if not any(r is d for d in twins_dropped)]
    by_name = {}
    for r in rows:
        by_name.setdefault((r['state'], nc[r['name']]), []).append(r)
    for r in rows + sub_rows:
        r['box'] = cb['cousub' if r['sub'] else 'place'].get(r['gid'])
    same, same_big = [], []
    for s in sub_rows:
        near = [(km((p['lat'], p['lon']), (s['lat'], s['lon'])), p) for p in by_name.get((s['state'], nc[s['name']]), [])]
        d, p = min(near, key=lambda t: t[0]) if near else (None, None)
        if p and (d <= SAME_COMMUNITY_KM or (d <= SAME_COMMUNITY_FAR_KM and p['county5'] == s['county5'])):
            same.append((s, p, d))
            continue
        rows.append(s)
    # the merged row is the place (its name, kind, geoid, point and box), with the larger population of the two and the item
    # with more sitelinks of the two ("Islip CDP" 17k stands for "Islip town" 339k)
    n_pop_carried = 0
    for s, p, d in same:
        ps, pp = pop.get(s['fq']), pop.get(p['fq'])
        if ps and (not pp or ps > 3 * pp):
            same_big.append((s['name'], s['state'], ps, p['raw'], pp))
        if ps and (p['pop'] is None or ps > p['pop']):
            p['pop'] = ps
            n_pop_carried += 1
        if s['item'] and (not p['item'] or s['item']['sitelinks'] > p['item']['sitelinks']):
            p['item'] = s['item']
    n_dedup = len(same)

    # county names and importance; a place whose (normalized name, state) another place shares gets its county in the label,
    # except the most important one
    for r in rows:
        r['county'] = county_names.get(r['county5'], '') if r.get('county5') else ''
        r['sl'] = r['item']['sitelinks'] if r['item'] else None
        r['imp'] = importance(r['pop'], r['sl'], r['kind'], r['item'] is not None)
        r['qual'] = ''
    homonyms = {}
    for r in rows:
        homonyms.setdefault((r['state'], nc[r['name']]), []).append(r)
    n_homonym_groups = n_homonym_unresolved = 0
    for g in homonyms.values():
        if len(g) < 2:
            continue
        n_homonym_groups += 1
        g.sort(key=lambda r: (-r['imp'], r['name'], r['geoid']))
        for r in g[1:]:
            r['qual'] = r['county']
        # two of them in the same county ("Rutland" the village and "Rutland" the township, both in LaSalle County): the kind too
        counts = collections.Counter(r['qual'] for r in g)
        for r in g[1:]:
            if counts[r['qual']] > 1:
                r['qual'] = f'{r["kind"]}, {r["county"]}' if r['county'] else r['kind']
        if len({r['qual'] for r in g}) < len(g):
            n_homonym_unresolved += 1

    lines = []
    for r in rows:
        # "St. Paul" is how the Gazetteer spells Saint Paul: a third key spells St/Ft/Mt out, so "sain" finds it
        spelled = ' '.join(SPELLED.get(w, w) for w in npl[r['name']].split())
        keys = sorted({k for k in (nc[r['name']], npl[r['name']], spelled) if k})
        if not keys:
            continue
        clean = lambda v: re.sub(r'[\t\n\r\x1f]', ' ', v)
        fields = [clean(r['name']), r['state'], r['kind'], r['geoid'], '' if r['pop'] is None else str(r['pop']),
                  f'{r["area"]:.2f}', f'{r["lon"]:.6f}', f'{r["lat"]:.6f}',
                  r['item']['qid'] if r['item'] else '', '' if r['sl'] is None else str(r['sl']), clean(r['county']), clean(r['qual'])]
        fields += [f'{v:.5f}' for v in r['box']] if r['box'] else ['', '', '', '']
        for k in keys:
            lines.append((k, -r['imp'], r['name'], r['geoid'], '\t'.join([k] + fields)))
    lines.sort(key=lambda t: t[:4])
    lines_path = f'{args.work}/lines.tsv'
    with open(lines_path, 'w', encoding='utf-8', newline='\n') as f:
        for t in lines:
            f.write(t[4] + '\n')
    s = write_blob(lines_path, args.out, args.block_bytes, args.procs)
    os.remove(lines_path)

    print(f'gazetteer {gy}: {len(places)} places, {len(subs)} county subdivisions ({n_sub_a} with FUNCSTAT A); population ACS {ay} 5-year B01003 ({len(pop)} place/subdivision estimates)')
    print(f'rows kept: {sum(1 for r in rows if not r["sub"])} places + {sum(1 for r in rows if r["sub"])} county subdivisions = {len(rows)} distinct places; '
          f'{n_dedup} subdivisions dropped as the same community as a place; {len(twins_dropped)} places without population dropped as '
          f'duplicates ({", ".join(r["raw"] + " " + r["state"] for r in twins_dropped[:8])}); {len(dropped_names)} names dropped (no usable name / numbered)')
    print(f'with population {sum(1 for r in rows if r["pop"] is not None)}, without {sum(1 for r in rows if r["pop"] is None)}')
    print(f'blob lines {s["rows"]}, blocks {s["blocks"]}, file {os.path.getsize(args.out) / 1e6:.2f} MB, index {s["index_bytes"] / 1e3:.1f} KB gz, '
          f'raw {s["raw_total"] / 1e6:.1f} MB, largest block {s["max_gz"] / 1e3:.0f} KB gz / {s["max_rows"]} rows, {time.time() - t0:.0f}s')
    groups = {}
    for t in lines:
        groups[t[0]] = groups.get(t[0], 0) + 1
    print('largest key groups:')
    for k, n in sorted(groups.items(), key=lambda kv: (-kv[1], kv[0]))[:12]:
        print(f'  {n:5d}  {k}')
    print('30 most populous after cleaning:')
    for r in sorted(rows, key=lambda r: -(r['pop'] or 0))[:30]:
        print(f'  {r["pop"] or 0:>9,}  {r["name"]}, {r["state"]}  [{r["kind"]}]  <- {r["raw"]}')
    print('dropped subdivisions much larger than the place they were merged into (kept place only):')
    for t in sorted(same_big, key=lambda t: -t[2])[:15]:
        print(f'  {t[0]}, {t[1]}: subdivision {t[2]:,} vs place {t[3]!r} {t[4] if t[4] is not None else "?"}')
    print(f'  ({len(same_big)} in all)')
    odd = [r for r in rows if re.search(r'[()/\d,]|\b(county|CDP|government|balance|and borough|municipality)\b', r['name'], re.I)]
    print(f'{len(odd)} cleaned names still contain a bracket, slash, comma, digit, "County", "CDP" or government word; first 40:')
    for r in odd[:40]:
        print(f'  {r["name"]}, {r["state"]}  [{r["kind"]}] <- {r["raw"]}')
    report(rows, all_rows, same, n_pop_carried, conflicts, wd, wd_stats, cb, args, n_homonym_groups, n_homonym_unresolved, nc)
    print(f'consolidated governments cleaned: ' + '; '.join(f'{r["raw"]} -> {r["name"]}' for r in rows
                                                            if not r['sub'] and ('government' in r['raw'] or '(balance)' in r['raw'] or r['raw'].count('/') or 'urban county' in r['raw'])))


if __name__ == '__main__':
    main()
