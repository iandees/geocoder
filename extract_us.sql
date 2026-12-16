-- Pull every US address out of the OpenAddresses global collection into one local parquet file.
--
-- usage: duckdb -f extract_us.sql        (writes data/us_v2.parquet; reads ~10 GB over HTTP, a few minutes to tens of minutes)
-- v2 also recovers the state for rows whose `region` holds a source path like 'us/ok/acog-counties' (v1 dropped those).
--
-- The collection is global (662M rows), clustered by source rather than by place, and `region` is inconsistent:
-- the same state shows up as 'FL', 'Florida' and 'fl'. So match region case-insensitively against both the
-- abbreviation and the full name. The coordinate bounds below are loose (they only drop grossly wrong points, not
-- Canada/Mexico border cases), and short codes like 'CA', 'IN' or 'DE' can also be non-US regions in other sources,
-- so check state-by-state counts against the per-source counts before trusting the result.
install httpfs; load httpfs;
install spatial; load spatial;

create temp table states as
select * from (values
  ('Alabama','AL'),('Alaska','AK'),('Arizona','AZ'),('Arkansas','AR'),('California','CA'),('Colorado','CO'),
  ('Connecticut','CT'),('Delaware','DE'),('District of Columbia','DC'),('Florida','FL'),('Georgia','GA'),
  ('Hawaii','HI'),('Idaho','ID'),('Illinois','IL'),('Indiana','IN'),('Iowa','IA'),('Kansas','KS'),
  ('Kentucky','KY'),('Louisiana','LA'),('Maine','ME'),('Maryland','MD'),('Massachusetts','MA'),
  ('Michigan','MI'),('Minnesota','MN'),('Mississippi','MS'),('Missouri','MO'),('Montana','MT'),
  ('Nebraska','NE'),('Nevada','NV'),('New Hampshire','NH'),('New Jersey','NJ'),('New Mexico','NM'),
  ('New York','NY'),('North Carolina','NC'),('North Dakota','ND'),('Ohio','OH'),('Oklahoma','OK'),
  ('Oregon','OR'),('Pennsylvania','PA'),('Puerto Rico','PR'),('Rhode Island','RI'),('South Carolina','SC'),
  ('South Dakota','SD'),('Tennessee','TN'),('Texas','TX'),('Utah','UT'),('Vermont','VT'),('Virginia','VA'),
  ('Washington','WA'),('West Virginia','WV'),('Wisconsin','WI'),('Wyoming','WY')
) t(name, abbr);

-- one row per spelling, so the join below is an equality (hash) join
create temp table region_keys as
select upper(abbr) as k, abbr from states
union
select upper(name) as k, abbr from states;

copy (
  select
    g.number, g.street, g.unit, g.city, g.postcode,
    k.abbr as state,
    round(ST_X(g.geometry), 6) as lon,
    round(ST_Y(g.geometry), 6) as lat
  from read_parquet('https://v2.openaddresses.io/batch-prod/collection-global-processed.parquet') g
  -- some sources leave a source path in `region` (e.g. 'us/ok/acog-counties'): take the state from the 'us/xx/' prefix
  join region_keys k on k.k = case when g.region like 'us/__/%' then upper(substr(g.region, 4, 2)) else upper(trim(g.region)) end
  where g.number is not null and g.number <> ''
    and g.street is not null and g.street <> ''
    and ST_X(g.geometry) between -180 and -64 and ST_Y(g.geometry) between 17 and 72
) to 'data/us_v2.parquet' (format parquet, compression zstd, row_group_size 500000);
