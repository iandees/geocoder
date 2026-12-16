"""Merge OpenAddresses and NAD into one deduped, normalized point index, one parquet file per state.

usage (from the addressgeocoder repo root):
  uv run --no-project --with duckdb python -I national/build_national.py [--states MN,OK | ALL]
        [--oa data/us_by_state_v2] [--nad data/nad_by_state] [--out data/national_index] [--work <scratch dir>]

Inputs (see extract_us.sql and nad/extract_nad.py): OpenAddresses rows (number, street, unit, city, postcode, lon, lat)
and NAD rows (number, number_prefix, number_suffix, street, unit, city, postcode, lon, lat, ...), both partitioned by state.

Dedupe: within a state, two rows are the same address when they share the normalized street (normalize.norm_street),
the house number including prefix/suffix, and lie within about 100 m of each other. Rows are ranked OpenAddresses first,
then NAD, then arbitrary but stable; a row is dropped if a higher-ranked row is its duplicate. Units are ignored, so
apartments in one building collapse to one point. Rows with the same street and number farther apart than that are kept:
they're usually different towns.

Output: <out>/state=XX/data.parquet with columns
  street_norm, street, number (bigint), prefix, suffix, city, city_norm, zip (5 digits or ''), state, lon, lat, src
(src: 0 = OpenAddresses, 1 = NAD), sorted by street_norm, number, city_norm. Also <out>/report.csv with per-state counts.
"""
import argparse
import csv
import glob
import os
import sys
import time

import duckdb

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from normalize import norm_street, norm_city  # noqa: E402

p = argparse.ArgumentParser()
p.add_argument('--states', default='ALL')
p.add_argument('--oa', default='data/us_by_state_v2')
p.add_argument('--nad', default='data/nad_by_state')
p.add_argument('--out', default='data/national_index')
p.add_argument('--work', default='/private/tmp/claude-501/s/048195673843/scratchpad/national_work')
p.add_argument('--memory', default='24GB')
args = p.parse_args()
os.makedirs(args.work, exist_ok=True)
os.makedirs(args.out, exist_ok=True)

if args.states == 'ALL':
    states = sorted(d.split('state=')[1] for d in glob.glob(f'{args.oa}/state=*'))
else:
    states = [s.strip().upper() for s in args.states.split(',')]

con = duckdb.connect()
con.execute(f"set memory_limit='{args.memory}'; set threads=8; set temp_directory='{args.work}/duckdb_tmp'")
con.execute("set preserve_insertion_order=false")

DUP_DLAT = 0.0009   # about 100 m
DUP_DLON = 0.0013   # about 100 m at 45 degrees latitude (a bit more in the south, a bit less in the far north)


def has_nad(state):
    return bool(glob.glob(f'{args.nad}/state={state}/*.parquet'))


def build_state(state):
    t0 = time.time()
    oa_glob = f'{args.oa}/state={state}/*.parquet'
    nad_glob = f'{args.nad}/state={state}/*.parquet'
    nad_on = has_nad(state)

    # 1. normalize the distinct street and city strings in Python and load them back as lookup tables
    srcs = [f"select street, city from read_parquet('{oa_glob}')"]
    if nad_on:
        srcs.append(f"select street, city from read_parquet('{nad_glob}')")
    union = ' union all '.join(srcs)
    for name, col, fn in (('streets', 'street', norm_street), ('cities', 'city', norm_city)):
        path = f'{args.work}/{name}_{state}.csv'
        with open(path, 'w', newline='', encoding='utf-8') as f:
            w = csv.writer(f)
            w.writerow([col, f'{col}_norm'])
            for (v,) in con.execute(f"select distinct {col} from ({union}) where {col} is not null").fetchall():
                w.writerow([v, fn(v)])
        con.execute(f"create or replace temp table {name} as select * from read_csv('{path}', header=true, all_varchar=true, delim=',', quote='\"', escape='\"')")
        os.remove(path)

    # 2. one unified table of candidate rows with a rank (src 0 = OpenAddresses wins over NAD)
    oa_sql = f"""
        select 0 as src, trim(number) as number_str, street, lon, lat, city, postcode
        from read_parquet('{oa_glob}') where number is not null and street is not null"""
    nad_sql = f"""
        select 1 as src, coalesce(number_prefix,'') || number || coalesce(number_suffix,'') as number_str,
               street, lon, lat, city, postcode
        from read_parquet('{nad_glob}') where number is not null and street is not null""" if nad_on else None
    cand = oa_sql + (f" union all {nad_sql}" if nad_sql else '')

    con.execute(f"""
    create or replace temp table cand as
    select row_number() over () as rid, c.src,
           lower(regexp_replace(regexp_extract(c.number_str, '^(\\D*)(\\d+)(.*)$', 1), '[^A-Za-z0-9]', '', 'g')) as prefix,
           try_cast(regexp_extract(c.number_str, '^(\\D*)(\\d+)(.*)$', 2) as bigint) as number,
           lower(regexp_replace(regexp_extract(c.number_str, '^(\\D*)(\\d+)(.*)$', 3), '[^A-Za-z0-9]', '', 'g')) as suffix,
           trim(regexp_replace(c.street, '\\s+', ' ', 'g')) as street, s.street_norm,
           case when lower(trim(c.city)) in ('not stated', 'unknown', 'n/a', 'none', '') then null else trim(c.city) end as city,
           case when lower(trim(c.city)) in ('not stated', 'unknown', 'n/a', 'none', '') then '' else coalesce(ci.city_norm, '') end as city_norm,
           case when length(regexp_replace(coalesce(c.postcode, ''), '[^0-9]', '', 'g')) >= 5
                then left(regexp_replace(c.postcode, '[^0-9]', '', 'g'), 5) else '' end as zip,
           c.lon, c.lat
    from ({cand}) c
    join streets s on s.street = c.street
    left join cities ci on ci.city = c.city
    where s.street_norm <> '' and try_cast(regexp_extract(c.number_str, '^(\\D*)(\\d+)(.*)$', 2) as bigint) is not null
    """)
    n_oa = con.execute("select count(*) from cand where src=0").fetchone()[0]
    n_nad = con.execute("select count(*) from cand where src=1").fetchone()[0]

    # 3. dedupe: drop a row when a higher-ranked row has the same street/number/suffix within ~100 m
    con.execute(f"""
    create or replace temp table keep as
    select a.* from cand a
    where not exists (
      select 1 from cand b
      where b.street_norm = a.street_norm and b.number = a.number and b.prefix = a.prefix and b.suffix = a.suffix
        and (b.src < a.src or (b.src = a.src and b.rid < a.rid))
        and abs(b.lat - a.lat) < {DUP_DLAT} and abs(b.lon - a.lon) < {DUP_DLON}
    )""")
    kept_oa = con.execute("select count(*) from keep where src=0").fetchone()[0]
    kept_nad = con.execute("select count(*) from keep where src=1").fetchone()[0]

    # 4. write the state's file, sorted for the shard builder
    os.makedirs(f'{args.out}/state={state}', exist_ok=True)
    out_path = f'{args.out}/state={state}/data.parquet'
    con.execute(f"""
    copy (select street_norm, street, number, prefix, suffix, city, city_norm, zip, '{state}' as state,
                 round(lon, 6) as lon, round(lat, 6) as lat, src
          from keep order by street_norm, number, city_norm)
    to '{out_path}' (format parquet, compression zstd, row_group_size 100000)""")
    con.execute("drop table cand; drop table keep")
    row = (state, n_oa, n_nad, kept_oa, kept_nad, round(time.time() - t0, 1))
    print('%s oa=%d nad=%d kept_oa=%d kept_nad=%d (%.0fs)' % (*row[:5], row[5]), flush=True)
    return row


report_path = f'{args.out}/report.csv'
rows = []
for st in states:
    rows.append(build_state(st))
    with open(report_path, 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['state', 'oa_candidates', 'nad_candidates', 'kept_oa', 'kept_nad', 'seconds'])
        w.writerows(rows)
