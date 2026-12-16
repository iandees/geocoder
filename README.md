# addressgeocoder

A "cloud native" geocoder for US street addresses. There is no database server: the whole address set is one static
file in Cloudflare R2, and a small Cloudflare Worker answers each request with one R2 range read. It was built to replace
Mapbox geocoding for censusreporter.org.

Deployed at https://addressgeocoder.93b6cf.workers.dev (open it in a browser for a playground with a map).

```sh
curl 'https://addressgeocoder.93b6cf.workers.dev/v1/geocode?q=300+Washington+Ave+N+Minneapolis+MN'
```

```json
{"type":"FeatureCollection","features":[{"type":"Feature",
  "geometry":{"type":"Point","coordinates":[-93.272576,44.984964]},
  "properties":{"label":"300 Washington Avenue North, Minneapolis, MN 55401","source":"index","dataset":"openaddresses",
    "housenumber":"300","street":"Washington Avenue North","city":"Minneapolis","state":"MN","postcode":"55401"}}]}
```

That response also carried the headers `Server-Timing: geocode;dur=606` and `X-Range-Reads: 1`.

## How it works

Data comes from two sources:

- OpenAddresses, the global processed parquet collection (`extract_us.sql`).
- The USDOT National Address Database, NAD (`nad/extract_nad.py`, `nad/extract_nad.sql`).

`national/build_national.py` merges them per state, normalizes street and city names, and removes duplicates. Rows with
the same normalized street and house number (prefix and suffix included) are duplicates if they are within about 100 m,
or if they share a 5-digit ZIP and are within about 500 m. Of a duplicate pair, the better-ranked row is kept:
OpenAddresses before NAD, then precise coordinates before coarse ones, then rows with a city before rows without. Units
are ignored, so apartments in one building collapse to one point. Rows with house number 0 are dropped.

`national/build_blob.py` then writes everything into one file, `data/addresses.agb`. Each address is a tab-separated
line, sorted by the lookup key `"<house number> <normalized street>"`, for example `350 5 ave`. Consecutive lines are
gzipped in blocks of about 256 KB. The file ends with a gzipped JSON index (the first key of every block and the byte
offsets) and a 16-byte trailer (index offset, index length, magic `AGB1`). The format is documented in the docstring of
`national/build_blob.py`. The current build has 143,587,846 addresses in 39,453 blocks, 3.84 GB, with a 467 KB gzipped
index.

At request time the Worker (`worker/`) loads the block index once per isolate, parses the query with the
openaddresses/extracter address parser (compiled to WebAssembly; its `model.bin` is read from R2), builds the same key,
binary-searches the in-memory index for the one block that can hold it, fetches that block with one R2 range read, and
scans it. Decoded blocks are cached in memory per isolate, and responses are cached for a day.

There is one normalizer, `worker/src/normalize.js`. The Worker uses it per request and the build uses it through
`national/normalize_cli.mjs`, so keys written at build time match keys computed at query time.

Lookup order in `worker/src/geocoder.js`:

1. Exact key, restricted to the state, ZIP and city named in the query. Up to 5 results.
2. Otherwise, rows whose key starts with the typed key (prefix matching, for type-ahead and for streets spelled longer
   than typed). Up to 8 results.
3. Otherwise, if enabled, the Census geocoder (`CENSUS_FALLBACK`).

Rows are ranked by a score (ZIP match 8, city match 4, named-state match 2, plain house number 0.5), then, if there is
a bias point, by distance from it (nearest first, squared equirectangular distance), then by blob order. The bias never
removes a row.

## API

`GET /v1/geocode?q=<text>[&lat=<deg>&lon=<deg>]`

Returns `application/geo+json`: a FeatureCollection of Point features. It is empty if nothing matched or if `q` is
shorter than 3 characters. Feature properties:

| property | meaning |
| --- | --- |
| `label` | display string, e.g. `300 Washington Avenue North, Minneapolis, MN 55401` |
| `source` | `index` (our data) or `census` (fallback) |
| `dataset` | `openaddresses` or `nad`; only when `source` is `index` |
| `housenumber`, `street`, `city`, `state`, `postcode` | address parts as the source spelled them; only when `source` is `index` |

Census fallback features carry only `label` and `source`.

Behavior to know about:

- A house number is required. Street-only queries return nothing, by design.
- `lat` and `lon` (decimal degrees) are an optional bias point. Both are required together; if either is present and the
  pair is not finite numbers with lat in [-90, 90] and lon in [-180, 180], the response is 400 with an `error` field.
  Without them, US visitors get a bias from Cloudflare's approximate location (`request.cf.latitude` / `longitude`),
  rounded to the nearest 0.5 degree so nearby visitors share cache entries; other visitors get none. The bias only
  ranks results (nearest first, after the ZIP, city and state matches) and never filters them. A state, ZIP or city
  named inside `q` does filter. There is no `state` parameter.
- Prefix matching: `300 washington av` returns suggestions while the user is still typing.
- The optional Census fallback (`CENSUS_FALLBACK=true`) is tried only when the index has no match for a query that has a
  house number and is not a partial street.
- Response headers: `Server-Timing: geocode;dur=<ms>`, `X-Range-Reads: <n>`, the number of R2 range reads this
  request made, and, when a bias was used, `X-Bias: <lat>,<lon>;source=query` (from the URL) or `;source=auto`
  (Cloudflare location; the rounded values used for ranking).
- On an internal error the response is a FeatureCollection with an `error` field and status 502. CORS is limited to
  `ALLOWED_ORIGIN`.

`GET /` is the playground page. `GET /health` returns `{"ok":true}`.

## Rebuilding and deploying

Run everything from the repo root. Python is run as `uv run --no-project --with duckdb python -I <script>`. You need
`node`, the `duckdb` CLI, `uv` and `wrangler`.

1. Extract OpenAddresses (reads about 10 GB over HTTP, writes `data/us_v2.parquet`):
   ```sh
   duckdb -f extract_us.sql
   ```
2. Extract NAD from the NAD text zip into `part_*.parquet` files:
   ```sh
   uv run --no-project --with zipfile-inflate64 python -I nad/extract_nad.py <TXT.zip> TXT/NAD_r24.txt <work dir> <output dir>
   ```
3. Partition both extracts by state into `data/us_by_state_v2/state=XX/*.parquet` and
   `data/nad_by_state/state=XX/*.parquet`, the layout `build_national.py` reads. No script in this repo does this.
4. Merge, normalize and dedupe (use `--states MN,OK` for a test run):
   ```sh
   uv run --no-project --with duckdb python -I national/build_national.py --states ALL --oa data/us_by_state_v2 --nad data/nad_by_state --out data/national_index_v2
   ```
5. Write the blob (use `--states MN` for a small test blob):
   ```sh
   uv run --no-project --with duckdb python -I national/build_blob.py --index data/national_index_v2 --out data/addresses.agb
   ```
6. Upload the blob to R2 through the S3-compatible API. `wrangler r2 bulk put` is rate limited, so use this instead.
   Keep credentials in an untracked `.env` (it is in `.gitignore`).
   ```sh
   uv run --with=awscli aws s3 cp data/addresses.agb s3://<bucket>/addresses-v1.agb --endpoint-url https://<account id>.r2.cloudflarestorage.com
   ```
   The bucket is `addressgeocoder-index`, and the key must match `BLOB_KEY` in `worker/wrangler.jsonc`. The same bucket
   must also hold `model.bin`, the parser model from openaddresses/extracter.
7. Deploy the Worker:
   ```sh
   cd worker && wrangler deploy
   ```

Worker settings are in `worker/wrangler.jsonc`: the R2 binding `INDEX`, and the vars `BLOB_KEY`, `ALLOWED_ORIGIN` and
`CENSUS_FALLBACK`. To publish a new blob without downtime, upload it under a new key and change `BLOB_KEY`.

Local testing runs the geocoder against a local blob and a local `model.bin`, without the Worker runtime:

```sh
node worker/test/local.mjs "123 main st" [--lat 44.98 --lon -93.27] [--blob data/addresses.agb] [--model <path to model.bin>]
node worker/test/local.mjs --batch queries.jsonl [--out results.jsonl]
```

With `--lat`/`--lon` each result is printed with its distance from the bias point. Batch mode reads one
`{"q","lon","lat","bias_lat","bias_lon"}` object per line (`lon`/`lat` are the expected answer, the bias fields are
optional) and reports the hit rate (top result within 0.0005 degrees), empty results and average range reads.

## Repo layout

- `worker/src/`: `index.js` (HTTP routes, caching, CORS), `geocoder.js` (parse, lookup, rank, fallback), `blob.js` (blob
  reader), `normalize.js` (the shared normalizer), `parser.js` with `addressparser.wasm` and `addressparser.mjs` (the
  address parser), `states.js`, `playground.js` (the page at `/`).
- `national/`: `build_national.py`, `build_blob.py`, `normalize_cli.mjs`.
- `nad/` and `extract_us.sql`: source extraction.
- `tiger/`: a separate experiment, not yet integrated, that interpolates points from TIGER address ranges. See
  [tiger/README.md](tiger/README.md).
- `data/`: build outputs (untracked).

## Legacy

The root-level scripts `build_index.py`, `build_shards.py`, `geocoder.py`, `evaluate.py`, `parity.py` and `normalize.py`
are the original Minnesota-only prototype (about 1,000 gzipped JSON shards). They are not part of the current pipeline.
`tiger/` still imports `normalize.py`, so leave that file in place.

## Known limitations

- Street-only queries are not supported.
- Identical addresses in different towns are told apart only by the state, ZIP or city in the query, or ranked by distance from the bias point (`lat`/`lon`, or the visitor's
  approximate location). With no bias the order among them is arbitrary but stable.
- About 91,000 groups of the same address 0.5-2 km apart are kept as separate points.
- Some rows have no city.
- The Census fallback can return a different directional than the one asked for.
- The parser sometimes folds part of a city into the street.
