"""Build the sharded address index for one state from an OpenAddresses-style CSV export.

usage: build_index.py mn.csv out_dir
Input columns follow us/mn/statewide: X,Y,anumberpre,anumber,anumbersuf,st_pre_*,st_name,st_pos_*,unit,ctu_name,zip,state_code
Output: out_dir/shard=<xx>/data.parquet, sorted by (street_norm, number) so a lookup reads one small file.
"""
import sys, os, shutil
import duckdb
from normalize import norm_street, norm_city, shard_for

src, out = sys.argv[1], sys.argv[2]
con = duckdb.connect()
con.execute(f"create table a as select * from read_csv('{src}', all_varchar=true)")

# Normalize once per distinct street/city, not per address row
streets = con.execute("""
    select distinct st_pre_mod, st_pre_dir, st_pre_typ, st_pre_sep, st_name, st_pos_typ, st_pos_dir, st_pos_mod from a
    where st_name is not null and st_name <> ''
""").fetchall()
rows = []
for t in streets:
    display = ' '.join(x for x in t if x)
    sn = norm_street(display)
    rows.append((*t, display, sn, shard_for(sn)))
con.execute("""create table streets (st_pre_mod varchar, st_pre_dir varchar, st_pre_typ varchar, st_pre_sep varchar,
    st_name varchar, st_pos_typ varchar, st_pos_dir varchar, st_pos_mod varchar, street varchar, street_norm varchar, shard varchar)""")
con.executemany("insert into streets values (?,?,?,?,?,?,?,?,?,?,?)", rows)

cities = [r[0] for r in con.execute("select distinct ctu_name from a where ctu_name is not null").fetchall()]
con.execute("create table cities (ctu_name varchar, city_norm varchar)")
con.executemany("insert into cities values (?,?)", [(c, norm_city(c)) for c in cities])

# One row per (street, number, suffix, city, zip); unit rows collapse into one point
con.execute("""
create table idx as
select s.shard, s.street_norm, s.street,
       try_cast(a.anumber as bigint) as number, coalesce(a.anumberpre,'') as prefix, lower(coalesce(a.anumbersuf,'')) as suffix,
       a.ctu_name as city, c.city_norm, coalesce(a.zip,'') as zip, a.state_code as state,
       round(avg(try_cast(a.X as double)), 6) as lon, round(avg(try_cast(a.Y as double)), 6) as lat
from a
join streets s on a.st_pre_mod is not distinct from s.st_pre_mod and a.st_pre_dir is not distinct from s.st_pre_dir and a.st_pre_typ is not distinct from s.st_pre_typ and a.st_pre_sep is not distinct from s.st_pre_sep and a.st_name is not distinct from s.st_name and a.st_pos_typ is not distinct from s.st_pos_typ and a.st_pos_dir is not distinct from s.st_pos_dir and a.st_pos_mod is not distinct from s.st_pos_mod
join cities c on a.ctu_name = c.ctu_name
where try_cast(a.anumber as bigint) is not null
group by all
""")
n = con.execute("select count(*) from idx").fetchone()[0]
if os.path.exists(out):
    shutil.rmtree(out)
con.execute(f"""copy (select * from idx order by shard, street_norm, number, city_norm)
    to '{out}' (format parquet, partition_by (shard), compression zstd, row_group_size 20000)""")
print("rows indexed:", n)
