"""Turn TIGER/Line ADDRFEAT address ranges into one parquet file per state: one row per street SIDE with a numeric range.

usage (repo root; run tiger/download.py first, same --raw):
  uv run --no-project --with duckdb --with pyarrow python -I tiger/build_ranges.py --states MN,DC
        [--raw data/tiger_raw] [--year 2026] [--out data/tiger_ranges] [--index data/national_index_v2] [--procs 8]
  --states US = 50 states + DC + PR

Output data/tiger_ranges/state=XX/data.parquet, columns:
  street       FULLNAME as TIGER gives it
  street_norm  worker/src/normalize.js normStreet (through national/normalize_cli.mjs), the address blob's normalizer
  from_n,to_n  integers in the direction of the edge geometry (from_n belongs to the first vertex, even when it is larger)
  parity       E (even numbers only), O (odd only) or B (both). The file's PARITYL/R is kept when the endpoints agree with
               it; otherwise it is derived from the endpoints (same parity -> E or O, mixed -> B)
  side         L or R, relative to the geometry's direction
  zip          5 digits or ''
  state, city  see below
  geom         the edge as an encoded polyline (precision 5, lat/lon order)
  tlid         TIGER edge id (an edge has one row per alias name)
Also data/tiger_ranges/report.csv: per state counties, edges read, side rows kept, skipped counts, seconds.

Skipped sides (counted separately): non-numeric house numbers (hyphenated, lettered, grid style; anything not 1-9 digits),
one end missing, both ends 0, street name that normalizes to nothing. Exact duplicate rows are dropped.

City (ADDRFEAT has none), first hit wins: (1) the most common city of the address index for this ZIP in this state
(data/national_index_v2; needs >= 10 addresses and >= 50% share), (2) the name of the TIGER PLACE polygon that contains the
edge's midpoint, (3) ''.
"""
import argparse
import csv
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from multiprocessing import Pool
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_YEAR, STATE_FIPS, parse_states  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
NORMALIZE_CLI = REPO / 'national' / 'normalize_cli.mjs'
NUM = r'^[0-9]{1,9}$'
COORD = re.compile(r'-?\d+(?:\.\d+)?')


def encode_polyline(wkt):
    """WKT LINESTRING (lon lat, ...) -> Google encoded polyline, precision 5, lat/lon order."""
    v = [float(x) for x in COORD.findall(wkt)]
    out, plat, plon = [], 0, 0
    for lon, lat in zip(v[0::2], v[1::2]):
        ilat, ilon = math.floor(lat * 1e5 + 0.5), math.floor(lon * 1e5 + 0.5)
        for d in (ilat - plat, ilon - plon):
            d = ~(d << 1) if d < 0 else d << 1
            while d >= 0x20:
                out.append(chr((0x20 | (d & 0x1F)) + 63))
                d >>= 5
            out.append(chr(d + 63))
        plat, plon = ilat, ilon
    return ''.join(out)


def load_spatial(con):
    try:
        con.execute('load spatial')
    except Exception:
        con.execute('install spatial')
        con.execute('load spatial')


def county_job(job):
    """Read one county zip, write its side rows (before normalization) to a small parquet file. Returns counts."""
    zpath, place_zip, dest = job
    con = duckdb.connect()
    con.execute('set threads=1')
    load_spatial(con)
    src = f'/vsizip/{zpath}'
    con.execute('create table e as select TLID tlid, FULLNAME fullname, LFROMHN lf, LTOHN lt, RFROMHN rf, RTOHN rt, '
                'ZIPL zl, ZIPR zr, PARITYL pl, PARITYR pr, geom from st_read(?)', [src])
    read = con.execute('select count(*) from e').fetchone()[0]
    named = "fullname is not null and trim(fullname) <> ''"
    # sides that carry any range text at all; everything else is just a road with no addresses
    con.execute(f"""create table s as
        select tlid, fullname, 'L' side, lf f, lt t, zl z, pl par from e where {named} and (lf is not null or lt is not null)
        union all
        select tlid, fullname, 'R', rf, rt, zr, pr from e where {named} and (rf is not null or rt is not null)""")
    with_range = con.execute('select count(*) from s').fetchone()[0]
    skipped_missing = con.execute('select count(*) from s where f is null or t is null').fetchone()[0]
    skipped_nonnum = con.execute(
        f"select count(*) from s where f is not null and t is not null and not (regexp_matches(f,'{NUM}') and regexp_matches(t,'{NUM}'))"
    ).fetchone()[0]
    con.execute(f"""create table k as
        select * from (select tlid, fullname, side, try_cast(f as bigint) a, try_cast(t as bigint) b, z, par from s
                       where regexp_matches(f,'{NUM}') and regexp_matches(t,'{NUM}')) where a > 0 or b > 0""")
    skipped_zero = con.execute(f"select count(*) from s where regexp_matches(f,'{NUM}') and regexp_matches(t,'{NUM}')").fetchone()[0] \
        - con.execute('select count(*) from k').fetchone()[0]
    con.execute("""create table k2 as select distinct tlid, fullname, side, a, b,
        case when regexp_matches(z, '^[0-9]{5}$') then z else '' end zip,
        case when par = 'B' then 'B'
             when a % 2 = b % 2 and ((par = 'E' and a % 2 = 0) or (par = 'O' and a % 2 = 1)) then par
             when a % 2 = b % 2 then (case when a % 2 = 0 then 'E' else 'O' end)
             else 'B' end parity,
        (par is null or par not in ('E','O','B') or (par <> 'B' and not (a % 2 = b % 2 and ((par = 'E') = (a % 2 = 0))))) fixed
        from k""")
    fixed = con.execute('select count(*) from k2 where fixed').fetchone()[0]
    place = {}
    if place_zip and os.path.exists(place_zip):
        con.execute('create table places as select NAME name, geom from st_read(?)', [f'/vsizip/{place_zip}'])
        for tlid, name in con.execute(
                "select e.tlid, any_value(p.name) from (select tlid, any_value(geom) g from e where tlid in (select tlid from k2) group by tlid) e "
                "join places p on st_within(st_lineinterpolatepoint(e.g, 0.5), p.geom) group by e.tlid").fetchall():
            place[tlid] = name
    wkt = dict(con.execute('select tlid, any_value(st_astext(geom)) from e where tlid in (select tlid from k2) group by tlid').fetchall())
    rows = con.execute('select tlid, fullname, side, a, b, zip, parity from k2').fetchall()
    poly = {}
    cols = {n: [] for n in ('tlid', 'street', 'from_n', 'to_n', 'parity', 'side', 'zip', 'place', 'geom')}
    for tlid, name, side, a, b, zip_, parity in rows:
        g = poly.get(tlid)
        if g is None:
            g = poly[tlid] = encode_polyline(wkt[tlid])
        for c, v in zip(cols, (tlid, name, a, b, parity, side, zip_, place.get(tlid, ''), g)):
            cols[c].append(v)
    pq.write_table(pa.table(cols), dest, compression='zstd')
    return dict(read=read, with_range=with_range, kept=len(rows), nonnum=skipped_nonnum, missing=skipped_missing,
                zero=skipped_zero, fixed=fixed)


def normalize_all(values):
    """Normalize street names with the Worker's own normalizer, in bulk (same as national/build_national.py)."""
    if not values:
        return []
    r = subprocess.run(['node', str(NORMALIZE_CLI), 'street'], input='\n'.join(json.dumps(v) for v in values) + '\n',
                       capture_output=True, text=True, check=True)
    out = [json.loads(line) for line in r.stdout.splitlines()]
    assert len(out) == len(values), (len(out), len(values))
    return out


def zip_city_table(con, index_dir, st):
    """zip -> most common city in the address index for this state, trusted at >= 10 addresses and >= 50% share."""
    f = f'{index_dir}/state={st}/data.parquet'
    con.execute('create or replace table zc(zip varchar, zcity varchar)')
    if not os.path.exists(f):
        return
    rows = con.execute(f"""
        with t as (select zip, city, count(*) n from read_parquet('{f}')
                   where length(zip) = 5 and trim(coalesce(city, '')) <> '' and lower(trim(city)) <> 'unincorporated' group by 1, 2),
        z as (select zip, sum(n) tot from t group by 1),
        r as (select t.zip, t.city, t.n, t.n::double / z.tot share, row_number() over (partition by t.zip order by t.n desc) rk
              from t join z using (zip))
        select zip, city from r where rk = 1 and n >= 10 and share >= 0.5""").fetchall()
    # the index keeps the source's spelling, often upper case
    if rows:
        con.executemany('insert into zc values (?, ?)', [(z, c.title() if c.isupper() else c) for z, c in rows])


def do_state(st, a, pool):
    t0 = time.time()
    fips = STATE_FIPS[st]
    raw = Path(a.raw) / str(a.year) / st
    zips = sorted(glob.glob(f'{raw}/tl_{a.year}_{fips}*_addrfeat.zip'))
    place_zip = next(iter(glob.glob(f'{raw}/place/tl_*_place.zip')), None)
    tmp = Path(a.work) / st
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    jobs = [(z, place_zip, str(tmp / (Path(z).stem + '.parquet'))) for z in zips]
    tot = dict(read=0, with_range=0, kept=0, nonnum=0, missing=0, zero=0, fixed=0)
    for r in pool.imap_unordered(county_job, jobs):
        for k in tot:
            tot[k] += r[k]
    con = duckdb.connect()
    con.execute(f"set memory_limit='{a.memory}'; set threads={a.procs}")
    con.execute(f"create table raw as select * from read_parquet('{tmp}/*.parquet')")
    names = [r[0] for r in con.execute('select distinct street from raw').fetchall()]
    con.execute('create table nm(street varchar, street_norm varchar)')
    con.executemany('insert into nm values (?, ?)', list(zip(names, normalize_all(names))))
    zip_city_table(con, a.index, st)
    out_dir = Path(a.out) / f'state={st}'
    out_dir.mkdir(parents=True, exist_ok=True)
    con.execute(f"""copy (
        select r.street, nm.street_norm, r.from_n::int as from_n, r.to_n::int as to_n, r.parity, r.side, r.zip,
               '{st}' as state, coalesce(zc.zcity, nullif(r.place, ''), '') as city, r.geom, r.tlid
        from raw r join nm using (street) left join zc on zc.zip = r.zip
        where nm.street_norm <> ''
        order by nm.street_norm, r.zip, r.tlid, r.side
    ) to '{out_dir}/data.parquet' (format parquet, compression zstd)""")
    written = con.execute(f"select count(*) from read_parquet('{out_dir}/data.parquet')").fetchone()[0]
    noname = tot['kept'] - written
    shutil.rmtree(tmp, ignore_errors=True)
    return dict(state=st, counties=len(zips), edges_read=tot['read'], edges_with_range_text=tot['with_range'],
                side_rows_kept=written, skipped_nonnumeric=tot['nonnum'], skipped_one_end_missing=tot['missing'],
                skipped_zero=tot['zero'], skipped_empty_street_norm=noname, parity_fixed=tot['fixed'],
                seconds=round(time.time() - t0, 1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--states', required=True)
    ap.add_argument('--raw', default='data/tiger_raw')
    ap.add_argument('--year', type=int, default=DEFAULT_YEAR)
    ap.add_argument('--out', default='data/tiger_ranges')
    ap.add_argument('--index', default='data/national_index_v2')
    ap.add_argument('--work', default='data/work/tiger_ranges')
    ap.add_argument('--procs', type=int, default=8)
    ap.add_argument('--memory', default='12GB')
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    rep_path = Path(a.out) / 'report.csv'
    report = {}
    if rep_path.exists():   # keep rows of states not rebuilt now
        report = {r['state']: r for r in csv.DictReader(open(rep_path))}
    with Pool(a.procs) as pool:
        for st in parse_states(a.states):
            r = do_state(st, a, pool)
            print(json.dumps(r), flush=True)
            report[st] = r
            with open(rep_path, 'w', newline='') as f:
                w = csv.DictWriter(f, fieldnames=list(r))
                w.writeheader()
                for k in sorted(report):
                    w.writerow(report[k])


if __name__ == '__main__':
    main()
