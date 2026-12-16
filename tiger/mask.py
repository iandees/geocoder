"""Coverage mask: drop synthetic points wherever better (real) address data exists.

usage: uv run --with duckdb --with numpy python -I tiger/mask.py --states MN,OK
           [--method edge|grid] [--radius 50] [--min-count 1] [--min-per-100m 0] [--name-match]
           [--grid-m 100] [--grid-min 1] [--no-exact-dedupe] [--nad 'GLOB.parquet'] [--tag TAG]

Inputs
  <work>/synth/<ST>[.TAG].parquet  from interpolate.py (every synthetic point, unmasked)
  <work>/db/<ST>.duckdb            edges table (from interpolate.py)
  data/us_by_state/state=<ST>/*.parquet   OpenAddresses real points (always used)
  --nad GLOB   OPTIONAL extra real points (NAD or anything else): parquet with at least `lon`, `lat` (DOUBLE);
               optional `street` (VARCHAR, used for same-street matching), `number`, `postcode`, `state`
               (if `state` exists only rows for the state being processed are used).
Output
  data/tiger_interp/state=<ST>/part-0.parquet  (override root with --out)

Mask methods (all thresholds are parameters; see README for the evidence behind the defaults)
  edge: per ADDRFEAT edge, count real points within --radius metres of the edge line (and, with --name-match,
        only those whose normalised street key equals the edge's). The edge is dropped (both sides) when
        count >= --min-count AND count per 100 m of edge >= --min-per-100m.
  grid: per synthetic point, drop it when its --grid-m metre cell holds >= --grid-min real points.
On top of either method, unless --no-exact-dedupe, any synthetic point whose (street key, number, postcode) also
exists among the real points is dropped (exact duplicate), even on a surviving edge.
"""
import argparse
import json
import sys
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_WORK, OA_DIR, OUT_DIR, ensure_spatial, parse_states  # noqa: E402
from interpolate import register_udfs  # noqa: E402

FINAL_COLS = 'number, street, unit, city, postcode, state, lon, lat, source, approximate, tlid'


def build_real(con, st, nad=None, name='real', oa_sql=None):
    """Create table `name`(lon, lat, number, zip, mkey, src) from OA (+ optional NAD parquet).
    oa_sql, if given, is a full SELECT returning (number, street, postcode, lon, lat) to use instead of OA."""
    oa = oa_sql or f"""select number, street, postcode, lon, lat
        from read_parquet('{OA_DIR}/state={st}/*.parquet')"""
    con.execute(f'drop table if exists {name}')
    con.execute(f"""create table {name} as
        select lon, lat, number, left(coalesce(postcode,''),5) zip, match_key(street) mkey, 'oa' src from ({oa})
        where lon is not null and lat is not null""")
    if nad:
        cols = {r[0] for r in con.execute(f"describe select * from read_parquet('{nad}')").fetchall()}
        need = {'lon', 'lat'} - cols
        if need:
            raise SystemExit(f'--nad parquet is missing columns {need}')
        g = lambda c, d: c if c in cols else d  # noqa: E731
        flt = f"where state = '{st}'" if 'state' in cols else ''
        con.execute(f"""insert into {name} select lon, lat, {g('number', "''")}::varchar,
            left(coalesce({g('postcode', "''")}::varchar,''),5),
            match_key({g('street', "''")}::varchar), 'nad' from read_parquet('{nad}') {flt}""")
    con.execute(f'alter table {name} add column pt geometry')
    con.execute(f'update {name} set pt = st_point(lon, lat)')


def edge_stats(con, real, radius, out='edge_stats'):
    """Per edge: number of real points within `radius` m of the edge (n_any) and of those with the same
    street key (n_same). Candidates come from an R-tree spatial join on the edge bbox grown by `radius`;
    the exact test is point-to-polyline distance in a local equirectangular metric (edges.gs/c)."""
    con.execute('drop table if exists edge_env')
    con.execute(f"""create table edge_env as
        select e.eid, e.gs, e.c, n.mkey, st_length(e.gs) * 111000 len_m,
          st_makeenvelope(st_xmin(e.geom) - {radius} / (111000.0 * e.c), st_ymin(e.geom) - {radius} / 111000.0,
                          st_xmax(e.geom) + {radius} / (111000.0 * e.c), st_ymax(e.geom) + {radius} / 111000.0) env
        from edges e join names n using (fullname)""")
    con.execute(f'drop table if exists {out}')
    con.execute(f"""create table {out} as
        select e.eid, count(*) n_any, count(*) filter (where r.mkey = e.mkey) n_same
        from edge_env e join {real} r on st_intersects(e.env, r.pt)
        where st_distance(e.gs, st_point(r.lon * e.c, r.lat)) * 111000 <= {radius}
        group by e.eid""")


def masked_edges_sql(stats, name_match, min_count, min_per_100m):
    col = 'n_same' if name_match else 'n_any'
    return f"""select s.eid from {stats} s join edge_env e using (eid)
               where s.{col} >= {min_count} and s.{col} * 100.0 / greatest(e.len_m, 1) >= {min_per_100m}"""


def build_grid(con, real, cell_m):
    """Per-state grid: cells of ~cell_m metres (lon step widened by cos(mean lat))."""
    lat0 = con.execute(f'select avg(lat) from {real}').fetchone()[0] or 40.0
    import math
    dy = cell_m / 111000.0
    dx = dy / math.cos(math.radians(lat0))
    con.execute('drop table if exists grid_counts')
    con.execute(f"""create table grid_counts as
        select floor(lon / {dx})::bigint gx, floor(lat / {dy})::bigint gy, count(*) n from {real} group by 1, 2""")
    return dx, dy


def survivors_sql(synth, real, method, stats=None, name_match=False, min_count=1, min_per_100m=0.0,
                  grid=None, grid_min=1, exact_dedupe=True):
    """SQL SELECT * of synthetic points that survive the mask."""
    where = ['true']
    if method == 'edge':
        where.append(f'eid not in ({masked_edges_sql(stats, name_match, min_count, min_per_100m)})')
    elif method == 'grid':
        dx, dy = grid
        where.append(f"""(floor(lon / {dx})::bigint, floor(lat / {dy})::bigint) not in
                        (select gx, gy from grid_counts where n >= {grid_min})""")
    elif method != 'none':
        raise SystemExit(f'unknown method {method}')
    q = f"select * from read_parquet('{synth}') where " + ' and '.join(where)
    if exact_dedupe:
        q = f"""select s.* from ({q}) s anti join
                (select distinct mkey, number, zip from {real} where zip <> '' and mkey <> '' and number <> '') r
                on r.mkey = s.mkey and r.number = s.number and r.zip = s.postcode"""
    return q


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--states', required=True)
    ap.add_argument('--work', type=Path, default=DEFAULT_WORK)
    ap.add_argument('--out', type=Path, default=OUT_DIR)
    ap.add_argument('--tag', default='', help='suffix of the synth file to read (synth/<ST>.<tag>.parquet)')
    ap.add_argument('--method', choices=['edge', 'grid', 'none'], default='edge')
    ap.add_argument('--radius', type=float, default=50.0, help='edge method: metres from the edge line')
    ap.add_argument('--min-count', type=int, default=1)
    ap.add_argument('--min-per-100m', type=float, default=5.0,
                    help='edge method: also require this many real points per 100 m of edge (0 = any point masks)')
    ap.add_argument('--name-match', action='store_true', help='edge method: count only same-street real points')
    ap.add_argument('--grid-m', type=float, default=100.0)
    ap.add_argument('--grid-min', type=int, default=1)
    ap.add_argument('--no-exact-dedupe', action='store_true')
    ap.add_argument('--nad', default=None, help='optional parquet glob of extra real points (see docstring)')
    a = ap.parse_args()
    for st in parse_states(a.states):
        synth = a.work / 'synth' / (f'{st}.{a.tag}.parquet' if a.tag else f'{st}.parquet')
        con = duckdb.connect(str(a.work / 'db' / f'{st}.duckdb'))
        ensure_spatial(con)
        register_udfs(con)
        build_real(con, st, a.nad)
        stats = grid = None
        if a.method == 'edge':
            edge_stats(con, 'real', a.radius)
            stats = 'edge_stats'
        elif a.method == 'grid':
            grid = build_grid(con, 'real', a.grid_m)
        q = survivors_sql(synth, 'real', a.method, stats, a.name_match, a.min_count, a.min_per_100m, grid,
                          a.grid_min, not a.no_exact_dedupe)
        dest = a.out / f'state={st}'
        dest.mkdir(parents=True, exist_ok=True)
        for old in dest.glob('*.parquet'):
            old.unlink()
        con.execute(f"copy (select {FINAL_COLS} from ({q})) to '{dest}/part-0.parquet' (format parquet, compression zstd)")
        total = con.execute(f"select count(*) from read_parquet('{synth}')").fetchone()[0]
        kept = con.execute(f"select count(*) from read_parquet('{dest}/part-0.parquet')").fetchone()[0]
        nreal = con.execute('select count(*) from real').fetchone()[0]
        res = dict(state=st, synthetic_total=total, survive_mask=kept, real_points=nreal, method=a.method,
                   radius=a.radius, min_count=a.min_count, min_per_100m=a.min_per_100m, name_match=a.name_match,
                   grid_m=a.grid_m, grid_min=a.grid_min, exact_dedupe=not a.no_exact_dedupe, nad=a.nad)
        print(json.dumps(res), flush=True)
        (dest / 'stats.json.txt').write_text(json.dumps(res, indent=1))
        con.close()


if __name__ == '__main__':
    main()
