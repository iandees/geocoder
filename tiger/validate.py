"""Validate interpolation accuracy and compare coverage-mask methods by hiding real OA data in sample areas.

usage: uv run --with duckdb --with numpy python -I tiger/validate.py --state MN
           [--tile 0.1] [--frac 30] [--keep-sparse 10] [--tags o12,o0,o20,ends] [--mask-eval]

Scenarios (both hide OA inside a random 30% of 0.1-degree tiles, about 8 km squares; rest stays intact):
  holdout : every OA point in a held-out tile is removed (area with NO real data)
  sparse  : only 10% (random) of OA points in a held-out tile are kept (area with SPARSE real data)
The `target` set is the removed OA rows; a target is "recovered" when a synthetic point with the same
street key + number + postcode exists AND survives the mask.  Position error = metres between the target and
its nearest same-key synthetic point.  Nothing here looks at the real position when generating points.
"""
import argparse
import json
import math
import sys
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_WORK, OA_DIR, ensure_spatial  # noqa: E402
from interpolate import register_udfs  # noqa: E402
from mask import build_real, edge_stats  # noqa: E402


def tile_expr(lon, lat, tile):
    return f'floor({lon} / {tile})::bigint * 100003 + floor({lat} / {tile})::bigint'


def hold_cond(lon, lat, tile, frac):
    return f'(hash({tile_expr(lon, lat, tile)} + 12345) % 100) < {frac}'


def pct(con, tbl, col, ps=(0.5, 0.9, 0.99)):
    return con.execute(f"select quantile_cont({col}, {list(ps)}) from {tbl}").fetchone()[0]


def accuracy(con, st, synth, tgt, label, out):
    """tgt: table (rid, lon, lat, number, zip, mkey). Nearest same-key synthetic point per target."""
    con.execute('drop table if exists cand')
    con.execute(f"""create table cand as
        select t.rid, s.eid, s.lon slon, s.lat slat, s.postcode spost, s.number snum, s.mkey smkey, s.city scity,
               t.lon, t.lat, t.city tcity, t.zip
        from {tgt} t join read_parquet('{synth}') s on s.mkey = t.mkey and s.number = t.number and s.postcode = t.zip
        where t.zip <> ''""")
    con.execute(f"""insert into cand
        select t.rid, s.eid, s.lon, s.lat, s.postcode, s.number, s.mkey, s.city, t.lon, t.lat, t.city, t.zip
        from {tgt} t join read_parquet('{synth}') s on s.mkey = t.mkey and s.number = t.number
        where t.zip = '' and abs(s.lat - t.lat) < 0.2 and abs(s.lon - t.lon) < 0.3""")
    con.execute(f"""create or replace table cand as select *,
        sqrt(power((slon - lon) * cos(radians(lat)) * 111320, 2) + power((slat - lat) * 110574, 2)) d from cand""")
    con.execute("""create or replace table best as
        select rid, min(d) d, count(*) ncand from cand group by rid""")
    n = con.execute(f'select count(*) from {tgt}').fetchone()[0]
    m = con.execute('select count(*) from best').fetchone()[0]
    q = pct(con, 'best', 'd', (0.5, 0.75, 0.9, 0.99))
    res = dict(label=label, targets=n, matched=m, match_rate=round(m / n, 4), median_m=round(q[0], 1),
               p75_m=round(q[1], 1), p90_m=round(q[2], 1), p99_m=round(q[3], 1),
               frac_over_100m=round(con.execute('select avg((d>100)::int) from best').fetchone()[0], 4),
               frac_over_500m=round(con.execute('select avg((d>500)::int) from best').fetchone()[0], 4),
               ambiguous_frac=round(con.execute('select avg((ncand>1)::int) from best').fetchone()[0], 4))
    out.append(res)
    print(json.dumps(res), flush=True)


def city_eval(con, tgt_label='holdout'):
    """City accuracy of the three city sources on matched candidates (case/abbrev-insensitive compare)."""
    con.execute('create or replace table b2 as select c.rid, c.tcity, c.scity, c.spost, c.eid from cand c '
                'qualify row_number() over (partition by c.rid order by c.d) = 1')
    con.execute("""create or replace table cc as
        select b2.tcity, b2.scity current_city, zc.city zip_city, ep.place place_city
        from b2 left join zip_city zc on zc.zip = b2.spost left join edge_place ep on ep.eid = b2.eid
        where trim(b2.tcity) <> ''""")
    r = con.execute("""select count(*) n,
        avg((lower(trim(current_city)) = lower(trim(tcity)))::int) cur,
        avg((lower(trim(coalesce(zip_city,''))) = lower(trim(tcity)))::int) zip_only,
        avg((lower(trim(coalesce(place_city,''))) = lower(trim(tcity)))::int) place_only,
        avg((zip_city is not null)::int) zip_available,
        avg((place_city is not null)::int) place_available,
        avg((coalesce(zip_city, place_city, '') = '')::int) neither,
        avg((lower(trim(coalesce(place_city, zip_city,''))) = lower(trim(tcity)))::int) place_then_zip
        from cc""").fetchone()
    keys = ['n', 'current(zip,place)', 'zip_only', 'place_only', 'zip_available', 'place_available',
            'neither', 'place_then_zip']
    return dict(zip(keys, [round(x, 4) if isinstance(x, float) else x for x in r]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--state', default='MN')
    ap.add_argument('--work', type=Path, default=DEFAULT_WORK)
    ap.add_argument('--tile', type=float, default=0.1)
    ap.add_argument('--frac', type=int, default=30, help='percent of tiles held out')
    ap.add_argument('--keep-sparse', type=int, default=10, help='percent of OA kept in held-out tiles (sparse)')
    ap.add_argument('--tags', default='', help='comma list of synth tags to evaluate accuracy for ("" = default)')
    ap.add_argument('--mask-eval', action='store_true', help='compare mask methods (slower)')
    a = ap.parse_args()
    st, T, F = a.state, a.tile, a.frac
    con = duckdb.connect(str(a.work / 'db' / f'{st}.duckdb'))
    ensure_spatial(con)
    register_udfs(con)
    oa = f"""select number, street, postcode, lon, lat, city from read_parquet('{OA_DIR}/state={st}/*.parquet')"""
    # target set for holdout accuracy: all valid OA rows in held-out tiles
    con.execute(f"""create or replace table oa_all as
        select row_number() over () rid, lon, lat, number, left(coalesce(postcode,''),5) zip, match_key(street) mkey,
               city, {hold_cond('lon', 'lat', T, F)} held
        from ({oa}) where regexp_matches(number, '^[0-9]{{1,9}}$') and trim(street) <> '' and number <> '0'""")
    con.execute("create or replace table tgt_hold as select * from oa_all where held and mkey <> ''")
    results = {'accuracy': [], 'mask': []}
    tags = [t.strip() for t in a.tags.split(',')] if a.tags != '' else ['']
    if a.tags == '' or a.tags:
        for tag in tags:
            synth = a.work / 'synth' / (f'{st}.{tag}.parquet' if tag else f'{st}.parquet')
            if not synth.exists():
                print('missing', synth)
                continue
            accuracy(con, st, synth, 'tgt_hold', f'tag={tag or "default"} (held-out tiles, no mask)', results['accuracy'])
            if tag == tags[0]:
                results['city'] = city_eval(con)
                print('city', json.dumps(results['city']), flush=True)
                # precision proxy: share of synthetic points in held-out tiles whose key exists in OA
                synth0 = synth
    if a.mask_eval:
        synth = a.work / 'synth' / f'{st}.parquet'
        mask_eval(con, st, synth, oa, T, F, a.keep_sparse, results)
    (a.work / f'validate_{st}.json').write_text(json.dumps(results, indent=1))


def mask_eval(con, st, synth, oa, T, F, keep_sparse, results):
    # synthetic points: tile class + per-point key (for dup test). Only the columns needed.
    con.execute(f"""create or replace table sy as
        select eid, lon, lat, mkey, number, postcode,
               {hold_cond('lon', 'lat', T, F)} held from read_parquet('{synth}')""")
    for scen in ('holdout', 'sparse'):
        keep = 'not held' if scen == 'holdout' else f'(not held or (hash(rid) % 100) < {keep_sparse})'
        con.execute(f"""create or replace table oa_s as select * from oa_all""")
        con.execute(f"""create or replace table real_kept as
            select lon, lat, number, zip, mkey, 'oa' src, st_point(lon, lat) pt from oa_s where {keep}""")
        con.execute(f"""create or replace table tgt as select * from oa_s where not ({keep}) and mkey <> ''""")
        n_t = con.execute('select count(*) from tgt').fetchone()[0]
        n_k = con.execute('select count(*) from real_kept where not (lon is null)').fetchone()[0]
        n_intact_real = con.execute(f"select count(*) from oa_s where not held").fetchone()[0]
        # candidate synthetic points for each target (same key + zip)
        con.execute("""create or replace table cands as
            select t.rid, s.eid, s.lon slon, s.lat slat
            from tgt t join sy s on s.mkey = t.mkey and s.number = t.number and s.postcode = t.zip
            where t.zip <> ''""")
        con.execute("create or replace table cands_dedupe as select distinct mkey, number, zip from real_kept where zip<>'' and mkey<>''")
        # per-eid stats in intact tiles: synthetic count, count whose key exists in kept real
        con.execute("""create or replace table eid_int as
            select s.eid, count(*) n, count(r.mkey) ndup from (select * from sy where not held) s
            left join cands_dedupe r on r.mkey = s.mkey and r.number = s.number and r.zip = s.postcode
            group by s.eid""")
        # same, for the whole synthetic set (total survivors)
        con.execute("""create or replace table eid_all as
            select s.eid, count(*) n, count(r.mkey) ndup from sy s
            left join cands_dedupe r on r.mkey = s.mkey and r.number = s.number and r.zip = s.postcode
            group by s.eid""")
        con.execute("""create or replace table cands_d as
            select c.*, (r.mkey is not null) is_dup from cands c
            join tgt t using (rid) left join cands_dedupe r on r.mkey = t.mkey and r.number = t.number and r.zip = t.zip""")
        print(f'--- scenario {scen}: targets {n_t}, kept real {n_k}, intact real {n_intact_real}', flush=True)
        base = dict(scenario=scen, targets=n_t)
        # unmasked reference
        tot_i = con.execute('select sum(n) from eid_int').fetchone()[0]
        recov = con.execute('select count(distinct rid) from cands').fetchone()[0]
        results['mask'].append(dict(base, method='none', recall=round(recov / n_t, 4),
                                    survivors_intact_per_real=round(tot_i / n_intact_real, 3), dup_rate=None))
        print(results['mask'][-1], flush=True)
        for R in (25, 50, 100):
            edge_stats(con, 'real_kept', R, 'es')
            for nm in (False, True):
                col = 'n_same' if nm else 'n_any'
                for mc, dens in ((1, 0), (1, 2), (1, 5), (1, 10), (3, 5)):
                    cond = f"s.{col} >= {mc} and s.{col} * 100.0 / greatest(e.len_m, 1) >= {dens}"
                    con.execute(f"create or replace table me as select s.eid from es s join edge_env e using (eid) where {cond}")
                    # edge mask only (no exact dedupe)
                    rec = con.execute("select count(distinct rid) from cands where eid not in (select eid from me)").fetchone()[0]
                    rec_dd = con.execute("select count(distinct rid) from cands_d where not is_dup and eid not in (select eid from me)").fetchone()[0]
                    surv, dup = con.execute("select sum(n), sum(ndup) from eid_int where eid not in (select eid from me)").fetchone()
                    sall = con.execute("select sum(n) from eid_all where eid not in (select eid from me)").fetchone()[0]
                    r = dict(base, method='edge', radius=R, name_match=nm, min_count=mc, min_per_100m=dens,
                             recall=round(rec / n_t, 4), recall_with_dedupe=round(rec_dd / n_t, 4),
                             survivors_intact_per_real=round((surv or 0) / n_intact_real, 3),
                             dup_rate=round((dup or 0) / max(surv or 1, 1), 4), survivors_total=int(sall or 0),
                             masked_edge_frac=round(con.execute('select count(*) from me').fetchone()[0] / con.execute('select count(*) from edge_env').fetchone()[0], 3))
                    results['mask'].append(r)
                    print(r, flush=True)
        # grid
        lat0 = con.execute('select avg(lat) from real_kept').fetchone()[0]
        for cell, kmin in ((50, 1), (100, 1), (250, 1), (250, 3), (500, 3)):
            dy = cell / 111000.0
            dx = dy / math.cos(math.radians(lat0))
            con.execute(f"""create or replace table gc as select floor(lon/{dx})::bigint gx, floor(lat/{dy})::bigint gy, count(*) n
                            from real_kept group by 1,2 having count(*) >= {kmin}""")
            con.execute(f"""create or replace table cands_g as select c.rid, c.eid,
                floor(slon/{dx})::bigint gx, floor(slat/{dy})::bigint gy from cands c""")
            rec = con.execute("select count(distinct rid) from cands_g anti join gc using (gx, gy)").fetchone()[0]
            surv, dup = con.execute(f"""select count(*), count(r.mkey) from
                (select * from sy where not held) s anti join gc on gc.gx = floor(s.lon/{dx})::bigint and gc.gy = floor(s.lat/{dy})::bigint
                left join cands_dedupe r on r.mkey = s.mkey and r.number = s.number and r.zip = s.postcode""").fetchone()
            r = dict(base, method='grid', cell_m=cell, min_real=kmin, recall=round(rec / n_t, 4),
                     survivors_intact_per_real=round(surv / n_intact_real, 3), dup_rate=round(dup / max(surv, 1), 4))
            results['mask'].append(r)
            print(r, flush=True)


if __name__ == '__main__':
    main()
