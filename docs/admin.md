# Administrative areas (admin blob)

`/v1/reverse` also says which state, county, place and county subdivision contain the point. The areas come from
`data/admin.agb` (18.3 MB, 18,250,299 bytes, 602 blocks, 7.4 KB gzipped index), built by
`admin/build_admin_blob.py` from the US Census Bureau's 2025 cartographic boundary files at 1:500,000
(`https://www2.census.gov/geo/tiger/GENZ2025/shp/cb_2025_us_{state,county,place,cousub}_500k.zip`; public domain; the
latest vintage that has all four). The response format is in [api.md](api.md#the-admin-member).

72,280 areas:

| layer | count |
| --- | --- |
| states and territories | 56 |
| counties and county equivalents | 3,235 |
| places (incorporated places and CDPs) | 32,629 |
| county subdivisions | 36,360 |

The files are clipped to the shoreline, so the ocean and the Great Lakes are in no area. The builder reads the zips
with pyshp only (a download is data, never code), and takes its names from `places/build_places.py` (`clean_place`,
`clean_subdivision`), so `Minneapolis city` is `Minneapolis`, kind `city`, here and in the places blob.

## County subdivisions

"County subdivision" is the Census term for the legal or statistical divisions of a county:

- Functioning towns and townships (New England, NY, NJ, PA and the Midwest; FUNCSTAT `A` in the 2026 Gazetteer, which
  the builder reads for the flag).
- Statistical ones everywhere else (county census divisions, "CCD"s, census subareas in Alaska, barrios in Puerto
  Rico, districts).

Both are in the blob. `functioning` tells them apart, and only a functioning one can be the label. A subdivision the
Gazetteer does not list (116 of 179 are taken as functioning because they are townships, towns, villages or
boroughs, 110 of them Arkansas townships) is classified by its kind.

A subdivision with `functioning: false` can still be a government that is consolidated with a place (Hartford, CT) or
the part of a city that is its own place (Minneapolis). The place is then the label.

## Tiling

- The world is a quadtree. A cell is split until the polygons clipped to it are about 100 KB (before gzip) or less,
  giving 602 cells (depth 1 to 9, i.e. 180 to 0.7 degrees of longitude wide; 565 of them are 2.8, 1.4 or 0.7
  degrees).
- A cell is one block of the same AGB1 container as the others
  ([architecture.md](architecture.md#the-agb-container)). For every area of every layer that touches the cell it
  holds the attributes and either the polygon clipped to the cell or "covers the whole cell". Cells with nothing in
  them are not written.
- One range read answers a query for all four layers, and a point that falls between blocks (the open sea, Canada)
  needs none.
- The key of a point is its Morton (Z-order) cell index at depth 18. The index holds the first and the end key of
  each block, and the reader finds the block by binary search and checks the end.
- The format is documented in the docstring of the builder.

## Encoding

- Coordinates are quantized to 1e-5 degrees (1.1 m) relative to the cell's corner and delta-coded as zigzag varints,
  with a bounding box per polygon so the reader skips most polygons without decoding them. Rings are not repeated at
  the end; a ring is implicitly closed.
- A point is inside an area when it is in an odd number of its rings by even-odd ray casting, which handles holes
  and multipolygons.
- The index has an `admin` member (`format`, `scale`, `depth`, `ends`, `kinds`, `states`, `vintage`,
  `tolerance_deg`). `worker/src/admin.js` refuses a blob without it, and the reverse reader refuses this blob (it has
  no `spatial`).

## Simplification

- Each layer is simplified once with `shapely.coverage_simplify` at 0.0003 degrees (33 m of latitude), which keeps
  the shared borders of neighbouring polygons identical (no gap, no overlap inside a layer).
- The 500k files are already generalized, so this only removes 6% of their 6.4 million vertices (5.9 million left).
  The worst error measured is 2.8 m.
- A tolerance of 0.001 was tried on the same 24,000 points. The blob is 2.5 MB smaller (15.7 MB), 99.3% to 99.7% of
  all points are right instead of 99.8% to 99.9%, and errors reach 53 m, so it was not used.
- Where two layers share a border (a county line and a place's edge) they are simplified separately and can differ
  by a few metres, as the Census files already do.

## Accuracy

`admin/validate_admin.py` with 24,000 points, against exact point-in-polygon on the unsimplified shapefile polygons:

- 6,000 addresses sampled from `data/national_index_v2`;
- 6,000 points 0-60 m from the boundary of a random polygon of a random layer;
- 4,800 rural points over the lower 48, Alaska, Hawaii, Puerto Rico and the Pacific territories;
- 1,200 points exactly on tile edges;
- 6,000 over the sea, the lakes, Canada and Mexico.

| layer | addresses | rural | tile edges | outside the US | 0-60 m from a boundary | all | worst error |
| --- | --- | --- | --- | --- | --- | --- | --- |
| state | 100% | 100% | 100% | 100% | 99.73% (16 wrong) | 99.93% | 0.4 m |
| county | 100% | 100% | 100% | 100% | 99.38% (37) | 99.85% | 0.6 m |
| place | 100% | 100% | 100% | 100% | 99.57% (26) | 99.89% | 2.8 m |
| county subdivision | 100% | 100% | 100% | 100% | 99.15% (51) | 99.79% | 0.6 m |

- Every disagreement is a boundary point (the "all" column is pulled down by the 25% of adversarial boundary points;
  away from a boundary the answer was right for all 18,000 other points in every layer) and is within 2.8 m of the
  true boundary, well inside the tolerance.
- One block read for 19,844 queries, none for the other 4,156 (no block there), never two.
- 0.33 ms of CPU per query in Node (0.23 ms wall, including the gunzip and the file read, no block cache;
  `blob.at()` with the label 0.33 ms).
- Blob 18,250,299 bytes, 602 blocks, gzipped blocks 26 KB median, 72 KB at p99, at most 76.5 KB (93 KB raw), the
  largest in the Fresno-Merced area (cell -120.94 36.56 -118.13 37.97).
- Build: `admin/build_admin_blob.py`, 22 seconds, 1.45 GB of RAM peak.

## Limits

- The boundaries are the 2025 vintage at 1:500,000. A place incorporated, annexed or renamed since is not as the
  Census has it now. The places blob is built from the 2026 Gazetteer, one year newer, so a name found there can lack
  a polygon here.
- 500k generalization puts a boundary tens of metres from the surveyed line, and a point within a few metres of a
  boundary can be on either side.
- The files are clipped to the shoreline, so a point on a pier, in tidal flats or at sea is in no area, and the big
  lakes are in none of the states that border them (Lake Michigan: `admin` is `{}`).
- In the 2025 files Connecticut has no counties, only its nine planning regions, which are returned as `county`
  (`Capitol Planning Region`, `05000US09110`). A consumer that still uses the old Connecticut county geoids
  (`05000US09003`) will not match them.

## Rebuild

Step 10 of [building.md](building.md#rebuild-and-deploy).
