# geocoder

A "cloud native" geocoder for the United States: forward address search with type-ahead, place names, and reverse
geocoding with administrative areas. A Cloudflare Worker serves everything from static blobs in Cloudflare R2, with
no database server. The data comes from OpenAddresses, the USDOT National Address Database, Census TIGER address
ranges, and Census boundary and place files. It was built to replace Mapbox geocoding for censusreporter.org.

## Live service

https://geocoder.mapki.com. Open it in a browser for a playground with a map.

## Quick start

Forward geocoding:

```sh
curl 'https://geocoder.mapki.com/v1/geocode?q=300+Washington+Ave+N+Minneapolis+MN'
```

```json
{"type":"FeatureCollection","features":[{"type":"Feature",
  "geometry":{"type":"Point","coordinates":[-93.272576,44.984964]},
  "properties":{"label":"300 Washington Ave N, Minneapolis, MN 55401","source":"oa","accuracy":"point",
    "housenumber":"300","street":"Washington Ave N","city":"Minneapolis","state":"MN","postcode":"55401"}}]}
```

Reverse geocoding:

```sh
curl 'https://geocoder.mapki.com/v1/reverse?lat=44.9817&lon=-93.27'
```

```json
{"type":"FeatureCollection","features":[{"type":"Feature",
  "geometry":{"type":"Point","coordinates":[-93.269972,44.981885]},
  "properties":{"label":"240 Hennepin Ave, Minneapolis, MN 55401","source":"oa","accuracy":"point",
    "housenumber":"240","street":"Hennepin Ave","city":"Minneapolis","state":"MN","postcode":"55401","distance":20.7}}],
 "admin":{"label":"Minneapolis, Hennepin County, MN",
  "state":{"name":"Minnesota","abbr":"MN","geoid":"04000US27"},
  "county":{"name":"Hennepin County","geoid":"05000US27053"},
  "place":{"name":"Minneapolis","kind":"city","geoid":"16000US2743000"}, "...":"..."}}
```

## How it works

Each dataset is one file in R2, in a shared container format: blocks of about 256 KB, each gzipped, followed by a
gzipped index and a 16-byte trailer. The Worker finds the one block that can hold the answer by binary search of the
index and fetches it with one R2 range read. Every R2 read goes through the colo's Cache API first, and responses are
cached for a day.

| blob | R2 key | holds | size |
| --- | --- | --- | --- |
| addresses | `addresses-v1.agb` | 143.6M address points, sorted by lookup key | 3.84 GB |
| ranges | `ranges-v1.agb` | 37.1M TIGER address ranges, for interpolated points | 1.71 GB |
| places | `places-v2.agb` | 45,388 US city, town, township and CDP names | 2.62 MB |
| reverse | `reverse-v1.agb` | the same addresses, ordered by Hilbert key, with a 150 m halo | 2.56 GB |
| admin | `admin-v1.agb` | state, county, place and county subdivision polygons | 18.3 MB |

A forward query with a house number tries the address index (exact, then prefix), then TIGER interpolation, then
optionally the Census geocoder. A query without a house number is a place name. See
[docs/architecture.md](docs/architecture.md).

## API

| endpoint | parameters |
| --- | --- |
| `GET /v1/geocode` | `q` (required); `lat`, `lon` (optional bias point, both together) |
| `GET /v1/reverse` | `lat`, `lon` (required); `limit` (1-10, default 1); `radius` (metres, max 150, default 100); `layers` (`address,admin`, default both) |

Results are GeoJSON Point features. Branch on `accuracy`:

| `source` | `accuracy` | meaning |
| --- | --- | --- |
| `oa` | `point` | an OpenAddresses address point |
| `nad` | `point` | a point only the National Address Database has |
| `census-ranges` | `interpolated` | estimated on the street from a TIGER address range, typically within 50-200 m |
| `census-places` | `place` | the internal point of a city, town, township or CDP |
| `census-geocoder` | none | the Census Bureau's geocoder, the last fallback (only if enabled) |

Reverse results also carry `distance` in metres, and the response has a top-level `admin` member. Full reference:
[docs/api.md](docs/api.md).

## Data sources

- [OpenAddresses](https://openaddresses.io/), the global processed parquet collection. Each source has its own
  licence; see the [OpenAddresses attribution page](https://openaddresses.io/attribution/).
- The USDOT National Address Database (NAD); see the
  [NAD disclaimer](https://www.transportation.gov/mission/open/gis/national-address-database/national-address-database-nad-disclaimer).
- US Census Bureau TIGER/Line `ADDRFEAT` address ranges, the Gazetteer, ACS 2024 5-year population (table B01003)
  and the 2025 cartographic boundary files. The Census data is public domain.
- Wikidata (CC0), for sitelink counts that rank place names.

## Development

You need `node`, `uv`, the `duckdb` CLI and `wrangler`. Run everything from the repo root.

```sh
node worker/test/local.mjs "123 main st" --lat 44.98 --lon -93.27 --blob data/addresses.agb
node worker/test/local.mjs --reverse "44.9817,-93.27"
```

Deploy the Worker with `cd worker && wrangler deploy`. The blobs are built and uploaded separately; the full recipe,
the test tool options and the Worker settings are in [docs/building.md](docs/building.md).

## Repo layout

- `worker/`: the Worker (`src/`) and the local test script (`test/local.mjs`).
- `national/`: merges, dedupes and writes the address blob.
- `reverse/`: builds and validates the reverse blob.
- `admin/`: builds and validates the administrative areas blob.
- `places/`: builds the places blob.
- `tiger/`: builds the TIGER ranges blob; see [tiger/README.md](tiger/README.md).
- `nad/` and `extract_us.sql`: source extraction.
- `data/`: build outputs (untracked).
- Root-level `*.py` scripts: the original Minnesota prototype, not part of the current pipeline.

## Documentation

- [docs/api.md](docs/api.md): full API reference, response properties, headers and errors.
- [docs/architecture.md](docs/architecture.md): blob container, lookup order, normalization, ranking, R2 reads and
  the edge cache.
- [docs/addresses.md](docs/addresses.md): the address index, its sources and the merge and dedupe rules.
- [docs/interpolation.md](docs/interpolation.md): the TIGER ranges blob and its measured accuracy.
- [docs/places.md](docs/places.md): place names, Wikidata ranking, merge rules and measurements.
- [docs/reverse.md](docs/reverse.md): the reverse blob, Hilbert order, halo, guarantee and validation.
- [docs/admin.md](docs/admin.md): the administrative areas blob, tiling, accuracy and limits.
- [docs/limits.md](docs/limits.md): the per-client rate limit, the daily R2 read budget, their cost bound and the
  recommended Cloudflare WAF rule.
- [docs/building.md](docs/building.md): rebuild, upload and deploy recipe, Worker settings, local testing.
- [docs/limitations.md](docs/limitations.md): the full list of known limitations.
- [tiger/README.md](tiger/README.md): the offline TIGER point-synthesis tooling and its experiments.

## Known limitations

- Street-only queries are not supported; without a house number a query is a place name.
- TIGER interpolation is an estimate on the street, not on the building. About 22% of full addresses get no
  interpolated point, and Puerto Rico is essentially not covered.
- The ranges blob lacks 8 counties that Census refused to serve.
- Identical addresses in different towns are told apart only by the query or the bias point.
- Place names are Census names: no neighborhoods or nicknames, and large townships can outrank smaller same-named
  cities.
- Reverse geocoding returns nothing farther than 150 m. Admin boundaries are 1:500,000 and can be off by tens of
  metres.

More in [docs/limitations.md](docs/limitations.md).
