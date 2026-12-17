# Reverse geocoding (reverse blob)

`GET /v1/reverse` returns the address nearest to a point from `data/reverse.agb` (2.56 GB, 143,587,846 addresses,
39,357 blocks, 407 KB gzipped index). It is built by `reverse/build_reverse_blob.py` from the same per-state parquet
files as the forward blob, in one pass for the whole US. The endpoint is described in [api.md](api.md#get-v1reverse);
the administrative areas that come with it are in [admin.md](admin.md).

It is the AGB1 container ([architecture.md](architecture.md#the-agb-container)) again, but ordered by space instead of
by address key.

## Hilbert order

- Every row has a 48-bit Hilbert key of its (lon, lat) on a 2^24 x 2^24 grid over lon [-180, 180), lat [-90, 90)
  (cells of about 2 m x 1 m), written as 12 hex digits.
- Rows are sorted by that key and cut into blocks of about 256 KB (before compression), never inside one key.
- The index `keys` are the first hkey of each block, so the block for a point is found by a binary search of the
  index on the point's own hkey.
- `reverse/hilbert.py` (build) and `hilbertKey()` in `worker/src/reverse.js` (query) compute the same key.

A row is `hkey \t housenumber \t street \t city \t state \t zip \t lon \t lat \t src`, where `src` 0 is OpenAddresses
and 1 is NAD. The house number is always present in the forward blob's form (prefix + number + suffix, lowercase).
There are no units: the forward blob has none either.

## Halo

Each block also holds a copy of every address within R = 150 m of the block's region (the keys from its first key up
to the next block's first key). Because of that, the one block whose region holds the query point contains every
address within 150 m of it, and one range read is always enough.

- The copies are 37,976,202 rows (26.4% on top of the 143.6 million; 13.06 GB raw including them).
- The blob is smaller than the forward one (2.56 GB against 3.84 GB), probably because the rows of a block are
  spatial neighbours (same street, city and ZIP) and the key text is shorter.
- `reverse/halo.py` explains the construction: the query's 2R box touches at most a few Hilbert cells, and every
  block overlapping one of them gets the copy.

## Container changes

- The index JSON has an extra member `"spatial": {"curve": "hilbert", "bits": 24, "halo_m": 150}`.
- `worker/src/reverse.js` refuses a blob without it (so pointing `REVERSE_KEY` at the forward blob fails loudly);
  `worker/src/blob.js` ignores it.
- `national/agb.py` only gained `write_index()`, used by both builders.

## Query

Within the block the Worker scans every row (about 4,500 own rows plus halo rows; at most 9,857 in Philadelphia),
measures the distance to each with a flat-earth approximation (error far below a millimetre at 150 m), drops
identical rows (halo copies, and the same address at the same point), and returns the nearest `limit` that are within
`radius`.

## The guarantee

For a query point, every address within 150 m of it is in the block read, so the nearest address is exact whenever it
is within 150 m. Beyond 150 m the block may or may not contain the true nearest address, so the Worker never returns
anything farther than 150 m: the answer is an empty FeatureCollection.

- `radius` cannot be raised above 150. A larger radius needs a larger `--halo-m` and a rebuild.
- The grid does not wrap at the antimeridian, so a query at lon just below +180 does not see addresses just above
  -180. That only matters in the far Aleutians and was not tested.

## Validation

`reverse/validate_reverse.mjs`, 24,000 points, against an exact KD-tree search over all 143.6 million addresses:

- 12,000 jittered addresses, 4,800 block edges, 3,600 rural points and 3,600 points in empty areas.
- 1.000 range reads per query.
- The nearest address, and the nearest three, are right for 18,436 of 18,436 queries whose nearest address is within
  150 m (100%).
- All 5,561 queries with nothing within 150 m returned an empty result.
- 1.9 ms of CPU per query in Node (including the gunzip and the file read). The largest blocks, which are 121 KB
  gzipped / 608 KB raw, are in Philadelphia.

`reverse/make_validation_queries.py` makes the query set. To rebuild and check, see step 9 of
[building.md](building.md#rebuild-and-deploy). The full build took 15.5 minutes with 23.1 GB peak RAM on a machine
that was also swapping; the prototype run took 9.3 minutes.
