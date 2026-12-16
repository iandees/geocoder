-- SQL template used by extract_nad.py: keep the NAD fields a geocoder needs from one chunk of the NAD text file.
-- {chunk} is the path of a chunk file (header line included) and {out} the parquet file to write.
--
-- Columns follow the same names as the OpenAddresses extract (number, street, unit, city, postcode, state, lon, lat)
-- plus NAD-specific fields: placement (point quality), nad_source/dataset_id (contributing authority), county,
-- addr_type, lifecycle, expire.
--
-- (Reading the 42 GB file as one stream through DuckDB's CSV reader ran out of memory three times, with and without
-- a partitioned write, so the file is cut into line-aligned chunks and each chunk is read as an ordinary file.)
set threads = 4;
set memory_limit = '8GB';

copy (
  select
    nullif(trim(Add_Number), '')                        as number,
    nullif(trim(AddNum_Pre), '')                        as number_prefix,
    nullif(trim(AddNum_Suf), '')                        as number_suffix,
    nullif(trim(StNam_Full), '')                        as street,
    nullif(trim(Unit), '')                              as unit,
    coalesce(nullif(trim(Post_City), ''), nullif(trim(Inc_Muni), '')) as city,
    nullif(trim(Inc_Muni), '')                          as inc_muni,
    nullif(trim(County), '')                            as county,
    nullif(trim(Zip_Code), '')                          as postcode,
    upper(trim(State))                                  as state,
    try_cast(Longitude as double)                       as lon,
    try_cast(Latitude as double)                        as lat,
    nullif(trim(Placement), '')                         as placement,
    nullif(trim(NAD_Source), '')                        as nad_source,
    nullif(trim(DataSet_ID), '')                        as dataset_id,
    nullif(trim(Addr_Type), '')                         as addr_type,
    nullif(trim(Lifecycle), '')                         as lifecycle,
    nullif(trim(Expire), '')                            as expire
  from read_csv('{chunk}', header = true, all_varchar = true, quote = '"', escape = '"',
                null_padding = true, ignore_errors = true)
  where try_cast(Longitude as double) is not null and try_cast(Latitude as double) is not null
    and nullif(trim(Add_Number), '') is not null and nullif(trim(StNam_Full), '') is not null
) to '{out}' (format parquet, compression zstd);
