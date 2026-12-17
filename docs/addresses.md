# Address index

The address blob, `data/addresses.agb`, is the first and largest blob. It answers every query that has a house number.
The container format is described in [architecture.md](architecture.md#the-agb-container).

## Sources

- OpenAddresses, the global processed parquet collection (`extract_us.sql`).
- The USDOT National Address Database, NAD (`nad/extract_nad.py`, `nad/extract_nad.sql`).

## Merge and dedupe

`national/build_national.py` merges the two sources per state, normalizes street and city names, and removes
duplicates.

- Rows with the same normalized street and house number (prefix and suffix included) are duplicates if they are
  within about 100 m, or if they share a 5-digit ZIP and are within about 500 m.
- Of a duplicate pair, the better-ranked row is kept: OpenAddresses before NAD, then precise coordinates before
  coarse ones, then rows with a city before rows without.
- Units are ignored, so apartments in one building collapse to one point.
- Rows with house number 0 are dropped.

`national/build_blob.py` then writes the merged rows into the blob. Each address is a tab-separated line, sorted by
the lookup key `"<house number> <normalized street>"`, for example `350 5 ave`.

The normalizer is shared with the Worker (see [architecture.md](architecture.md#normalization)), so keys written at
build time match keys computed at query time.

## Current build

| item | value |
| --- | --- |
| addresses | 143,587,846 |
| blocks | 39,453 |
| blob size | 3.84 GB |
| gzipped index | 467 KB (467,487 bytes) |

## Row ranking at query time

Rows that pass the state, ZIP and city filters are ranked by a score. See
[architecture.md](architecture.md#ranking-and-the-bias-point).

## Rebuild

Steps 1 to 6 of [building.md](building.md#rebuild-and-deploy).
