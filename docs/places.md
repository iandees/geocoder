# Place names (places blob)

A query with no house number is a place name: "Springfield, IL", "saint paul", a half-typed "minneap". It is answered
from a third blob, `data/places.agb` (2.62 MB, 45,388 places, 45,998 lines, 26 blocks, same container as the others,
[architecture.md](architecture.md#the-agb-container)). `places/build_places.py` builds it from US Census Bureau
public-domain data and Wikidata (CC0).

## Sources

- **Census Gazetteer.** The 2026 Gazetteer national files for places (incorporated places and CDPs) and county
  subdivisions
  (`https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2026_Gazetteer/2026_Gaz_place_national.zip` and
  `.../2026_Gaz_cousubs_national.zip`): name, FUNCSTAT, land area, internal point.
- **Population.** ACS 2024 5-year estimates, table B01003, column B01003_E001, from the table-based summary file
  `https://www2.census.gov/programs-surveys/acs/summary_file/2024/table-based-SF/data/5YRData/acsdt5y2024-b01003.dat`
  (all geographies in one file, joined on the Gazetteer's GEOIDFQ). The ACS API (`api.census.gov`) redirects every
  request to a "missing key" page, so it is not used. 59 of 45,388 places have no estimate; their population is left
  empty.
- **Wikidata**, for a sitelink count and a QID per place (`places/wikidata_fetch.py`). See
  [Wikidata join](#wikidata-join).
- **Census cartographic boundary files**, `https://www2.census.gov/geo/tiger/GENZ2025/shp/cb_2025_us_place_500k.zip`
  and `cb_2025_us_cousub_500k.zip` (the latest vintage that has both; GENZ2026 does not exist yet), for a bounding box
  per row. See [Bounding boxes](#bounding-boxes).

### Wikidata join

- Requests go one at a time with a generic User-Agent, with back-off on 429/5xx. Every response is cached in
  `data/places_raw/wikidata/`, so a rerun works offline.
- The join key is the GNIS Feature ID, which is the Gazetteer's `ANSICODE` and Wikidata's P590 (`wdt:P590`), 500 ids
  per SPARQL query (98 queries, a few minutes).
- Where a GNIS id has several items, the one whose instance-of is a settlement kind (city, town, township, CDP, ...)
  wins, and then the one with more sitelinks. A school or post office sharing the id loses.
- For a place, the FIPS 55-3 code (P774, `SS-PPPPP` = state FIPS and the GEOID's place part) is a second candidate and
  the item with more sitelinks wins. The GNIS id of a consolidated "(balance)" entity such as Indianapolis or Athens
  GA belongs to a 1-2 sitelink stub item in Wikidata, while the city's own item (165 sitelinks) carries the FIPS code
  (65 places changed item this way).
- An item claimed by two rows (24 items, mostly a CDP and the town around it) stays with the row whose name equals its
  label.
- Coverage: 98.6% of the 32,363 Gazetteer places, 99.7% of the 16,103 functioning county subdivisions, 99.8% of the
  2,000 most populous rows (by the GNIS id alone 97.6% / 99.7% / 99.3%); 98.9% of the final rows.
- Of 47,971 joins, 180 have an item label and a Census name that do not contain each other. All are spelling:
  diacritics, "St." / "Saint", renamed places such as Squaw Valley CDP = Yokuts Valley, "Fort Rucker" = Fort Novosel.
  30 random joins were checked by hand for name and state and all were right.
- If Wikidata cannot be reached and there is no cache, the build still succeeds, prints a warning, and leaves
  `wikidata` / `sitelinks` empty. The ranking then falls back to population and kind.

### Bounding boxes

- The builder reads each polygon record's own bounding box from the `.shp` (standard library only, no geometry). The
  join is the `.dbf` GEOID, the Gazetteer's form.
- The vintage is one year older than the Gazetteer, so a place created or renamed since has no box: 99.9% of the
  Gazetteer places (32,344 of 32,363) and 100.0% of the subdivisions match. 19 of the 45,388 final rows have an empty
  box (a few CDPs and towns, mostly NC, CA, CO).
- The shapefile is clipped to the shoreline.

## Rows

Every place, plus county subdivisions with FUNCSTAT A (the functioning towns and townships of New England, NY, NJ, PA,
the Midwest).

### Merging subdivisions into places

A subdivision with the same normalized name as a place of the same state is the same community, and only the place is
kept, when their internal points are within 15 km, or within 25 km and in the same county (3,077 of them).

- Of the 5,043 subdivisions that have a same-named place in the state, 2,312 are within 5 km and 734 more within 15
  km.
- The same-county share falls from 94% at 5-8 km and 75-86% at 8-15 km to 37% at 20-25 km and 3% at 40-60 km. The far
  ones are different towns: Glendale WI the city and the 655-person town 250 km away.
- At 15-25 km the pairs that share a county look like the same community (Crystal Falls, Conyngham, Minocqua) and the
  others do not (Hopewell, Harmony), which is why the longer cut needs the county.
- A merged row is the place (its name, kind, geoid, point and box) with the larger of the two populations (carried
  over for 2,239 places: "Islip CDP" 17k is now the 339k of "Islip town") and the item with more sitelinks of the
  two.
- One known mistake of the 25 km rule: "Green Bay town WI" (2,019 people, a different municipality 17 km out) is
  merged into Green Bay city.

### Names and kinds

Census suffixes are stripped from the name and kept as `kind`: `Springfield city` is Springfield, kind `city`;
`Scio township`; `Amherst Town city` (Massachusetts); `Nashville-Davidson metropolitan government (balance)` is
Nashville; `Urban Honolulu CDP` is Honolulu. Kinds: city, town, village, borough, township, municipality, plantation,
cdp, comunidad, zona urbana.

### Line format

A line is `key, name, state, kind, geoid, population, land_km2, lon, lat, wikidata, sitelinks, county, qualifier, west,
south, east, north`.

| field | meaning |
| --- | --- |
| `geoid` | Census Reporter form: `16000US<7-digit place GEOID>` for a place, `06000US<10-digit>` for a county subdivision |
| `wikidata`, `sitelinks` | the QID and its sitelink count (both empty when there is no item) |
| `county` | the county of the row (Wikidata's name for the county FIPS, P882; a Connecticut row says "... Planning Region"); see below |
| `qualifier` | empty, except for the places of a state that share a normalized name with a more important one, which carry their county in the label ("Glendale, Monroe County, WI"; when two of them are in the same county the kind goes first, "Rutland, village, LaSalle County, IL") |
| `west, south, east, north` | bounding box with 5 decimals, empty when unknown; a box that crosses the antimeridian is stored with west > east (GeoJSON; the reader handles it, and the builder prints the rows), and none of the 45,388 does |

How `county` is found:

- For a subdivision it is in its GEOID.
- A place has none in the Gazetteer, so it is the county of the nearest county subdivision's internal point in the
  state (the repo has no county polygons).
- Checked against the same-named subdivision, whose county is exact, it agrees for 99.7% of the 2,312 pairs within 5
  km and 94% at 5-8 km.
- 11.3% of places are flagged unsure at build time (the nearest subdivision of another county is less than 1.5 times
  as far). These are the ones next to a county line, and a place that spans counties gets the county of its internal
  point's neighbourhood.
- 32 rows have no county name (their code is not among Wikidata's P882 items).

A place is written under every distinct key among `normCity(name)` ("st paul"), `normCityPlain(name)` (as spelled)
and the plain key with st / ft / mt spelled out ("saint paul": the Gazetteer spells it "St. Paul", and the half-typed
"sain" should find it). Lines are sorted by key and, within a key, by importance (below) descending.

### Same name in one state

Before the merge, 2,621 (name, state) groups held more than one place (7,412 rows). Now 1,956 groups (5,982 rows)
do: 1,357 pairs and 599 of three or more, nearly all genuinely different places (townships in different counties, a
city and a distant town). The most important of a group keeps the plain label, the others carry the county, so no two
rows share a label (checked: 0 shared labels). Both a city and a same-named township are returned when they are
different places, and one when they are the same community. The query can name the county ("glendale monroe county
wi").

## Lookup

`worker/src/places.js`, used when the parser finds no house number and the places blob is configured (`PLACES_KEY`).
It does not use the address parser's output beyond that test.

1. A trailing ZIP is ignored. Any other digit means it is not a place query (street names have digits).
2. A trailing state, as a code or a name, with or without a comma ("Springfield, IL", "springfield illinois",
   "portland or", "new york new york"; the longest state suffix is taken), is split off and filters the results. The
   whole text is always tried as a name too (so "Kansas City", "Oregon City", "New York", "Washington" work, and
   "West Virginia", which reads as a state alone, finds nothing). A trailing "USA" is ignored.
3. Street guard: if the last word is a street type (`st`, `ave`, `blvd`, `ct`, `way`, `loop`, ... about 40 words),
   only a place with exactly that name is returned, so "main st" or "university ave" do not return a town.
4. Both spellings of the typed name (`normCity`, folding Saint/Fort/Mount, and as typed) are looked up as key prefixes
   (one or two reads of the same one or two blocks), merged and de-duplicated by geoid.
5. Ranking, highest score first, at most 8 results (formula below).
6. The query may name the county after the name and before the state ("glendale monroe county wi", also "parish"):
   the name is then looked up with that county as a filter.

### Ranking

```text
score = importance + 5 * [name equals the typed name] - 2 * ln(1 + km / 50)
importance = ln(1 + population) + 2 * ln(max(sitelinks, 20) / 20) - kind penalty
```

- `km` is the distance to the bias point (the term is 0 without a bias).
- `sitelinks` is the Wikidata item's sitelink count. A missing item or fewer than 20 counts as 20, so a place without
  an item, or with a stub item, is not punished; only notable places gain.
- The kind penalty is 3 for a township and 0.5 for a CDP, comunidad or zona urbana.
- The exact-name bonus 5 is a factor of about 150 in importance.

Why: with population alone and a hard "exact name first" tier, "washington" listed Washington DC, then townships in
Indiana (138k) and Ohio (63k); "chicago" listed Chicago ND (a township of 42 people) before Chicago Heights; "new
york" a 197-person township second; "paris" Paris OH (a township) before Paris TX; "franklin" two townships before
Franklin MA and OH. Wikidata sitelinks (the number of language editions and sister projects with a page on the item;
median 24 for a US place, 138 for Springfield IL, 280 for Chicago) separate a town people know from a township of the
same name, which population cannot (townships are large and have no town centre). An exact-name bonus lets a far more
important longer name beat an obscure exact one.

## Measurements

Each place is looked up by its own name (right place first / in the top 5, %), on three sets of 2,000 rows of the
blob: the most populous, a random draw of the rest, and the most-linked on Wikidata. The first set rewards population
by how it is built and the third rewards sitelinks, so neither can settle which signal is right; the random set is the
fair one.

Columns: "Name, ST" is "Springfield, IL"; "+bias" puts the bias point 0.2 degrees (22 km) from the place; "first 6" is
the first 6 letters, "-2" the name without its last 2 letters.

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

These runs are on the rows of the new blob, merged and carried over, so "a." is not the previous release. Against the
previous blob and code, "Name, ST" was 98.3 / 88.8 and "same name and state first" 100%.

What the tables say: no variant wins everywhere.

- On the random set, which has no built-in favourite, the bare name with no bias is unchanged by every variant (53.3
  to 54.5% first), because most of those places are the only one of their name or the most populous of it.
- The wins of the used formula over population alone are the exact-name bonus (variant e alone: "first 6, bias" +7.0
  points on the populous set, little elsewhere) and the stronger bias term (together: "first 6, bias" +9.1 populous,
  +9.8 random, +14 most-linked; "-2, bias" +8.0 random).
- The sitelink blend with the township penalty costs 3.6 points of "Name, no bias" on the populous set (which is
  population-ranked by construction) and gains 4.1 on the most-linked set. It is what fixes the hand cases below
  (Washington, Franklin, Paris, Jackson, Lincoln, Salem, Greenville), which are not measurable by looking a place up
  by its own name.
- The bias weight 2 (versus 1) restores what the blend lost near the bias ("Name +bias" 93.0 -> 96.4 populous, 65.2
  -> 78.1 random). It costs 3.7 points of "a big city typed far from the bias is still first" (86.3% vs 90.0%, 300 of
  the most populous places each with the bias another top-2000 place 300 km or more away). The six bias hand cases
  (Portland ME / OR, Springfield MA / IL, Chicago, Columbus GA) are right with weight 2, and one is wrong with
  weight 1 under the new importance.
- "Name, ST" right place first is 97.9% / 90.5% (populous / random). The misses are other places of the same name and
  state, and with the county in their labels they no longer look like duplicates.
- A query that includes a house number never reads this blob: 27,023 house-number queries (with and without bias, ZIP
  or state) return identical features from the previous Worker code with no places blob and from this code with the
  new blob.

### Hand cases

Top 3, no bias unless stated; before (population, exact-name tier) -> after (used).

- washington: DC, Washington IN (twp 138k), Washington OH (twp 63k) -> DC, Washington UT (32k), Washington IL (24k)
- new york: New York NY, New York MO (twp, 197), New York FL (cdp) -> New York NY, New York Mills MN, New York Mills NY
- chicago: Chicago IL, Chicago ND (twp, 42), Chicago Heights -> Chicago IL, Chicago Heights, Chicago Ridge
- springfield: MO, MA, IL -> IL, MA, MO (bias Boston: MA, IL, MO; bias Chicago: IL, MO, OH)
- portland: OR, ME, TX (bias Augusta: ME, OR, CT; bias Wichita: OR, ME, TX) unchanged
- kansas city: MO, KS, also with a bias at downtown Kansas City KS: unchanged (MO's 510k a few km away beats KS's 155k)
- hempstead: Hempstead NY (town 790k, and a second row for the village 58k) -> one Hempstead NY (the town and village
  are the same community now) then Hempstead TX
- main: Main PA (twp), Maine IL (twp 137k), Maine NY -> unchanged (Main PA is the only exact match)
- columbus, madison, aurora, minneap, beverly hills, manhattan: unchanged order
- franklin: TN, NJ twp, IN twp -> TN, MA, OH
- jackson: MS, TN, NJ twp -> MS, TN, Jacksonville FL
- lincoln: NE, CA, IN twp -> NE, CA, IL
- salem: OR, MA, NH -> OR, MA, VA
- richmond: VA, CA, KY -> VA, CA, IN
- arlington: TX, VA (cdp), MA (cdp) unchanged
- greenville: NC, SC, TX -> SC, NC, TX
- paris: OH twp, TX, TN -> TX, IL, KY
- athens: GA, AL, OH -> GA, OH, AL
- rome: GA, NY, OH twp -> GA, NY, WI
- hollywood: FL, SC, MN twp -> FL, SC, AL
- venice: FL, MI twp, OH twp -> FL, IL, NY
- san jose: CA, PR, NM cdp -> CA, PR, IL
- st paul: MN, MO, NE -> MN, NE, MO
- brooklyn is not a Census place (it is a borough of New York City): the answer is Brooklyn OH, Brooklyn CT, Brooklyn
  IA.

Results that look like duplicates:

- "glendale wi" -> `Glendale, WI` (the city, Milwaukee County) and `Glendale, Monroe County, WI` (the town of 655).
- "springfield il" -> one Springfield, IL (the city and the township merged).
- "washington pa" -> `Washington, PA` (the city) and `Washington, Franklin County, PA`, `Washington, Westmoreland
  County, PA`, ... (the townships).
- "franklin wi", "union nj", "lincoln ne" likewise.
- "madison wi" and "jackson mi" return one place each.

## Limitations

- Sitelinks measure notability on Wikipedia, not size: they are tied to how many language editions a bot or
  volunteer wrote about the place, and the median US place already has 24. Below 20 the term is flat on purpose.
- A consolidated city-county ("Honolulu", "Nashville", "Louisville", "Arlington VA" as a CDP, Butte MT, Milford CT)
  can still be joined to a stub item with 1-4 sitelinks. The importance is then population alone, which for these is
  large.
- The county of a place is approximate (see [Line format](#line-format)).
- A box is the bounding box of the Census polygon: an exclave or an annexed strip makes it much larger than the place
  feels (Blue Ridge TX 56 times its land area, Alvin TX 41x, Houston 6,100 km2, Sitka / Wrangell / Juneau 15,000-22,000
  km2 because the city-boroughs include water and forest), and the CB vintage (2025) is a year behind the Gazetteer
  (2026).

More in [limitations.md](limitations.md#place-names).

## Result properties

See [api.md](api.md#place-results).

## Rebuild

Needs `node`; no other packages. Raw downloads, including the Wikidata responses, are kept in `data/places_raw/`, so a
second run does not fetch again. The first run makes about 160 Wikidata requests and 2 Census downloads and takes some
minutes.

```sh
uv run --no-project python -I places/build_places.py          # -> data/places.agb (2.62 MB)
uv run --with=awscli aws s3 cp data/places.agb s3://<bucket>/places-v2.agb --endpoint-url https://<account id>.r2.cloudflarestorage.com
```

The key must match `PLACES_KEY` in `worker/wrangler.jsonc`; leave it unset to turn place lookup off. The blob is opened
on the first request without a house number; `X-Range-Reads` counts its block reads too. See also step 8 of
[building.md](building.md#rebuild-and-deploy).
