# addressgeocoder

A "cloud native" geocoder for US street addresses (and, without a house number, US city and town names). There is no database
server: the whole address set is one static file in Cloudflare R2, and a small Cloudflare Worker answers each request with one
R2 range read. It was built to replace Mapbox geocoding for censusreporter.org.

Deployed at https://addressgeocoder.93b6cf.workers.dev (open it in a browser for a playground with a map).

```sh
curl 'https://addressgeocoder.93b6cf.workers.dev/v1/geocode?q=300+Washington+Ave+N+Minneapolis+MN'
```

```json
{"type":"FeatureCollection","features":[{"type":"Feature",
  "geometry":{"type":"Point","coordinates":[-93.272576,44.984964]},
  "properties":{"label":"300 Washington Ave N, Minneapolis, MN 55401","source":"index","dataset":"openaddresses",
    "housenumber":"300","street":"Washington Ave N","city":"Minneapolis","state":"MN","postcode":"55401"}}]}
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

1. Exact key, restricted to the state, ZIP and city named in the query. Up to 5 results. The ZIP and city may still be
   being typed: a row passes if its ZIP starts with the typed digits or its city starts with the typed city.
2. Otherwise, rows whose key starts with the typed key (prefix matching, for type-ahead and for streets spelled longer
   than typed). Up to 8 results.
3. Otherwise the same lookup again with the query read differently, for the cases where the parser split it in the wrong
   place: a two-letter region as the last word of the street, a lone direction taken as the city ("183 W 1530 N"), the
   last one or two street words as the start of the city ("4019 Bentley Pearland"), and a short word after the street
   as the start of a street type or direction ("308 Briarlake Co", "4066 Mercy LA"). The last reading only keeps rows
   with a street word that starts with that fragment.
4. Otherwise, if the ranges blob is configured, TIGER interpolation (below): an estimated point on the street.
5. Otherwise, if enabled, the Census geocoder (`CENSUS_FALLBACK`).

A query with no house number skips all of this and goes to the place lookup (below), if the places blob is configured.

Steps 1-3 are exactly the lookup of the address blob alone, so a query the address index can answer, even by prefix, is
answered as before and the ranges blob is not read. (The first design tried interpolation before the prefix suggestions;
on the 3,000-address truncation sets that replaced 243 right suggestions with a wrong interpolated point, so it was reversed.)

### TIGER interpolation (second blob)

`data/ranges.agb` is a second blob in the same container format: 59.1M lines for 37.1M TIGER/Line `ADDRFEAT` street-side
ranges, 1.71 GB. A line is `key, from_n, to_n, parity, side, street, city, state, zip, geom`; the key is
`"<hundred block> <normalized street>"` (`1200 main st`), and a range is written under every hundred block it overlaps.
`geom` is an encoded polyline. The Worker looks up `rangeKey(number, street)` (`worker/src/ranges.js`), keeps the rows whose
range contains the number with the right parity, and places the point at the matching fraction of the line, 10 m toward the
row's side. Rows are filtered and ranked with the same rules as address rows (state, ZIP, city, below); a range with no city
(7% of rows) passes a query that names a city only when its ZIP matches. Points that fall within 40 m of
a better one in the same city and ZIP (left and right sides, overlapping ranges) are merged. Up to 5 results.

If the query names no state, ZIP or city and there is no bias point, nothing is interpolated: a street such as "Main St"
exists in thousands of towns and any pick would be arbitrary. (The index step still returns what it has.) With only a
bias point, a street is interpolated only within 100 km of it; even so, about 9% of those answers are a same-named
street in the wrong town. A street whose
name displays as nothing (`N/a`, a placeholder in Puerto Rico) is dropped.
The ranges blob is opened on the first request that needs it (`RANGES_KEY` in `wrangler.jsonc`; leave it unset to turn
interpolation off). `X-Range-Reads` counts block reads of both blobs.

The house number is read as a number plus an optional prefix and suffix, shaped like the blob's housenumber field:
`W6128`, `350B` / `350 B` / `350-B`, `4400-4498`, `21900 1/2` (stored as suffix `12`) and the Wisconsin grid form
`N20 W29504` (prefix `n`, suffix `w29504`). The key uses the number only. The parser often splits the grid form
(`N61` + street `W` + `28160`, or `W293 S` + street `2663 ...`); `joinGridNumber` in `geocoder.js` puts it back together.

Rows are ranked by a score: ZIP exact 8 (a typed ZIP prefix 4), city exact 4 (a typed city prefix 2), named-state match 2,
and house number 1 if the row's prefix and suffix are what was typed, 0.5 for a plain number when something was typed, 0
for a row with a prefix or suffix that was not typed. Ties go by distance from the bias point if there is one (nearest
first, squared equirectangular distance), then by blob order. The bias never removes a row.

City comparison (`normCity`) treats "City of X", "Town of X", "Village of X", "Borough of X", "Township of X", "X Twp",
"X Township" and "X (T)" as X, because sources spell the same place all of these ways. A trailing "City" is kept
("Kansas City"). `normCity` is applied to the stored city and the typed one at request time, so no rebuild is needed.

### Place names (third blob)

A query with no house number is a place name: "Springfield, IL", "saint paul", a half-typed "minneap". It is answered from a
third blob, `data/places.agb` (1.26 MB, 46,153 places, 46,782 lines, 14 blocks, same container as the others), built by
`places/build_places.py` from US Census Bureau public-domain data:

- the 2026 Gazetteer national files for places (incorporated places and CDPs) and county subdivisions
  (`https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2026_Gazetteer/2026_Gaz_place_national.zip` and
  `.../2026_Gaz_cousubs_national.zip`): name, FUNCSTAT, land area, internal point;
- population from the ACS 2024 5-year estimates, table B01003, column B01003_E001, taken from the table-based summary file
  `https://www2.census.gov/programs-surveys/acs/summary_file/2024/table-based-SF/data/5YRData/acsdt5y2024-b01003.dat`
  (all geographies in one file, joined on the Gazetteer's GEOIDFQ). The ACS API (`api.census.gov`) now redirects every
  request to a "missing key" page, so it is not used. 59 of 46,153 places have no estimate; their population is left empty.

Rows: every place, plus county subdivisions with FUNCSTAT A (the functioning towns and townships of New England, NY, NJ, PA,
the Midwest). A subdivision with the same normalized name as a place of the same state and a point within 5 km is the same
community, and only the place is kept (2,312 of them; this keeps the place's population, which is often much smaller than the
town's: "Islip CDP" 17k stands for "Islip town" 339k). Census suffixes are stripped from the name and kept as `kind`
(`Springfield city` is Springfield, kind `city`; `Scio township`, `Amherst Town city` (Massachusetts), `Nashville-Davidson
metropolitan government (balance)` is Nashville, `Urban Honolulu CDP` is Honolulu; kinds: city, town, village, borough, township,
municipality, plantation, cdp, comunidad, zona urbana). A line is `key, name, state, kind, geoid, population, land_km2, lon,
lat`; `geoid` is in the Census Reporter form, `16000US<7-digit place GEOID>` for a place and `06000US<10-digit>` for a county
subdivision. A place is written under every distinct key among `normCity(name)` ("st paul"), `normCityPlain(name)` (as spelled)
and the plain key with st / ft / mt spelled out ("saint paul": the Gazetteer spells it "St. Paul", and the half-typed "sain"
should find it). Lines are sorted by key and, within a key, by population descending.

The lookup is `worker/src/places.js`, used when the parser finds no house number and the places blob is configured
(`PLACES_KEY`). It does not use the address parser's output beyond that test:

1. A trailing ZIP is ignored. Any other digit means it is not a place query (street names have digits).
2. A trailing state, as a code or a name, with or without a comma ("Springfield, IL", "springfield illinois", "portland or",
   "new york new york"; the longest state suffix is taken), is split off and filters the results. The whole text is always
   tried as a name too (so "Kansas City", "Oregon City", "New York", "Washington" work, and "West Virginia", which reads as a
   state alone, finds nothing). A trailing "USA" is ignored.
3. Street guard: if the last word is a street type (`st`, `ave`, `blvd`, `ct`, `way`, `loop`, ... about 40 words), only a place
   with exactly that name is returned, so "main st" or "university ave" do not return a town.
4. Both spellings of the typed name (`normCity`, folding Saint/Fort/Mount, and as typed) are looked up as key prefixes (one
   or two reads of the same one or two blocks), merged and de-duplicated by geoid.
5. Ranking: a place whose name equals the typed name comes before a longer name that starts with it ("Chicago" before "Chicago
   Heights"). Then `score = ln(1 + population) - ln(1 + km / 50)`, highest first, where `km` is the distance to the bias point
   (the distance term is 0 without a bias). At most 8 results.

Why this formula: with no bias it is population order ("springfield" lists Springfield MO, MA, IL). The log distance term says
roughly that 10 times the people is worth being 10 times farther away. Measured on 6 hand cases that need different answers
(Portland with a bias in Maine must give ME and in Kansas OR; Springfield with a bias in Massachusetts MA and in Illinois IL;
"chicago" typed in Minneapolis IL; Columbus with a bias in Georgia GA), and on how often a big city typed far from the bias is
still first (300 of the most populous places, each with the bias at another top-2000 place 300 km or more away), and how often a
place is first when the bias is 0.2 degrees (about 22 km) away (1,000 of the 2,000 most populous):

| bias term | hand cases right | far bias, top-300 still first | near bias (0.2 deg) first |
| --- | --- | --- | --- |
| none (population only) | 2 / 6 | 94.0% | 78.5% |
| `0.5 * ln(1 + km/50)` | 4 / 6 | 91.3% | 92.0% |
| `1 * ln(1 + km/50)` (used) | 6 / 6 | 90.0% | 96.5% |
| `2 * ln(1 + km/50)` | 6 / 6 | 83.7% | 98.7% |
| `4 * ln(1 + km/50)` | 5 / 6 | 68.0% | 99.1% |
| `1 * ln(1 + km/10)` | 6 / 6 | 89.3% | 98.0% |
| `1 * ln(1 + km/200)` | 5 / 6 | 90.7% | 93.5% |
| nearest first (population ignored) | 5 / 6 | 87.7% | 89.8% |

The weight 1 is the smallest that gets all six hand cases right; a larger one lets a hamlet near the user beat a big city the user
is plainly typing. (These figures come from a script that repeats the ranking on the candidate lists, so they differ slightly
from the lookup test below.)

Measured on the blob's own rows (the 2,000 most populous places, and 2,000 random others), the right place (by geoid) is the top
result for "Name, ST" 97.9% / 89.2% of the time (the misses are a township or CDP of the same name and state: the label is right
100% / 99.9%), and in the top 5 99.6% / 98.1%. For the bare name with no bias it is first 79.7% / 52.4% (many places share a
name; for the random group it is listed at all, in 8 results, 85.7%), and with a bias 0.2 degrees away 97.0% / 71.5% first.
Type-ahead with no state: first 4 letters 39% / 14% first (bias 0.2 degrees away: 69% / 32%), first 6 letters 54% / 29% (78% / 47%),
all but the last 2 letters 70% / 42% (91% / 60%); the right place is in the top 5 for 76-94% (top group) and 40-68% (random group)
without a bias.

Properties of a place feature: `label` (`Springfield, IL`), `source: "places"`, `accuracy: "place"`, `name`, `state`, `kind`,
`geoid`, `population` (omitted if unknown). The point is the internal point of the place. There is no `housenumber`, `street`
or `postcode`.

Rebuild (needs `node`; no other packages; raw downloads are kept in `data/places_raw/`, so a second run does not fetch again):

```sh
uv run --no-project python -I places/build_places.py          # -> data/places.agb (1.26 MB)
uv run --with=awscli aws s3 cp data/places.agb s3://<bucket>/places-v1.agb --endpoint-url https://<account id>.r2.cloudflarestorage.com
```

The key must match `PLACES_KEY` in `worker/wrangler.jsonc`; leave it unset to turn place lookup off. The blob is opened on the
first request without a house number; `X-Range-Reads` counts its block reads too.

## API

`GET /v1/geocode?q=<text>[&lat=<deg>&lon=<deg>]`

Returns `application/geo+json`: a FeatureCollection of Point features. It is empty if nothing matched or if `q` is
shorter than 3 characters. Feature properties:

| property | meaning |
| --- | --- |
| `label` | display string, e.g. `300 Washington Ave N, Minneapolis, MN 55401`, or `Springfield, IL` for a place |
| `source` | `index` (our data), `tiger` (interpolated from a TIGER address range), `places` (a city, town or other place name) or `census` (fallback) |
| `accuracy` | `point` (a real address point, `source` is `index`), `interpolated` (`source` is `tiger`: a point on the street at the estimated position, typically within 50-200 m) or `place` (`source` is `places`: the internal point of a city, town, township or CDP, not an address). Not present for `census`. Branch on this field |
| `name`, `kind`, `geoid`, `population` | only when `source` is `places`. `name` is the name without Census suffixes, `kind` is `city`, `town`, `village`, `borough`, `township`, `municipality`, `plantation`, `cdp`, `comunidad` or `zona urbana`, `geoid` is the Census Reporter form (`16000US1772000` for a place, `06000US...` for a county subdivision), `population` the ACS 5-year estimate (absent if unknown). `state` is also set |
| `dataset` | `openaddresses` or `nad`; only when `source` is `index` |
| `housenumber`, `street`, `city`, `state`, `postcode` | address parts; only when `source` is `index` or `tiger`. `housenumber`, `street` and `city` are in display form (below), `state` and `postcode` as stored. For `tiger`, `housenumber` is the number as typed and `street`/`city`/`postcode` come from the TIGER range (`city` and `postcode` can be empty) |

Display form (`worker/src/display.js`, USPS style): title case (`McDonald`, `O'Brien`, `US 80`), street types and
directionals abbreviated (`Ave`, `St`, `N`; not for a street named by a letter: `E St`, `Ave H`), ordinals added to bare
numbered streets (`5 AVE` becomes `5th Ave`), house numbers as people write them (`350 a` is `350A`, `21900 12` is
`21900 1/2`, `n20 w29504` is `N20 W29504`, `91 1082` is `91-1082`), and cities cleaned (`CITY OF OSHKOSH` is `Oshkosh`,
`Twp` is `Township`, county names, state codes, digits and `Unincorporated` are dropped). Parts that are missing are left
out. A label pasted back into the search box finds the same address: the street keeps the same `normStreet` key as the
stored one, so an abbreviation the normalizer does not know (`Cv`, `Trce`, `Wy`) is not used, and a street with a doubled
word from the source (`E E Ashmore Ave Ave`) keeps it.

Census fallback features carry only `label` and `source`.

Behavior to know about:

- Without a house number the query is a place name (see "Place names"); a street-only query ("main st") returns nothing, by
  design. A query with a house number never reads the places blob and is answered exactly as before.
- `lat` and `lon` (decimal degrees) are an optional bias point. Both are required together; if either is present and the
  pair is not finite numbers with lat in [-90, 90] and lon in [-180, 180], the response is 400 with an `error` field.
  Without them, US visitors get a bias from Cloudflare's approximate location (`request.cf.latitude` / `longitude`),
  rounded to the nearest 0.5 degree so nearby visitors share cache entries; other visitors get none. The bias only
  ranks results (nearest first, after the ZIP, city and state matches) and never filters them. A state, ZIP or city
  named inside `q` does filter. There is no `state` parameter.
- Prefix matching: `300 washington av` returns suggestions while the user is still typing. A half-typed city or ZIP
  (`300 washington ave n minn`, `... 554`) works too.
- TIGER interpolation (`source: tiger`) is tried only when the address index has no match for a query that has a house
  number and is not a partial street, and needs a state, ZIP, city or bias point (see above).
- The optional Census fallback (`CENSUS_FALLBACK=true`) is tried only when neither the index nor TIGER has a match for a
  query that has a house number and is not a partial street.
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
   must also hold `model.bin`, the parser model from openaddresses/extracter. Locally `model/model.bin` is `tok-v12` (the
   autocomplete model) and `model/model-general.bin` is the model it replaced; both load with the same wasm.
7. Build and upload the TIGER ranges blob (optional; without it the Worker works as before). It needs the address index
   from step 4 (`data/national_index_v2`, used to give each range a city by ZIP):
   ```sh
   uv run python -I tiger/download.py --states ALL                    # ADDRFEAT county zips + state PLACE zips -> data/tiger_raw
   uv run --no-project --with duckdb --with pyarrow python -I tiger/build_ranges.py --states US   # -> data/tiger_ranges/state=XX/data.parquet
   uv run --no-project --with duckdb python -I tiger/build_ranges_blob.py                          # -> data/ranges.agb (1.71 GB)
   uv run --with=awscli aws s3 cp data/ranges.agb s3://<bucket>/ranges-v1.agb --endpoint-url https://<account id>.r2.cloudflarestorage.com
   ```
   The key must match `RANGES_KEY` in `worker/wrangler.jsonc`. The current file lacks 8 counties that Census refused to
   serve: GA 13143, ID 16053, IN 18061, 18079 and 18143, KS 20203, MI 26001 and PR 72151. See `tiger/README.md`.
8. Build and upload the places blob (optional; see "Place names"): `places/build_places.py`, then copy `data/places.agb` to R2 as
   `places-v1.agb` as in step 6.
9. Deploy the Worker:
   ```sh
   cd worker && wrangler deploy
   ```

Worker settings are in `worker/wrangler.jsonc`: the R2 binding `INDEX`, and the vars `BLOB_KEY`, `RANGES_KEY`, `PLACES_KEY`,
`ALLOWED_ORIGIN` and `CENSUS_FALLBACK`. To publish a new blob without downtime, upload it under a new key and change `BLOB_KEY`
(or `RANGES_KEY`, `PLACES_KEY`). The response cache name (`addressgeocoder-geojson-v12` in `index.js`) is bumped when response
shapes change, so a deploy does not serve day-old cached answers.

Local testing runs the geocoder against local blobs and a local `model.bin`, without the Worker runtime:

```sh
node worker/test/local.mjs "123 main st" [--lat 44.98 --lon -93.27] [--blob data/addresses.agb] [--model <path to model.bin>]
                           [--ranges data/ranges.agb | --no-ranges] [--places data/places.agb | --no-places] [--no-index]
node worker/test/local.mjs --batch queries.jsonl [--out results.jsonl]
```

`data/ranges.agb` and `data/places.agb` are used by default when they exist (a place result also prints its kind, geoid and
population). `--no-index` replaces the address blob with an empty one, so the TIGER
path can be tried on addresses the index would answer. With `--lat`/`--lon` each result is printed with its distance from
the bias point; each result also shows `source/accuracy`. Batch mode reads one
`{"q","lon","lat","bias_lat","bias_lon"}` object per line (`lon`/`lat` are the expected answer, the bias fields are
optional) and reports the hit rate (top result within 0.0005 degrees), empty results and average range reads.

## Repo layout

- `worker/src/`: `index.js` (HTTP routes, caching, CORS), `geocoder.js` (parse, lookup, rank, interpolation step, fallback), `blob.js` (blob
  reader), `ranges.js` (ranges blob line format, polyline decoding, interpolation), `normalize.js` (the shared normalizer), `display.js` (label and field formatting), `parser.js` with `addressparser.wasm` and `addressparser.mjs` (the
  address parser), `states.js`, `playground.js` (the page at `/`).
- `national/`: `build_national.py`, `build_blob.py`, `normalize_cli.mjs`.
- `places/`: `build_places.py`, which builds the places blob from the Census Gazetteer and ACS (the Worker reads it with
  `worker/src/places.js`).
- `nad/` and `extract_us.sql`: source extraction.
- `tiger/`: builds the TIGER ranges blob (`download.py`, `build_ranges.py`, `build_ranges_blob.py`); the Worker reads it
  with `worker/src/ranges.js`. See [tiger/README.md](tiger/README.md).
- `data/`: build outputs (untracked).

## Legacy

The root-level scripts `build_index.py`, `build_shards.py`, `geocoder.py`, `evaluate.py`, `parity.py` and `normalize.py`
are the original Minnesota-only prototype (about 1,000 gzipped JSON shards). They are not part of the current pipeline.
`tiger/` still imports `normalize.py`, so leave that file in place.

## Known limitations

- TIGER interpolation (measured with the address index switched off, 100 real addresses per state, 5,001 queries per
  form). Full address (street, city, state, ZIP): 78% get an interpolated point; of those the median error is 46 m, 81% are
  within 100 m, 98% within 500 m, and 0.1% are in the wrong place (5 km or more off). With only a ZIP, or only a city
  and state, the same: 77% / 75% answered, median 46 m. With a city but no state, 1% of answers are in another town of that
  name. With no place at all but a bias point 15-25 km from the address: 86% get a point, median 57 m, but 14% are in the
  wrong place (the street name exists elsewhere nearer to the bias, or only elsewhere), so a bias is a weak substitute for a place.
  22% of full addresses get nothing. Of those, 59% have no range under that street's key at all in the hundred block
  (the street is not in TIGER under that normalized name, or the county is one of the 8 missing), 18% have the key only in
  other states, 7% have the street but the number is outside every range or has the wrong parity, and 15% have a matching
  range whose ZIP or city contradicts the query.
- Puerto Rico is essentially not covered, because its TIGER street names differ from the address sources' (the full-address
  test found no match for the single PR address it sampled).
- The 8 counties missing from the ranges blob (see the build steps) have no interpolation.
- Interpolated points are on the street, 10 m toward the side, not on the building. Results are estimates; check `accuracy`.

- Street-only queries are not supported (they return nothing, or a place if one has exactly that name: "broadway" returns the
  small towns called Broadway). A half-typed street word with no street type ("universi") returns places that start with it.
- Places: a county subdivision with a large population (Illinois, Indiana and Ohio townships hold whole suburbs: Maine
  township IL 137k, Washington township IN 138k) outranks smaller cities of the same name, and several subdivisions of one state
  can share a label ("Washington, PA" is dozens of townships; use `geoid` to tell them apart; the county is not in the data).
  A subdivision that duplicates a place is dropped and takes the place's smaller population. Only a trailing state is read, and
  only whole (`il`, `illinois`; not `ill`). "St. Louis" is also found as "saint louis", but a first word typed half
  ("sain lou") finds nothing. Names are the Census names: no "Twin Cities", no neighborhoods, no counties. 59 places have no
  population estimate, and the ACS 2024 population is paired with the 2026 Gazetteer, so a place created in between has none.
  With at most 8 results, a common name ("Washington", "Franklin", 100+ places) is not fully listed.
- Identical addresses in different towns are told apart only by the state, ZIP or city in the query, or ranked by distance from the bias point (`lat`/`lon`, or the visitor's
  approximate location). With no bias the order among them is arbitrary but stable.
- About 91,000 groups of the same address 0.5-2 km apart are kept as separate points.
- Some rows have no city.
- The Census fallback can return a different directional than the one asked for.
- The parser sometimes folds part of a city into the street. The Worker retries a miss with the last one or two street
  words moved to the city, which recovers most of these, at the cost of up to a few extra range reads on a miss.
- The parser model in use is `tok-v12` (autocomplete-oriented). It reads a short fragment after the street as part of the
  street ("308 Briarlake Co"), tags a short number after the street as a ZIP ("10200 Belle Rive Blvd 4904"), and often
  splits the Wisconsin grid number. These are handled in `geocoder.js` where cheap (see lookup step 3 and `joinGridNumber`),
  but a misread query can still return nothing or suggestions for a different street type.
- Labels do not abbreviate a street type the normalizer does not know (`Cove`, `Trace`, `Extension`, `Wy`, `Lp`), and keep
  a doubled word from the source, because a pasted label has to normalize to the stored key. Fixing these needs a change to
  `normStreet` and a rebuild of the blob.
- A source city that holds a state and ZIP without a comma ("BEACH ND 58621") is shown as is when the row has no ZIP.
- The address text "Unit 2730" and similar sometimes sits in the stored street.
