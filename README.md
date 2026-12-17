# addressgeocoder

A "cloud native" geocoder for US street addresses (and, without a house number, US city and town names). There is no database
server: the whole address set is one static file in Cloudflare R2, and a small Cloudflare Worker answers each request with one
R2 range read. It was built to replace Mapbox geocoding for censusreporter.org.

Deployed at https://geocoder.mapki.com (open it in a browser for a playground with a map). The same Worker also answers at
https://addressgeocoder.93b6cf.workers.dev.

```sh
curl 'https://geocoder.mapki.com/v1/geocode?q=300+Washington+Ave+N+Minneapolis+MN'
```

```json
{"type":"FeatureCollection","features":[{"type":"Feature",
  "geometry":{"type":"Point","coordinates":[-93.272576,44.984964]},
  "properties":{"label":"300 Washington Ave N, Minneapolis, MN 55401","source":"oa","accuracy":"point",
    "housenumber":"300","street":"Washington Ave N","city":"Minneapolis","state":"MN","postcode":"55401"}}]}
```

That response also carried the headers `Server-Timing: geocode;dur=606, ...` (see "R2 reads and the edge cache") and `X-Range-Reads: 1`.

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
scans it. Decoded blocks are cached in memory per isolate, the compressed bytes of every R2 read are cached in the colo's
Cache API (see "R2 reads and the edge cache"), and responses are cached for a day.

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
third blob, `data/places.agb` (2.62 MB, 45,388 places, 45,998 lines, 26 blocks, same container as the others), built by
`places/build_places.py` from US Census Bureau public-domain data and Wikidata (CC0):

- the 2026 Gazetteer national files for places (incorporated places and CDPs) and county subdivisions
  (`https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2026_Gazetteer/2026_Gaz_place_national.zip` and
  `.../2026_Gaz_cousubs_national.zip`): name, FUNCSTAT, land area, internal point;
- population from the ACS 2024 5-year estimates, table B01003, column B01003_E001, taken from the table-based summary file
  `https://www2.census.gov/programs-surveys/acs/summary_file/2024/table-based-SF/data/5YRData/acsdt5y2024-b01003.dat`
  (all geographies in one file, joined on the Gazetteer's GEOIDFQ). The ACS API (`api.census.gov`) now redirects every
  request to a "missing key" page, so it is not used. 59 of 45,388 places have no estimate; their population is left empty;
- Wikidata, for a sitelink count and a QID per place (`places/wikidata_fetch.py`; one request at a time with a generic
  User-Agent, back-off on 429/5xx, every response cached in `data/places_raw/wikidata/`, so a rerun works offline). The join key
  is the GNIS Feature ID, which is the Gazetteer's `ANSICODE` and Wikidata's P590 (`wdt:P590`), 500 ids per SPARQL query
  (98 queries, a few minutes). Where a GNIS id has several items the one whose instance-of is a settlement kind (city, town,
  township, CDP, ...) and then the one with more sitelinks wins (a school or post office sharing the id loses). For a place the
  FIPS 55-3 code (P774, `SS-PPPPP` = state FIPS and the GEOID's place part) is a second candidate and the item with more sitelinks
  wins: the GNIS id of a consolidated "(balance)" entity such as Indianapolis or Athens GA belongs to a 1-2 sitelink stub item in
  Wikidata, while the city's own item (165 sitelinks) carries the FIPS code (65 places changed item this way). An item claimed
  by two rows (24 items, mostly a CDP and the town around it) stays with the row whose name equals its label. Coverage: 98.6% of the 32,363 Gazetteer places, 99.7% of the 16,103
  functioning county subdivisions, 99.8% of the 2,000 most populous rows (by the GNIS id alone 97.6% / 99.7% / 99.3%); 98.9% of
  the final rows. Of 47,971 joins, 180 have an item label and a Census name that do not contain each other (all spelling:
  diacritics, "St." / "Saint", renamed places such as Squaw Valley CDP = Yokuts Valley, "Fort Rucker" = Fort Novosel); 30
  random joins were checked by hand for name and state and all were right. If Wikidata cannot be reached and there is no cache the
  build still succeeds, prints a warning, and leaves `wikidata` / `sitelinks` empty (the ranking then falls back to
  population and kind);
- the Census cartographic boundary files, `https://www2.census.gov/geo/tiger/GENZ2025/shp/cb_2025_us_place_500k.zip` and
  `cb_2025_us_cousub_500k.zip` (the latest vintage that has both; GENZ2026 does not exist yet), for a bounding box per row. The
  builder reads each polygon record's own bounding box from the `.shp` (standard library only, no geometry; the join is the
  `.dbf` GEOID, the Gazetteer's form). The vintage is one year older than the Gazetteer, so a place created or renamed since has
  no box: 99.9% of the Gazetteer places (32,344 of 32,363) and 100.0% of the subdivisions match; 19 of the 45,388 final rows have
  an empty box (a few CDPs and towns, mostly NC, CA, CO). The shapefile is clipped to the shoreline.

Rows: every place, plus county subdivisions with FUNCSTAT A (the functioning towns and townships of New England, NY, NJ, PA,
the Midwest). A subdivision with the same normalized name as a place of the same state is the same community, and only the
place is kept, when their internal points are within 15 km, or within 25 km and in the same county (3,077 of them). Of the
5,043 subdivisions that have a same-named place in the state, 2,312 are within 5 km, 734 more within 15 km, and the same-
county share falls from 94% at 5-8 km and 75-86% at 8-15 km to 37% at 20-25 km and 3% at 40-60 km (the far ones are different
towns: Glendale WI the city and the 655-person town 250 km away); at 15-25 km the pairs that share a county look like the same
community (Crystal Falls, Conyngham, Minocqua) and the others do not (Hopewell, Harmony), which is why the longer cut needs the
county. A merged row is the place (its name, kind, geoid, point and box) with the larger of the two populations (carried over
for 2,239 places: "Islip CDP" 17k is now the 339k of "Islip town") and the item with more sitelinks of the two. One known
mistake of the 25 km rule: "Green Bay town WI" (2,019 people, a different municipality 17 km out) is merged into Green Bay city.
Census suffixes are stripped from the name and kept as `kind`
(`Springfield city` is Springfield, kind `city`; `Scio township`, `Amherst Town city` (Massachusetts), `Nashville-Davidson
metropolitan government (balance)` is Nashville, `Urban Honolulu CDP` is Honolulu; kinds: city, town, village, borough, township,
municipality, plantation, cdp, comunidad, zona urbana). A line is `key, name, state, kind, geoid, population, land_km2, lon,
lat, wikidata, sitelinks, county, qualifier, west, south, east, north`; `geoid` is in the Census Reporter form,
`16000US<7-digit place GEOID>` for a place and `06000US<10-digit>` for a county subdivision. `wikidata` is the QID and `sitelinks`
its sitelink count (both empty when there is no item). `county` is the county (Wikidata's name for the county FIPS, P882; a
Connecticut row says "... Planning Region") of the row: for a subdivision it is in its GEOID; a place has none in the Gazetteer, so
it is the county of the nearest county subdivision's internal point in the state (the repo has no county polygons). Checked
against the same-named subdivision, whose county is exact, it agrees for 99.7% of the 2,312 pairs within 5 km and 94% at 5-8 km;
11.3% of places are flagged unsure at build time (the nearest subdivision of another county is less than 1.5 times as far),
which are the ones next to a county line, and a place that spans counties gets the county of its internal point's neighbourhood.
32 rows have no county name (their code is not among Wikidata's P882 items). `qualifier` is empty, except for the places of a state that share a normalized name
with a more important one, which carry their county in the label ("Glendale, Monroe County, WI"; when two of them are in the same
county the kind goes first, "Rutland, village, LaSalle County, IL"). `west, south, east, north` is the bounding box with 5 decimals,
empty when unknown; a box that crosses the antimeridian is stored with west > east (GeoJSON; the reader handles it, and the
builder prints the rows), and none of the 45,388 does. A place is written under every distinct key
among `normCity(name)` ("st paul"), `normCityPlain(name)` (as spelled) and the plain key with st / ft / mt spelled out ("saint
paul": the Gazetteer spells it "St. Paul", and the half-typed "sain" should find it). Lines are sorted by key and, within a key, by
importance (below) descending.

Same name in one state. Before this change 2,621 (name, state) groups held more than one place (7,412 rows); now 1,956 groups
(5,982 rows) do: 1,357 pairs and 599 of three or more, nearly all genuinely different places (townships in different counties,
a city and a distant town). The most important of a group keeps the plain label, the others carry the county, so no two rows
share a label (checked: 0 shared labels). Both a city and a same-named township are returned when they are different places and
one when they are the same community. The query can name the county ("glendale monroe county wi").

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
5. Ranking, highest score first, at most 8 results:
   `score = importance + 5 * [name equals the typed name] - 2 * ln(1 + km / 50)` with
   `importance = ln(1 + population) + 2 * ln(max(sitelinks, 20) / 20) - kind penalty`. `km` is the distance to the bias point
   (the term is 0 without a bias); `sitelinks` is the Wikidata item's sitelink count, and a missing item or fewer than 20 counts as
   20 (so a place without an item, or with a stub item, is not punished; only notable places gain); the kind penalty is 3 for a
   township and 0.5 for a CDP, comunidad or zona urbana. The exact-name bonus 5 is a factor of about 150 in importance.
6. The query may name the county after the name and before the state ("glendale monroe county wi", also "parish"): the name is
   then looked up with that county as a filter.

Why: with population alone and a hard "exact name first" tier, "washington" listed Washington DC, then townships in Indiana
(138k) and Ohio (63k); "chicago" listed Chicago ND (a township of 42 people) before Chicago Heights; "new york" a 197-person
township second; "paris" Paris OH (a township) before Paris TX; "franklin" two townships before Franklin MA and OH. Wikidata
sitelinks (the number of language editions and sister projects with a page on the item; median 24 for a US place, 138 for
Springfield IL, 280 for Chicago) separate a town people know from a township of the same name, which population cannot (townships are
large and have no town centre), and an exact-name bonus lets a far more important longer name beat an obscure exact one.

Measured with each place looked up by its own name (right place first / in the top 5, %), on three sets of 2,000 rows of the
blob: the most populous, a random draw of the rest, and the most-linked on Wikidata (the first set rewards population by how it is
built and the third rewards sitelinks, so neither can settle which signal is right; the random set is the fair one). "Name, ST" is
"Springfield, IL"; "+bias" puts the bias point 0.2 degrees (22 km) from the place; "first 6" is the first 6 letters, "-2" the name
without its last 2 letters.

| variant | Name, ST | Name | Name +bias | first 6 | first 6 +bias | -2 | -2 +bias |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **most populous 2,000** | | | | | | | |
| a. population, exact-name tier (before) | 98.8 / 99.9 | 87.1 / 99.5 | 98.8 / 100 | 62.1 / 89.4 | 80.3 / 91.8 | 78.7 / 96.9 | 94.1 / 98.7 |
| b. sitelinks only | 96.8 / 99.3 | 78.0 / 93.2 | 97.0 / 99.8 | 52.1 / 78.5 | 78.5 / 91.0 | 69.5 / 88.7 | 91.4 / 97.7 |
| c. population + 1 x ln(1 + sitelinks) | 98.6 / 99.9 | 86.1 / 98.7 | 96.8 / 100 | 61.1 / 88.4 | 77.3 / 91.8 | 78.0 / 95.5 | 91.2 / 98.6 |
| c. population + 2 x ln(1 + sitelinks) | 98.2 / 99.9 | 84.7 / 97.6 | 94.5 / 99.6 | 59.8 / 87.0 | 74.5 / 91.0 | 76.8 / 94.2 | 88.6 / 97.1 |
| d. c(2) with sitelink floor 20, township -1, CDP -0.5, no item -1 | 98.0 / 99.9 | 83.7 / 97.0 | 93.6 / 99.0 | 58.7 / 86.3 | 73.1 / 90.1 | 76.0 / 93.6 | 87.8 / 96.4 |
| e. population, exact name as a bonus of 5 | 98.8 / 99.9 | 87.1 / 99.5 | 98.8 / 100 | 64.1 / 91.2 | 87.3 / 98.5 | 79.3 / 97.4 | 96.2 / 99.6 |
| **used**: floor 20 x 2, township -3, CDP -0.5, bonus 5, bias weight 2 | 97.9 / 99.9 | 83.5 / 96.3 | 96.4 / 99.9 | 62.6 / 89.4 | 89.4 / 98.6 | 77.3 / 94.0 | 93.8 / 98.8 |
| **random 2,000 of the rest** | | | | | | | |
| a. | 91.0 / 98.0 | 53.5 / 80.4 | 72.3 / 93.0 | 30.9 / 57.5 | 48.1 / 76.6 | 43.1 / 68.1 | 61.6 / 85.7 |
| b. | 91.7 / 98.2 | 53.5 / 81.0 | 93.0 / 99.8 | 31.6 / 57.7 | 72.1 / 89.7 | 43.9 / 70.3 | 85.0 / 96.5 |
| c. (1) | 90.8 / 98.2 | 53.9 / 80.0 | 67.9 / 90.3 | 30.9 / 57.1 | 44.5 / 72.7 | 43.1 / 68.5 | 57.4 / 82.3 |
| c. (2) | 91.3 / 98.3 | 54.3 / 79.5 | 65.8 / 88.2 | 31.1 / 56.9 | 42.4 / 69.9 | 43.4 / 68.5 | 55.3 / 79.3 |
| d. | 91.2 / 98.3 | 54.5 / 79.5 | 65.0 / 87.8 | 31.5 / 56.9 | 41.6 / 69.4 | 43.8 / 68.9 | 54.9 / 78.6 |
| e. | 90.9 / 98.0 | 53.3 / 79.8 | 72.2 / 92.9 | 30.9 / 57.8 | 48.6 / 77.1 | 43.1 / 68.2 | 61.7 / 85.9 |
| **used** | 90.5 / 97.8 | 53.5 / 77.9 | 78.1 / 94.3 | 31.4 / 57.6 | 57.9 / 86.1 | 43.9 / 68.7 | 69.6 / 89.1 |
| **most-linked 2,000** | | | | | | | |
| a. | 99.9 / 100 | 79.0 / 97.5 | 97.0 / 99.8 | 58.3 / 87.8 | 80.2 / 93.8 | 68.7 / 93.3 | 91.4 / 98.6 |
| b. | 100 / 100 | 86.5 / 99.8 | 99.8 / 100 | 65.9 / 92.5 | 85.5 / 94.5 | 77.6 / 97.7 | 96.1 / 99.1 |
| c. (1) | 100 / 100 | 81.5 / 98.7 | 96.5 / 99.9 | 60.8 / 89.9 | 79.3 / 94.0 | 71.4 / 95.0 | 90.9 / 98.8 |
| c. (2) | 100 / 100 | 82.8 / 98.8 | 95.7 / 100 | 62.5 / 90.4 | 78.3 / 94.2 | 73.2 / 95.7 | 90.1 / 98.7 |
| d. | 100 / 100 | 83.2 / 98.9 | 95.7 / 100 | 63.0 / 90.4 | 78.4 / 94.2 | 73.5 / 95.9 | 90.2 / 98.7 |
| e. | 99.9 / 100 | 79.0 / 97.5 | 97.0 / 99.8 | 59.8 / 88.8 | 86.2 / 97.7 | 69.4 / 93.5 | 93.4 / 99.2 |
| **used** | 100 / 100 | 83.1 / 98.8 | 98.7 / 100 | 66.9 / 93.9 | 94.2 / 99.7 | 74.7 / 96.3 | 97.5 / 99.9 |

(These runs are on the rows of the new blob, merged and carried over, so "a." is not the previous release; against the previous
blob and code, "Name, ST" was 98.3 / 88.8 and "same name and state first" 100%.) What the tables say, honestly: no variant wins
everywhere. On the random set, which has no built-in favourite, the bare name with no bias is unchanged by every variant (53.3
to 54.5% first), because most of those places are the only one of their name or the most populous of it. The wins of the used
formula over population alone are the exact-name bonus (variant e alone: "first 6, bias" +7.0 points on the populous set, little
elsewhere) and the stronger bias term (together: "first 6, bias" +9.1 populous, +9.8 random, +14 most-linked; "-2, bias" +8.0 random);
the sitelink blend with the township penalty costs 3.6 points of "Name, no bias" on the populous set (which is population-ranked by
construction), gains 4.1 on the most-linked set, and is what fixes the hand cases above
(Washington, Franklin, Paris, Jackson, Lincoln, Salem, Greenville): they are not measurable by looking a place up by its own name.
The bias weight 2 (versus 1) restores what the blend lost near the bias ("Name +bias" 93.0 -> 96.4 populous, 65.2 -> 78.1
random) and costs 3.7 points of "a big city typed far from the bias is still first" (86.3% vs 90.0%, 300 of the most populous places
each with the bias another top-2000 place 300 km or more away); the six bias hand cases (Portland ME / OR, Springfield MA / IL, Chicago,
Columbus GA) are right with weight 2 and one is wrong with weight 1 under the new importance.
"Name, ST" right place first is 97.9% / 90.5% (populous / random); the misses are other places of the same name and state, and with
the county in their labels they no longer look like duplicates. A query that includes a house number never reads this blob: 27,023
house-number queries (with and without bias, ZIP or state) return identical features from the previous Worker code with no
places blob and from this code with the new blob.

Hand cases (top 3, no bias unless stated), before (population, tier) -> after (used):

- washington: DC, Washington IN (twp 138k), Washington OH (twp 63k) -> DC, Washington UT (32k), Washington IL (24k)
- new york: New York NY, New York MO (twp, 197), New York FL (cdp) -> New York NY, New York Mills MN, New York Mills NY
- chicago: Chicago IL, Chicago ND (twp, 42), Chicago Heights -> Chicago IL, Chicago Heights, Chicago Ridge
- springfield: MO, MA, IL -> IL, MA, MO (bias Boston: MA, IL, MO; bias Chicago: IL, MO, OH)
- portland: OR, ME, TX (bias Augusta: ME, OR, CT; bias Wichita: OR, ME, TX) unchanged
- kansas city: MO, KS, also with a bias at downtown Kansas City KS: unchanged (MO's 510k a few km away beats KS's 155k)
- hempstead: Hempstead NY (town 790k, and a second row for the village 58k) -> one Hempstead NY (the town and village are the same
  community now) then Hempstead TX
- main: Main PA (twp), Maine IL (twp 137k), Maine NY -> unchanged (Main PA is the only exact match)
- columbus, madison, aurora, minneap, beverly hills, manhattan: unchanged order. franklin: TN, NJ twp, IN twp -> TN, MA, OH.
  jackson: MS, TN, NJ twp -> MS, TN, Jacksonville FL. lincoln: NE, CA, IN twp -> NE, CA, IL. salem: OR, MA, NH -> OR, MA, VA.
  richmond: VA, CA, KY -> VA, CA, IN. arlington: TX, VA (cdp), MA (cdp) unchanged. greenville: NC, SC, TX -> SC, NC, TX.
  paris: OH twp, TX, TN -> TX, IL, KY. athens: GA, AL, OH -> GA, OH, AL. rome: GA, NY, OH twp -> GA, NY, WI. hollywood:
  FL, SC, MN twp -> FL, SC, AL. venice: FL, MI twp, OH twp -> FL, IL, NY. san jose: CA, PR, NM cdp -> CA, PR, IL.
  st paul: MN, MO, NE -> MN, NE, MO.
- brooklyn is not a Census place (it is a borough of New York City): the answer is Brooklyn OH, Brooklyn CT, Brooklyn IA.

Duplicate-looking results now: "glendale wi" -> `Glendale, WI` (the city, Milwaukee County) and `Glendale, Monroe County, WI` (the town of 655);
"springfield il" -> one Springfield, IL (the city and the township merged); "washington pa" -> `Washington, PA` (the city) and
`Washington, Franklin County, PA`, `Washington, Westmoreland County, PA`, ... (the townships); "franklin wi", "union nj", "lincoln ne"
likewise; "madison wi" and "jackson mi" return one place each.

Limitations. Sitelinks measure notability on Wikipedia, not size: they are tied to how many language editions a bot or
volunteer wrote about the place, and the median US place already has 24; below 20 the term is flat on purpose. A consolidated
city-county ("Honolulu", "Nashville", "Louisville", "Arlington VA" as a CDP, Butte MT, Milford CT) can still be joined to a stub
item with 1-4 sitelinks (the importance is then population alone, which for these is large). The county of a place is
approximate (above). A box is the bounding box of the Census polygon: an exclave or an annexed strip makes it much larger than the
place feels (Blue Ridge TX 56 times its land area, Alvin TX 41x, Houston 6,100 km2, Sitka / Wrangell / Juneau 15,000-22,000 km2
because the city-boroughs include water and forest) and the CB vintage (2025) is a year behind the Gazetteer (2026).

Properties of a place feature: `label` (`Springfield, IL`; `Glendale, Monroe County, WI` for the less important of two same-named
places in a state), `source: "census-places"`, `accuracy: "place"`, `name`, `state`, `kind`, `geoid`, `county` (omitted if unknown),
`population` (omitted if unknown), `wikidata` (the QID, omitted if none). The Feature has a standard GeoJSON `bbox` member
`[west, south, east, north]` (omitted if unknown; west > east for a box crossing the antimeridian). The point is the internal
point of the place. There is no `housenumber`, `street` or `postcode`.

Rebuild (needs `node`; no other packages; raw downloads, including the Wikidata responses, are kept in `data/places_raw/`, so a
second run does not fetch again; the first run makes about 160 Wikidata requests and 2 Census downloads and takes some minutes):

```sh
uv run --no-project python -I places/build_places.py          # -> data/places.agb (2.62 MB)
uv run --with=awscli aws s3 cp data/places.agb s3://<bucket>/places-v2.agb --endpoint-url https://<account id>.r2.cloudflarestorage.com
```

The key must match `PLACES_KEY` in `worker/wrangler.jsonc`; leave it unset to turn place lookup off. The blob is opened on the
first request without a house number; `X-Range-Reads` counts its block reads too.

### Reverse geocoding (fourth blob)

`GET /v1/reverse` returns the address nearest to a point from `data/reverse.agb` (2.56 GB, 143,587,846 addresses, 39,357 blocks,
407 KB gzipped index), built by `reverse/build_reverse_blob.py` from the same per-state parquet files as the forward blob, in one
pass for the whole US. It is the AGB1 container again, but ordered by space instead of by address key:

- Every row has a 48-bit Hilbert key of its (lon, lat) on a 2^24 x 2^24 grid over lon [-180, 180), lat [-90, 90) (cells of about
  2 m x 1 m), written as 12 hex digits. Rows are sorted by that key and cut into blocks of about 256 KB (before compression), never
  inside one key. The index `keys` are the first hkey of each block, so the block for a point is found by a binary search of the
  index on the point's own hkey. `reverse/hilbert.py` (build) and `hilbertKey()` in `worker/src/reverse.js` (query) compute the same key.
- A row is `hkey \t housenumber \t street \t city \t state \t zip \t lon \t lat \t src` (`src` 0 = OpenAddresses, 1 = NAD), with the
  house number always present in the forward blob's form (prefix + number + suffix, lowercase). There are no units: the forward
  blob has none either.
- Halo: each block also holds a copy of every address within R = 150 m of the block's region (the keys from its first key up to
  the next block's first key). Because of that, the one block whose region holds the query point contains every address within
  150 m of it, and one range read is always enough. The copies are 37,976,202 rows (26.4% on top of the 143.6 million; 13.06 GB raw
  including them). The blob is smaller than the forward one (2.56 GB against 3.84 GB), probably because the rows of a block are spatial
  neighbours (same street, city and ZIP) and the key text is shorter. `reverse/halo.py` explains the construction: the query's 2R box touches at most a few Hilbert cells, and every block overlapping one of them gets the copy.
- The container is unchanged (gzipped blocks, gzipped JSON index, 16-byte trailer, magic `AGB1`); the index JSON has an extra
  member `"spatial": {"curve": "hilbert", "bits": 24, "halo_m": 150}`. `worker/src/reverse.js` refuses a blob without it (so pointing
  `REVERSE_KEY` at the forward blob fails loudly); `worker/src/blob.js` ignores it. `national/agb.py` only gained `write_index()`, used by both builders.

Within the block the Worker scans every row (about 4,500 own rows plus halo rows; at most 9,857 in Philadelphia), measures the
distance to each with a flat-earth approximation (error far below a millimetre at 150 m), drops identical rows (halo copies, and
the same address at the same point), and returns the nearest `limit` that are within `radius`.

The guarantee: for a query point, every address within 150 m of it is in the block read, so the nearest address is exact whenever
it is within 150 m. Beyond 150 m the block may or may not contain the true nearest address, so the Worker never returns anything
farther than 150 m: the answer is an empty FeatureCollection. (`radius` cannot be raised above 150; a larger radius needs a larger `--halo-m` and a rebuild.) The grid does not
wrap at the antimeridian, so a query at lon just below +180 does not see addresses just above -180; that only matters in the far
Aleutians and was not tested.

Validation (`reverse/validate_reverse.mjs`, 24,000 points: 12,000 jittered addresses, 4,800 block edges, 3,600 rural points and
3,600 points in empty areas, against an exact KD-tree search over all 143.6 million addresses): 1.000 range reads per query, and
the nearest address, and the nearest three, are right for 18,436 of 18,436 queries whose nearest address is within 150 m (100%).
All 5,561 queries with nothing within 150 m returned an empty result. 1.9 ms of CPU per query in Node (including the gunzip and
the file read; the largest blocks, which are 121 KB gzipped / 608 KB raw, are in Philadelphia). Rebuild it with the command in
"Rebuilding and deploying", step 9 (it took 15.5 minutes with 23.1 GB peak RAM on a machine that was also swapping; the prototype run took 9.3 minutes).

### Administrative areas (fifth blob)

`/v1/reverse` also says which state, county, place and county subdivision contain the point, from `data/admin.agb` (18.3 MB, 602
blocks, 7.4 KB gzipped index), built by `admin/build_admin_blob.py` from the US Census Bureau's 2025 cartographic boundary files at
1:500,000 (`https://www2.census.gov/geo/tiger/GENZ2025/shp/cb_2025_us_{state,county,place,cousub}_500k.zip`; public domain; the
latest vintage that has all four). 72,280 areas: 56 states and territories, 3,235 counties and county equivalents, 32,629 places
(incorporated places and CDPs), 36,360 county subdivisions. The files are clipped to the shoreline, so the ocean and the Great Lakes are in
no area. The builder reads the zips with pyshp only (a download is data, never code), and takes its names from `places/build_places.py`
(`clean_place`, `clean_subdivision`), so `Minneapolis city` is `Minneapolis`, kind `city`, here and in the places blob.

- **County subdivision** is the Census term for the legal or statistical divisions of a county: functioning towns and townships (New
  England, NY, NJ, PA and the Midwest, FUNCSTAT `A` in the 2026 Gazetteer, which the builder reads for the flag), and statistical ones
  everywhere else (county census divisions, "CCD"s, census subareas in Alaska, barrios in Puerto Rico, districts). Both are in the
  blob; `functioning` tells them apart and only a functioning one can be the label. A subdivision the Gazetteer does not list
  (116 of 179 are taken as functioning because they are townships, towns, villages or boroughs, 110 of them Arkansas townships) is
  classified by its kind. A subdivision with `functioning: false` can still be a government that is consolidated with a place
  (Hartford, CT) or the part of a city that is its own place (Minneapolis): the place is then the label.
- **Tiling.** The world is a quadtree. A cell is split until the polygons clipped to it are about 100 KB (before gzip) or less, giving
  602 cells (depth 1 to 9, i.e. 180 to 0.7 degrees of longitude wide; 565 of them are 2.8, 1.4 or 0.7 degrees). A cell is one block of the same AGB1
  container as the others: for every area of every layer that touches the cell, its attributes and either its polygon clipped to the
  cell or "covers the whole cell". Cells with nothing in them are not written. So one range read answers a query for all four layers,
  and a point that falls between blocks (the open sea, Canada) needs none. The key of a point is its Morton (Z-order) cell index at
  depth 18; the index holds the first and the end key of each block, and the reader finds the block by binary search and checks the
  end. The format is documented in the docstring of the builder.
- **Encoding.** Coordinates are quantized to 1e-5 degrees (1.1 m) relative to the cell's corner and delta-coded as zigzag varints, with
  a bounding box per polygon so the reader skips most polygons without decoding them; rings are not repeated at the end, a ring is
  implicitly closed. A point is inside an area when it is in an odd number of its rings by even-odd ray casting, which handles holes and
  multipolygons. The index has an `admin` member (`format`, `scale`, `depth`, `ends`, `kinds`, `states`, `vintage`, `tolerance_deg`);
  `worker/src/admin.js` refuses a blob without it, and the reverse reader refuses this blob (it has no `spatial`).
- **Simplification.** Each layer is simplified once with `shapely.coverage_simplify` at 0.0003 degrees (33 m of latitude), which keeps
  the shared borders of neighbouring polygons identical (no gap, no overlap inside a layer). The 500k files are already generalized,
  so this only removes 6% of their 6.4 million vertices (5.9 million left): the worst error measured is 2.8 m. A tolerance of 0.001
  was tried on the same 24,000 points: the blob is 2.5 MB smaller (15.7 MB), 99.3% to 99.7% of all points are right instead of 99.8% to
  99.9%, and errors reach 53 m, so it was not used. Where two layers share a border (a county line and a place's edge) they are
  simplified separately and can differ by a few metres, as the Census files already do.
- **Accuracy**, `admin/validate_admin.py` with 24,000 points (6,000 addresses sampled from `data/national_index_v2`, 6,000 points
  0-60 m from the boundary of a random polygon of a random layer, 4,800 rural points over the lower 48, Alaska, Hawaii, Puerto Rico and
  the Pacific territories, 1,200 points exactly on tile edges, 6,000 over the sea, the lakes, Canada and Mexico), against exact
  point-in-polygon on the unsimplified shapefile polygons:

  | layer | addresses | rural | tile edges | outside the US | 0-60 m from a boundary | all | worst error |
  | --- | --- | --- | --- | --- | --- | --- | --- |
  | state | 100% | 100% | 100% | 100% | 99.73% (16 wrong) | 99.93% | 0.4 m |
  | county | 100% | 100% | 100% | 100% | 99.38% (37) | 99.85% | 0.6 m |
  | place | 100% | 100% | 100% | 100% | 99.57% (26) | 99.89% | 2.8 m |
  | county subdivision | 100% | 100% | 100% | 100% | 99.15% (51) | 99.79% | 0.6 m |

  Every disagreement is a boundary point (the "all" column is pulled down by the 25% of adversarial boundary points; away from a
  boundary the answer was right for all 18,000 other points in every layer) and is within 2.8 m of the true boundary, well inside
  the tolerance. One block read for 19,844 queries, none for the other 4,156 (no block there), never two. 0.33 ms of CPU per
  query in Node (0.23 ms wall, including the gunzip and the file read, no block cache; `blob.at()` with the label 0.33 ms).
  Blob 18,250,299 bytes, 602 blocks, gzipped blocks 26 KB median, 72 KB at p99, at most 76.5 KB (93 KB raw), the largest in the
  Fresno-Merced area (cell -120.94 36.56 -118.13 37.97). Build: `admin/build_admin_blob.py`, 22 seconds, 1.45 GB of RAM peak.
- **Limits.** The boundaries are the 2025 vintage at 1:500,000. A place incorporated, annexed or renamed since is not as the Census
  has it now (the places blob is built from the 2026 Gazetteer, one year newer, so a name found there can lack a polygon here),
  500k generalization puts a boundary tens of metres from the surveyed line, and a point within a few metres of a boundary can be
  on either side. The files are clipped to the shoreline, so a point on a pier, in tidal flats or at sea is in no area, and the big
  lakes are in none of the states that border them (Lake Michigan: `admin` is `{}`). In the 2025 files Connecticut has no counties,
  only its nine planning regions, which are returned as `county` (`Capitol Planning Region`, `05000US09110`); a consumer that
  still uses the old Connecticut county geoids (`05000US09003`) will not match them.

## API

`GET /v1/reverse?lat=<deg>&lon=<deg>[&limit=<1..10>][&radius=<metres>][&layers=address,admin]`

The nearest address points to a coordinate, and the administrative areas that contain it. Returns `application/geo+json`: a FeatureCollection of Point features, nearest first,
empty if nothing is within `radius`. `limit` defaults to 1 (max 10). `radius` is in metres, default 100, max 150 (see the guarantee
above). Each feature has the same properties as an address result of `/v1/geocode` (`label`, `source` `oa` or `nad`,
`accuracy: "point"`, `housenumber`, `street`, `city`, `state`, `postcode`, built by the same code) plus `distance`, the distance in
metres from the query point rounded to 0.1. A missing or out-of-range `lat`/`lon` (lat -90..90, lon -180..180), or a bad `limit`
or `radius`, is a 400 with an `error` field. If `REVERSE_KEY` is unset or the blob is not in R2 the response is a 503 with an
`error` field, and the rest of the Worker is not affected. Headers: `Server-Timing` (with `admin;dur=` when the admin lookup ran),
`X-Range-Reads` (the uncached block reads of both lookups: 0 to 2), CORS as for `/v1/geocode`; responses are cached for a day.

`layers` is a comma-separated subset of `address,admin` (default both, case-insensitive); anything else is a 400. `layers=admin`
skips the address read (and needs no `REVERSE_KEY`: the features are empty), `layers=address` skips the admin read and leaves out
the `admin` member. With both, the two lookups run in parallel.

The response also has a top-level `admin` member on the FeatureCollection (a foreign member; the features are unchanged), from
`data/admin.agb` (see "Administrative areas"), also where there is no address within 150 m:

```json
"admin": {
  "label": "Minneapolis, Hennepin County, MN",
  "state": {"name": "Minnesota", "abbr": "MN", "geoid": "04000US27"},
  "county": {"name": "Hennepin County", "geoid": "05000US27053"},
  "place": {"name": "Minneapolis", "kind": "city", "geoid": "16000US2743000"},
  "county_subdivision": {"name": "Minneapolis", "kind": "city", "geoid": "06000US2705343000", "functioning": false}
}
```

- `state`, `county`, `place` and `county_subdivision` are left out when the point is in none of that layer (no `place` in
  unincorporated land, no `county_subdivision` in a few places). Names are cleaned like the places blob's (`Minneapolis`, kind `city`;
  `Jackson`, kind `township`); counties and states keep their Census names (`Hennepin County`, `Orleans Parish`, `Anchorage Municipality`).
  `geoid` is the Census Reporter form, `04000US`, `05000US`, `16000US` and `06000US` plus the Census GEOID. `functioning` is true for a
  county subdivision that is a functioning government (the towns and townships of New England, NY, NJ, PA and the Midwest) and false
  for a statistical one (CCDs, census subareas, unorganized territory; also the "city" subdivisions of states where a city is a place
  too, such as Minneapolis).
- `label` is the most specific sensible display string: the place; else a functioning county subdivision (`Jackson Township`, a
  township is written with the word, a town, village or borough is not); then the county; then the state's abbreviation. The county
  is added to a place or subdivision label unless it only repeats the place's name (`San Francisco, CA`, `Richmond, VA`, `Anchorage,
  AK`, `New York, NY`) or the state's (`Washington, DC`); the county is always in the `county` member. No place and no functioning
  subdivision gives `Nye County, NV`; a state alone never appears when the point is in a county. Statistical subdivisions never
  make the label.
- `admin` is `{}` when the point is in no area (open ocean, the Great Lakes, Canada and Mexico: the boundaries are clipped to the
  shoreline). The member is absent when `admin` was not asked for, `ADMIN_KEY` is unset, or the blob is missing or unreadable: admin
  is best effort and never turns a 200 into an error (in that last case the response is `Cache-Control: no-store`, so it is not cached
  for a day; with `layers=admin` alone, which has nothing else to give, it is a 503).
- District of Columbia: the state, the county (`District of Columbia`, `05000US11001`) and the place (`Washington`, `16000US1150000`)
  all exist; the label is `Washington, DC`. Puerto Rico: the county is the municipio (`San Juan Municipio`, `05000US72127`), the place is a
  `comunidad` or `zona urbana`, the county subdivision a `barrio`; the label is `San Juan, PR`. American Samoa, Guam, the Northern
  Marianas and the Virgin Islands are in the blob the same way (islands, districts and villages as the Census defines them). Connecticut's
  counties are the Census's 2025 planning regions.

```sh
curl 'https://geocoder.mapki.com/v1/reverse?lat=44.9817&lon=-93.27&limit=2'
curl 'https://geocoder.mapki.com/v1/reverse?lat=44.9817&lon=-93.27&layers=admin'
```

`GET /v1/geocode?q=<text>[&lat=<deg>&lon=<deg>]`

Returns `application/geo+json`: a FeatureCollection of Point features. It is empty if nothing matched or if `q` is
shorter than 3 characters. Feature properties:

| property | meaning |
| --- | --- |
| `label` | display string, e.g. `300 Washington Ave N, Minneapolis, MN 55401`, or `Springfield, IL` for a place |
| `source` | `oa` (an OpenAddresses address point), `nad` (a point only the National Address Database has), `census-ranges` (interpolated from a Census TIGER address range), `census-places` (a Census place or county subdivision name: city, town, township, CDP; `kind` tells them apart) or `census-geocoder` (the Census Bureau's geocoder, the last fallback) |
| `accuracy` | `point` (a real address point, `source` is `oa` or `nad`), `interpolated` (`source` is `census-ranges`: a point on the street at the estimated position, typically within 50-200 m) or `place` (`source` is `census-places`: the internal point of a city, town, township or CDP, not an address). Not present for `census-geocoder`. Branch on this field |
| `bbox` (on the Feature, not in `properties`) | `[west, south, east, north]`, only for a `census-places` result whose Census boundary is known (west > east if it crosses the antimeridian) |
| `name`, `kind`, `geoid`, `county`, `population`, `wikidata` | only when `source` is `census-places`. `county` is the county name (it is also in the label of the less important of two same-named places in a state), `wikidata` the Wikidata QID. `name` is the name without Census suffixes, `kind` is `city`, `town`, `village`, `borough`, `township`, `municipality`, `plantation`, `cdp`, `comunidad` or `zona urbana`, `geoid` is the Census Reporter form (`16000US1772000` for a place, `06000US...` for a county subdivision), `population` the ACS 5-year estimate (absent if unknown). `state` is also set |
| `housenumber`, `street`, `city`, `state`, `postcode` | address parts; only when `source` is `oa`, `nad` or `census-ranges`. `housenumber`, `street` and `city` are in display form (below), `state` and `postcode` as stored. For `census-ranges`, `housenumber` is the number as typed and `street`/`city`/`postcode` come from the TIGER range (`city` and `postcode` can be empty) |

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
- TIGER interpolation (`source: census-ranges`) is tried only when the address index has no match for a query that has a house
  number and is not a partial street, and needs a state, ZIP, city or bias point (see above).
- The optional Census fallback (`CENSUS_FALLBACK=true`) is tried only when neither the index nor TIGER has a match for a
  query that has a house number and is not a partial street.
- Response headers: `Server-Timing: geocode;dur=<ms>, init;dur=<ms>, r2;dur=<ms>;desc="<n> reads", edge;dur=<ms>;desc="<n> hits"`
  (`r2`: time waiting on R2 and the number of R2 reads, opens and the model included; `edge`: time in Cache API lookups and
  the number of reads they answered without R2), `X-Range-Reads: <n>`, the number of block reads that really went to R2 (not
  opens, the model or edge hits), and, when a bias was used, `X-Bias: <lat>,<lon>;source=query` (from the URL) or `;source=auto`
  (Cloudflare location; the rounded values used for ranking).
- On an internal error the response is a FeatureCollection with an `error` field and status 502. CORS is limited to
  `ALLOWED_ORIGIN`.

`GET /` is the playground page: a search box with a map, where a map click either sets the bias point or (the other click
mode) runs `/v1/reverse` at that point with `limit=5&radius=150`. `GET /health` returns `{"ok":true}`.

### R2 reads and the edge cache

An R2 range read costs 200-400 ms; the Worker's own CPU is a few ms. So every R2 read goes through the colo's Cache API first
(`worker/src/edgecache.js`), and a blob is opened with one read instead of two.

- Opening a blob is one suffix read of the last 512 KiB (16 KiB for places, 64 KiB for admin), which holds the 16-byte trailer and the whole
  gzipped index in front of it. Index sizes today: addresses 467,487 bytes, ranges 230,154, places 404, admin 7,426; 512 KiB covers the
  largest with about 12% to spare, and a bigger index only costs a second read.
- Data blocks are cached for a year under a synthetic URL `https://r2-cache.invalid/<CACHE_EPOCH>/<r2 key>/<etag>/<offset>-<length>`,
  as the compressed bytes R2 stores (`application/octet-stream`, no Content-Encoding, explicit `Cache-Control`). The etag
  comes from the open's suffix read, so it costs nothing extra, and every later read of that blob uses it: an object overwritten
  in place has a new etag and so new keys, and the old entries are never asked for again. Block reads to R2 also send
  `onlyIf: {etagMatches}`; if the object changed since this isolate opened it, the request reopens the blob once and goes on.
- The open (trailer and index, which is where the etag comes from) and `model.bin` have no etag in their key, so they are cached
  for 5 minutes only. An object overwritten in place is therefore picked up within 5 minutes (sooner in an isolate that reads a
  block, see above), at the cost of one R2 read of each per colo per 5 minutes. To force it at once, bump `CACHE_EPOCH` in
  `worker/wrangler.jsonc` and deploy: bump it when overwriting an object in place, or any object whose key you keep. A new key
  (`places-v3.agb`) needs nothing.
- The Cache API is per colo and best effort. Any failure (no cache, a failed match or put, a short body) is a miss and the read
  goes to R2; puts run in `ctx.waitUntil` after the response.
- Only finished values are kept at module level (opened blobs, decoded blocks), never a pending promise; the per-request
  counters and `waitUntil` context travel in `AsyncLocalStorage` (flag `nodejs_als`), because opened blobs outlive the request
  that opened them.
- A new isolate opens, in parallel with the model and the address index, the one other index the query probably needs
  (places for a query without a digit, else ranges) and, after the response, the other one.

Expected R2 reads for one request (excluding the response cache; "cold colo" = the Cache API has none of it):

| scenario | before | after, cold colo | after, warm colo |
| --- | --- | --- | --- |
| address-index hit, new isolate | 4 (trailer, index, model, block) | 4 (suffix, model, block, and the ranges suffix opened in parallel; the places suffix follows after the response) | 0 |
| address-index hit, warm isolate, new block | 1 | 1 | 0 |
| address-index hit, block cached in the isolate | 0 | 0 | 0 |
| interpolated, new isolate | 7 | 5 (address suffix, ranges suffix, model, address block, ranges block) | 0 |
| interpolated, warm isolate | 2 | 2 | 0 |
| place name, new isolate | 6-7 | 4-5 (address suffix, places suffix, model, place block(s)) | 0 |
| place name, warm isolate | 1-2 | 1-2 | 0 |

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
   `places-v2.agb` as in step 6 (a blob whose row format changed gets a new key, so the running Worker keeps working).
9. Build and upload the reverse blob (optional; see "Reverse geocoding"; without it `/v1/reverse` answers 503). It reads the same
   `data/national_index_v2` as step 5, builds one blob for the whole US, needs about 23 GB of RAM and takes 10-15 minutes
   (2.56 GB output; `--states MN,WY` makes a small test blob; a `.stats.json` with the largest blocks is written next to it):
   ```sh
   uv run --no-project --with duckdb --with numpy --with pyarrow python -I reverse/build_reverse_blob.py --index data/national_index_v2 --out data/reverse.agb
   uv run --with=awscli aws s3 cp data/reverse.agb s3://<bucket>/reverse-v1.agb --endpoint-url https://<account id>.r2.cloudflarestorage.com
   ```
   Check a build before uploading it (about 15 GB of RAM for the exact search; prints the table quoted above):
   ```sh
   node reverse/validate_reverse.mjs --blob data/reverse.agb
   ```
10. Build and upload the administrative areas blob (optional; see "Administrative areas"; without it `/v1/reverse` answers addresses
   only). It downloads the four Census boundary files it does not find in `data/admin_raw` or `data/places_raw/cb2025` (about 80 MB),
   reads `2026_Gaz_cousubs_national.zip` from `data/places_raw` (step 8), and takes under a minute and 1.5 GB of RAM:
   ```sh
   uv run --no-project --with shapely --with pyshp --with numpy python -I admin/build_admin_blob.py   # -> data/admin.agb (18.3 MB)
   uv run --no-project --with shapely --with pyshp --with numpy --with duckdb python -I admin/validate_admin.py   # prints the table quoted above
   uv run --with=awscli aws s3 cp data/admin.agb s3://<bucket>/admin-v1.agb --endpoint-url https://<account id>.r2.cloudflarestorage.com
   ```
   The key must match `ADMIN_KEY` in `worker/wrangler.jsonc`. A new boundary vintage or a changed block format gets a new key
   (`admin-v2.agb`) and a changed `ADMIN_KEY`, so the running Worker keeps working until the deploy.
11. Deploy the Worker:
   ```sh
   cd worker && wrangler deploy
   ```

Worker settings are in `worker/wrangler.jsonc`: the R2 binding `INDEX`, and the vars `BLOB_KEY`, `RANGES_KEY`, `PLACES_KEY`,
`REVERSE_KEY`, `ADMIN_KEY`, `ALLOWED_ORIGIN`, `CENSUS_FALLBACK` and `CACHE_EPOCH` (bump it when overwriting an object in place, `model.bin` included, so the
colos' edge-cached copies are not used; see "R2 reads and the edge cache"). To publish a new blob without downtime, upload it under a new key and change `BLOB_KEY`
(or `RANGES_KEY`, `PLACES_KEY`, `REVERSE_KEY`, `ADMIN_KEY`). The response cache names (`addressgeocoder-geojson-v16`, `addressgeocoder-reverse-v2`
in `index.js`) are bumped when response shapes change, so a deploy does not serve day-old cached answers.

Local testing runs the geocoder against local blobs and a local `model.bin`, without the Worker runtime:

```sh
node worker/test/local.mjs "123 main st" [--lat 44.98 --lon -93.27] [--blob data/addresses.agb] [--model <path to model.bin>]
                           [--ranges data/ranges.agb | --no-ranges] [--places data/places.agb | --no-places] [--no-index]
node worker/test/local.mjs --batch queries.jsonl [--out results.jsonl]
node worker/test/local.mjs --reverse "44.9817,-93.27" [--reverse-blob data/reverse.agb] [--admin-blob data/admin.agb]
                           [--layers address,admin] [--radius 100] [--limit 3]
```

`--reverse` needs only the reverse and admin blobs (no model, no other blob) and prints the admin label and areas, then each address
with its distance. The admin blob defaults to `data/admin.agb` and is skipped if that file is missing; `--layers admin` needs no
reverse blob.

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
- `reverse/`: `build_reverse_blob.py` (with `hilbert.py` and `halo.py`) builds the reverse blob; `validate_reverse.mjs` with
  `make_validation_queries.py` checks it against exact ground truth. The Worker reads it with `worker/src/reverse.js`.
- `admin/`: `build_admin_blob.py` builds the administrative areas blob; `validate_admin.py` (with `validate_admin.mjs`) checks it
  against exact point-in-polygon. The Worker reads it with `worker/src/admin.js`.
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
