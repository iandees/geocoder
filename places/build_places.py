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

Rows: every place (all FUNCSTAT values), plus county subdivisions with FUNCSTAT A (towns and townships that govern, as in
New England, NY, NJ, PA, the Midwest). A subdivision with the same normalized name as a place in the same state and an internal
point within 5 km is the same community, and only the place is kept. Census suffixes are stripped from the name
("Springfield city" -> "Springfield", "Scio township" -> "Scio", "Nashville-Davidson metropolitan government (balance)" ->
"Nashville") and kept as `kind`: city, town, village, borough, township, municipality, plantation, cdp, comunidad, zona urbana.

Same container as data/addresses.agb (national/agb.py documents it), one line per place and key:
  key \t name \t state \t kind \t geoid \t population \t land_km2 \t lon \t lat \n
  key         lowercase ASCII words joined by spaces, from the normalizer (worker/src/normalize.js, through
              national/normalize_cli.mjs, so build and request agree). A place is written under EVERY distinct key of
              normCity(name) ("st paul": Saint/Fort/Mount folded), normCityPlain(name) (as spelled) and, because the Gazetteer
              spells "St. Paul", the plain key with st/ft/mt spelled out ("saint paul", so the half-typed "sain" finds it).
  name        display name, accents kept ("La Canada Flintridge" is stored "La Cañada Flintridge")
  geoid       Census Reporter form: 16000US<7-digit place GEOID> for places, 06000US<10-digit> for county subdivisions
  population  ACS 5-year estimate, empty if unknown
Lines are sorted by key, then population descending, then name and geoid. The reader is worker/src/places.js
(openBlob(readRange, parsePlaceLine)).
"""
import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'national'))
from agb import write_blob  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
UA = 'Mozilla/5.0 (compatible; addressgeocoder-build)'
SAME_COMMUNITY_KM = 5.0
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
PLACE_RE = re.compile(r'^(.*\S)\s+(' + '|'.join(re.escape(s) for s, _ in sorted(PLACE_SUFFIXES, key=lambda t: -len(t[0]))) + r')$', re.I)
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--raw', default='data/places_raw')
    ap.add_argument('--out', default='data/places.agb')
    ap.add_argument('--work', default='data/work/places')
    ap.add_argument('--block-bytes', type=int, default=262144)
    ap.add_argument('--gaz-year', default='2026')
    ap.add_argument('--acs-year', default='2024')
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
                         lat=float(r['INTPTLAT']), lon=float(r['INTPTLONG']), area=int(r['ALAND']) / 1e6, sub=False))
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
                             lat=float(r['INTPTLAT']), lon=float(r['INTPTLONG']), area=int(r['ALAND']) / 1e6, sub=True))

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
    same, same_big = [], []
    for s in sub_rows:
        twin = [p for p in by_name.get((s['state'], nc[s['name']]), []) if km((p['lat'], p['lon']), (s['lat'], s['lon'])) <= SAME_COMMUNITY_KM]
        if twin:
            same.append((s, twin[0]))
            continue
        rows.append(s)
    for s, p in same:
        ps, pp = pop.get(s['fq']), pop.get(p['fq'])
        if ps and (not pp or ps > 3 * pp):
            same_big.append((s['name'], s['state'], ps, p['raw'], pp))
    n_dedup = len(same)

    lines = []
    for r in rows:
        # "St. Paul" is how the Gazetteer spells Saint Paul: a third key spells St/Ft/Mt out, so "sain" finds it
        spelled = ' '.join(SPELLED.get(w, w) for w in npl[r['name']].split())
        keys = sorted({k for k in (nc[r['name']], npl[r['name']], spelled) if k})
        if not keys:
            continue
        clean = lambda v: re.sub(r'[\t\n\r\x1f]', ' ', v)
        fields = [clean(r['name']), r['state'], r['kind'], r['geoid'], '' if r['pop'] is None else str(r['pop']),
                  f'{r["area"]:.2f}', f'{r["lon"]:.6f}', f'{r["lat"]:.6f}']
        for k in keys:
            lines.append((k, -(r['pop'] or 0), r['name'], r['geoid'], '\t'.join([k] + fields)))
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
    print(f'consolidated governments cleaned: ' + '; '.join(f'{r["raw"]} -> {r["name"]}' for r in rows
                                                            if not r['sub'] and ('government' in r['raw'] or '(balance)' in r['raw'] or r['raw'].count('/') or 'urban county' in r['raw'])))


if __name__ == '__main__':
    main()
