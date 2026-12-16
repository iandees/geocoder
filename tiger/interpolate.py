"""Load ADDRFEAT edges for a state and interpolate one synthetic point per house number per side.

usage: uv run --with duckdb python -I tiger/interpolate.py --states MN,OK [--offset 12] [--place centered|ends]
           [--max-per-side 500] [--year 2026] [--work DIR] [--city-source zip,place]

Writes (all in the work dir, NOT the final output; the coverage mask step produces the final parquet):
  <work>/db/<ST>.duckdb       edges table (scaled geometry gs, cos factor c), place polygons, side_city
  <work>/synth/<ST>.parquet   every synthetic point before masking
"""
import argparse
import json
import sys
import time
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (DEFAULT_WORK, DEFAULT_YEAR, OA_DIR, STATE_FIPS, ensure_spatial, expand_street,  # noqa: E402
                    norm_street, parse_states)
import re  # noqa: E402

_ORD = re.compile(r'^(\d+)(st|nd|rd|th)$')


def match_key(s):
    """Order-insensitive street key used ONLY for comparing TIGER names with OA/NAD names.
    norm_street() (reused from ../normalize.py) maps directionals/suffixes to short forms; we additionally
    strip ordinal suffixes (42nd -> 42) and sort the tokens so 'S 42nd St' == '42 ST S' == 'South 42nd Street'."""
    toks = []
    for t in norm_street(s).split():
        m = _ORD.match(t)
        toks.append(m.group(1) if m else t)
    return ' '.join(sorted(toks))


def title_city(c):
    if c and c.isupper():
        return c.title()
    return c


def register_udfs(con):
    for name, fn in (('expand_street', expand_street), ('match_key', match_key), ('title_city', title_city)):
        con.create_function(name, fn, ['VARCHAR'], 'VARCHAR')


def load_edges(con, st, raw_dir):
    zips = sorted(raw_dir.glob('tl_*_addrfeat.zip'))
    if not zips:
        raise SystemExit(f'no ADDRFEAT zips in {raw_dir}; run download.py first')
    con.execute('drop table if exists edges_raw')
    con.execute("""create table edges_raw(tlid bigint, fullname varchar, lfrom varchar, lto varchar,
        rfrom varchar, rto varchar, zipl varchar, zipr varchar, parl varchar, parr varchar, mtfcc varchar,
        geom geometry)""")
    for z in zips:
        con.execute("""insert into edges_raw select TLID, FULLNAME, LFROMHN, LTOHN, RFROMHN, RTOHN, ZIPL, ZIPR,
            PARITYL, PARITYR, EDGE_MTFCC, geom from st_read(?)
            where FULLNAME is not null and trim(FULLNAME) <> ''
              and (LFROMHN is not null or RFROMHN is not null)""", [f'/vsizip/{z}'])
    con.execute('drop table if exists edges')
    # scaled geometry: x multiplied by cos(lat) so 1 unit ~ 111 km in both axes (local equirectangular)
    con.execute("""create table edges as
        select row_number() over () as eid, *, cos(radians(st_y(st_startpoint(geom)))) as c
        from edges_raw where st_numpoints(geom) >= 2""")
    con.execute('alter table edges add column gs geometry')
    con.execute('update edges set gs = st_affine(geom, c, 0, 0, 1, 0, 0)')
    con.execute('drop table edges_raw')
    con.execute('create or replace table edges as select * from edges where st_length(gs) > 0')


def load_places(con, raw_dir):
    zs = sorted((raw_dir / 'place').glob('tl_*_place.zip'))
    con.execute('drop table if exists places')
    if not zs:
        con.execute('create table places(name varchar, geom geometry)')
        return
    con.execute('create table places as select NAME as name, geom from st_read(?)', [f'/vsizip/{zs[0]}'])


def build_zip_city(con, st):
    """postcode -> most common OA city (needs >=10 OA points and >=50% share), else missing."""
    con.execute('drop table if exists zip_city')
    files = list((OA_DIR / f'state={st}').glob('*.parquet'))
    con.execute('create table zip_city(zip varchar, city varchar, n bigint, share double, mlon double, mlat double)')
    if not files:
        return
    con.execute(f"""insert into zip_city
        with t as (select left(postcode,5) zip, lower(trim(city)) k, city, count(*) n
                   from read_parquet('{OA_DIR}/state={st}/*.parquet')
                   where length(postcode)>=5 and trim(city) <> '' and lower(trim(city)) not in ('unincorporated')
                   group by 1,2,3),
        k as (select zip, k, sum(n) n, arg_max(city, n) city from t group by 1,2),
        z as (select zip, sum(n) tot from k group by 1),
        r as (select k.zip, title_city(k.city) city, k.n, k.n::double / z.tot share,
                     row_number() over (partition by k.zip order by k.n desc) rk from k join z using (zip)),
        m as (select left(postcode,5) zip, median(lon) mlon, median(lat) mlat
              from read_parquet('{OA_DIR}/state={st}/*.parquet') where length(postcode)>=5 group by 1)
        select r.zip, r.city, r.n, r.share, m.mlon, m.mlat from r join m using (zip)
        where rk = 1 and n >= 10 and share >= 0.5""")


def interpolate(con, st, offset, place, max_per_side, city_source):
    t0 = time.time()
    stats = {}
    stats['edges_with_ranges'] = con.execute('select count(*) from edges').fetchone()[0]
    # --- sides -------------------------------------------------------------------------------------
    con.execute('drop table if exists sides_all')
    con.execute("""create table sides_all as
        select eid, 'L' side, lfrom f, lto t, parl par, zipl zip from edges where lfrom is not null
        union all
        select eid, 'R', rfrom, rto, parr, zipr from edges where rfrom is not null""")
    stats['side_ranges_total'] = con.execute('select count(*) from sides_all').fetchone()[0]
    num = "'^[0-9]{1,9}$'"
    stats['side_ranges_nonnumeric_skipped'] = con.execute(
        f"select count(*) from sides_all where not (regexp_matches(f,{num}) and regexp_matches(t,{num}))").fetchone()[0]
    con.execute('drop table if exists sides')
    con.execute(f"""create table sides as
        with a as (select eid, side, par, zip, f::bigint a, t::bigint b from sides_all
                   where regexp_matches(f,{num}) and regexp_matches(t,{num})),
        b as (select *, least(a,b) mn, greatest(a,b) mx,
                case when par in ('E','O','B') then par
                     when a%2 = b%2 then (case when a%2=0 then 'E' else 'O' end) else 'B' end p from a),
        c as (select *, case when p='B' then 1 else 2 end step,
                case when p='B' then mn when p='E' then mn + mn%2 else mn + 1 - mn%2 end start from b),
        d as (select *, case when mx=mn then mn else start end first,
                case when mx=mn then 1 else greatest(0, (mx-start)//step + 1) end k from c)
        select * from d where mx > 0""")
    stats['side_ranges_parity_inferred'] = con.execute(
        "select count(*) from sides where par is null or par not in ('E','O','B')").fetchone()[0]
    stats['side_ranges_over_cap_skipped'] = con.execute(
        f'select count(*) from sides where k > {max_per_side}').fetchone()[0]
    stats['side_ranges_empty_skipped'] = con.execute('select count(*) from sides where k < 1').fetchone()[0]
    stats['side_ranges_single_number'] = con.execute('select count(*) from sides where k = 1').fetchone()[0]
    stats['side_ranges_reversed'] = con.execute('select count(*) from sides where a > b').fetchone()[0]
    # --- names -------------------------------------------------------------------------------------
    con.execute('drop table if exists names')
    con.execute("""create table names as select fullname, expand_street(fullname) street, match_key(fullname) mkey
                   from (select distinct fullname from edges)""")
    # --- city per side -----------------------------------------------------------------------------
    con.execute('drop table if exists edge_place')
    con.execute("""create table edge_place as
        select e.eid, p.name place, st_x(e.mid) mx, st_y(e.mid) my
        from (select eid, st_lineinterpolatepoint(geom, 0.5) mid from edges) e
        left join places p on st_within(e.mid, p.geom)""")
    con.execute("""create or replace table edge_place as
        select eid, any_value(place) place, any_value(mx) mx, any_value(my) my from edge_place group by eid""")
    order = [s.strip() for s in city_source.split(',') if s.strip()]
    # OA postcodes are sometimes wrong (e.g. OK zip 73439 appears on Oklahoma City rows), so a ZIP's modal city is
    # only trusted within ZIP_RADIUS_DEG (~0.6 deg ~ 55 km) of the median position of that ZIP's OA points.
    parts = {'zip': 'case when abs(zc.mlon - ep.mx) < 0.6 and abs(zc.mlat - ep.my) < 0.6 then zc.city end',
             'place': 'ep.place'}
    expr = 'coalesce(' + ', '.join(parts[s] for s in order) + ", '')"
    con.execute('drop table if exists side_city')
    con.execute(f"""create table side_city as select s.eid, s.side, {expr} city
        from sides s left join zip_city zc on zc.zip = s.zip left join edge_place ep on ep.eid = s.eid""")
    # --- points ------------------------------------------------------------------------------------
    frac = '(i + 0.5) / k' if place == 'centered' else 'i::double / (k - 1)'
    out = Path(WORK) / 'synth'
    out.mkdir(parents=True, exist_ok=True)
    dest = out / (f'{st}.{TAG}.parquet' if TAG else f'{st}.parquet')
    con.execute(f"""copy (
        with x as (
          select s.eid, s.side, s.a, s.b, s.k, s.first, s.step, s.zip, unnest(generate_series(0, s.k - 1)) i
          from sides s where s.k between 1 and {max_per_side}),
        t as (select *, case when k = 1 then 0.5 else {frac} end fr from x),
        u as (select *, case when a <= b then fr else 1 - fr end tt from t),
        g as (select u.*, e.gs, e.c, e.tlid, e.fullname,
                st_lineinterpolatepoint(e.gs, tt) p,
                st_lineinterpolatepoint(e.gs, greatest(tt - 0.02, 0)) p0,
                st_lineinterpolatepoint(e.gs, least(tt + 0.02, 1)) p1 from u join edges e using (eid)),
        h as (select *, st_x(p) x, st_y(p) y, st_x(p1) - st_x(p0) dx, st_y(p1) - st_y(p0) dy,
                      case when side = 'L' then 1.0 else -1.0 end sg from g),
        v as (select *, sqrt(dx*dx + dy*dy) len from h)
        select (first + i * step)::varchar as number, n.street, '' as unit, sc.city,
               coalesce(v.zip, '') as postcode, '{st}' as state,
               round((x + sg * (-dy / len) * {offset} / 111000.0) / c, 6) as lon,
               round(y + sg * (dx / len) * {offset} / 111000.0, 6) as lat,
               'tiger_interp' as source, true as approximate, tlid, eid, side, n.mkey
        from v join names n using (fullname) join side_city sc using (eid, side)
        where len > 0 and (first + i * step) > 0
    ) to '{dest}' (format parquet, compression zstd)""")
    stats['synthetic_points'] = con.execute(f"select count(*) from read_parquet('{dest}')").fetchone()[0]
    stats['seconds'] = round(time.time() - t0, 1)
    return stats


def main():
    global WORK, TAG
    ap =argparse.ArgumentParser()
    ap.add_argument('--states', required=True)
    ap.add_argument('--year', type=int, default=DEFAULT_YEAR)
    ap.add_argument('--work', type=Path, default=DEFAULT_WORK)
    ap.add_argument('--offset', type=float, default=12.0, help='metres to shift toward the side of the street')
    ap.add_argument('--place', choices=['centered', 'ends'], default='centered',
                    help='centered: k points at (i+.5)/k along the edge; ends: first/last number at the edge ends')
    ap.add_argument('--max-per-side', type=int, default=500, help='skip a side whose range implies more points')
    ap.add_argument('--city-source', default='zip,place',
                    help="priority list: zip (most common OA city for the ZIP), place (TIGER PLACE polygon)")
    ap.add_argument('--skip-load', action='store_true', help='reuse edges already in the work db')
    ap.add_argument('--tag', default='', help='suffix for the synth output file (used for parameter experiments)')
    a = ap.parse_args()
    WORK = a.work
    TAG = a.tag
    (a.work / 'db').mkdir(parents=True, exist_ok=True)
    for st in parse_states(a.states):
        raw = a.work / 'raw' / str(a.year) / st
        con = duckdb.connect(str(a.work / 'db' / f'{st}.duckdb'))
        ensure_spatial(con)
        register_udfs(con)
        if not a.skip_load:
            load_edges(con, st, raw)
            load_places(con, raw)
        build_zip_city(con, st)
        stats = interpolate(con, st, a.offset, a.place, a.max_per_side, a.city_source)
        stats.update(state=st, offset_m=a.offset, place=a.place, max_per_side=a.max_per_side,
                     city_source=a.city_source)
        print(json.dumps(stats), flush=True)
        (a.work / 'synth' / (f'{st}.{a.tag}.stats.json' if a.tag else f'{st}.stats.json')).write_text(json.dumps(stats, indent=1))
        con.close()


WORK = DEFAULT_WORK
TAG = ''
if __name__ == '__main__':
    main()
