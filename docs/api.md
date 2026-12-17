# API reference

Base URL: `https://geocoder.mapki.com`. Both endpoints return `application/geo+json`.

| route | purpose |
| --- | --- |
| `GET /v1/geocode` | forward geocoding: addresses and place names |
| `GET /v1/reverse` | nearest addresses to a point, and the administrative areas that contain it |
| `GET /` | the playground page: a search box with a map. A map click either sets the bias point or (the other click mode) runs `/v1/reverse` at that point with `limit=5&radius=150` |
| `GET /health` | returns `{"ok":true}` |

CORS is limited to `ALLOWED_ORIGIN` (`worker/wrangler.jsonc`; the code allows any origin if it is unset). Responses of both endpoints are cached for a day
(`Cache-Control: public, max-age=86400`); see [architecture.md](architecture.md#response-caches).

## GET /v1/geocode

```text
GET /v1/geocode?q=<text>[&lat=<deg>&lon=<deg>]
```

Returns a FeatureCollection of Point features. It is empty if nothing matched or if `q` is shorter than 3 characters.

```sh
curl 'https://geocoder.mapki.com/v1/geocode?q=300+Washington+Ave+N+Minneapolis+MN'
```

```json
{"type":"FeatureCollection","features":[{"type":"Feature",
  "geometry":{"type":"Point","coordinates":[-93.272576,44.984964]},
  "properties":{"label":"300 Washington Ave N, Minneapolis, MN 55401","source":"oa","accuracy":"point",
    "housenumber":"300","street":"Washington Ave N","city":"Minneapolis","state":"MN","postcode":"55401"}}]}
```

### Parameters

| parameter | meaning |
| --- | --- |
| `q` | the query text (required) |
| `lat`, `lon` | optional bias point, decimal degrees. Both are required together |

There is no `state` parameter. A state, ZIP or city named inside `q` filters the results.

### Feature properties

| property | meaning |
| --- | --- |
| `label` | display string, e.g. `300 Washington Ave N, Minneapolis, MN 55401`, or `Springfield, IL` for a place |
| `source` | `oa` (an OpenAddresses address point), `nad` (a point only the National Address Database has), `census-ranges` (interpolated from a Census TIGER address range), `census-places` (a Census place or county subdivision name: city, town, township, CDP; `kind` tells them apart) or `census-geocoder` (the Census Bureau's geocoder, the last fallback) |
| `accuracy` | `point` (a real address point, `source` is `oa` or `nad`), `interpolated` (`source` is `census-ranges`: a point on the street at the estimated position, typically within 50-200 m) or `place` (`source` is `census-places`: the internal point of a city, town, township or CDP, not an address). Not present for `census-geocoder`. Branch on this field |
| `housenumber`, `street`, `city`, `state`, `postcode` | address parts; only when `source` is `oa`, `nad` or `census-ranges`. `housenumber`, `street` and `city` are in display form (below), `state` and `postcode` as stored. For `census-ranges`, `housenumber` is the number as typed and `street`/`city`/`postcode` come from the TIGER range (`city` and `postcode` can be empty) |

Census fallback features carry only `label` and `source`.

Interpolated points are on the street, 10 m toward the side, not on the building. They are estimates; check
`accuracy`.

#### Place results

For `source: "census-places"`:

| property | meaning |
| --- | --- |
| `label` | `Springfield, IL`; `Glendale, Monroe County, WI` for the less important of two same-named places in a state |
| `accuracy` | `place` |
| `name` | the name without Census suffixes |
| `state` | state code |
| `kind` | `city`, `town`, `village`, `borough`, `township`, `municipality`, `plantation`, `cdp`, `comunidad` or `zona urbana` |
| `geoid` | Census Reporter form (`16000US1772000` for a place, `06000US...` for a county subdivision) |
| `county` | county name (omitted if unknown) |
| `population` | ACS 5-year estimate (omitted if unknown) |
| `wikidata` | the Wikidata QID (omitted if none) |
| `bbox` | on the Feature, not in `properties`: standard GeoJSON member `[west, south, east, north]`, only when the Census boundary is known (west > east if it crosses the antimeridian) |

The point is the internal point of the place. There is no `housenumber`, `street` or `postcode`. How place rows are
built and ranked is in [places.md](places.md).

### Display form

Labels and fields are formatted by `worker/src/display.js` in USPS style:

- Title case (`McDonald`, `O'Brien`, `US 80`).
- Street types and directionals abbreviated (`Ave`, `St`, `N`; not for a street named by a letter: `E St`, `Ave H`).
- Ordinals added to bare numbered streets (`5 AVE` becomes `5th Ave`).
- House numbers as people write them (`350 a` is `350A`, `21900 12` is `21900 1/2`, `n20 w29504` is `N20 W29504`,
  `91 1082` is `91-1082`).
- Cities cleaned (`CITY OF OSHKOSH` is `Oshkosh`, `Twp` is `Township`; county names, state codes, digits and
  `Unincorporated` are dropped).
- Parts that are missing are left out.

A label pasted back into the search box finds the same address: the street keeps the same `normStreet` key as the
stored one. So an abbreviation the normalizer does not know (`Cv`, `Trce`, `Wy`) is not used, and a street with a
doubled word from the source (`E E Ashmore Ave Ave`) keeps it.

### Behavior

- Without a house number the query is a place name ([places.md](places.md)). A street-only query ("main st") returns
  nothing, by design. A query with a house number never reads the places blob.
- Prefix matching: `300 washington av` returns suggestions while the user is still typing. A half-typed city or ZIP
  (`300 washington ave n minn`, `... 554`) works too.
- TIGER interpolation (`source: census-ranges`) is tried only when the address index has no match for a query that
  has a house number and is not a partial street, and needs a state, ZIP, city or bias point
  ([interpolation.md](interpolation.md#when-it-runs)).
- The optional Census fallback (`CENSUS_FALLBACK=true`) is tried only when neither the index nor TIGER has a match for
  a query that has a house number and is not a partial street.
- The order of lookups is in [architecture.md](architecture.md#lookup-order).

### Bias point

- `lat` and `lon` are an optional bias point. If either is present and the pair is not finite numbers with lat in
  [-90, 90] and lon in [-180, 180], the response is 400 with an `error` field.
- Without them, US visitors get a bias from Cloudflare's approximate location (`request.cf.latitude` / `longitude`),
  rounded to the nearest 0.5 degree so nearby visitors share cache entries; other visitors get none.
- The bias only ranks results (nearest first, after the ZIP, city and state matches) and never filters them. See
  [architecture.md](architecture.md#ranking-and-the-bias-point).

## GET /v1/reverse

```text
GET /v1/reverse?lat=<deg>&lon=<deg>[&limit=<1..10>][&radius=<metres>][&layers=address,admin]
```

Returns the nearest address points to a coordinate, and the administrative areas that contain it. The response is a
FeatureCollection of Point features, nearest first, empty if nothing is within `radius`.

```sh
curl 'https://geocoder.mapki.com/v1/reverse?lat=44.9817&lon=-93.27&limit=2'
curl 'https://geocoder.mapki.com/v1/reverse?lat=44.9817&lon=-93.27&layers=admin'
```

### Parameters

| parameter | meaning |
| --- | --- |
| `lat`, `lon` | required; lat -90..90, lon -180..180 |
| `limit` | number of results, 1 to 10, default 1 |
| `radius` | metres, 0.1 to 150, default 100 (the guarantee in [reverse.md](reverse.md#the-guarantee)) |
| `layers` | comma-separated subset of `address,admin`, default both, case-insensitive; anything else is a 400 |

`layers=admin` skips the address read (and needs no `REVERSE_KEY`: the features are empty). `layers=address` skips the
admin read and leaves out the `admin` member. With both, the two lookups run in parallel.

### Feature properties

Each feature has the same properties as an address result of `/v1/geocode` (`label`, `source` `oa` or `nad`,
`accuracy: "point"`, `housenumber`, `street`, `city`, `state`, `postcode`, built by the same code) plus `distance`,
the distance in metres from the query point rounded to 0.1.

### The admin member

The FeatureCollection has a top-level `admin` member (a foreign member; the features are unchanged), from
`data/admin.agb` ([admin.md](admin.md)), also where there is no address within 150 m:

```json
"admin": {
  "label": "Minneapolis, Hennepin County, MN",
  "state": {"name": "Minnesota", "abbr": "MN", "geoid": "04000US27"},
  "county": {"name": "Hennepin County", "geoid": "05000US27053"},
  "place": {"name": "Minneapolis", "kind": "city", "geoid": "16000US2743000"},
  "county_subdivision": {"name": "Minneapolis", "kind": "city", "geoid": "06000US2705343000", "functioning": false}
}
```

- `state`, `county`, `place` and `county_subdivision` are left out when the point is in none of that layer (no `place`
  in unincorporated land, no `county_subdivision` in a few places).
- Names are cleaned like the places blob's (`Minneapolis`, kind `city`; `Jackson`, kind `township`). Counties and
  states keep their Census names (`Hennepin County`, `Orleans Parish`, `Anchorage Municipality`).
- `geoid` is the Census Reporter form: `04000US`, `05000US`, `16000US` and `06000US` plus the Census GEOID.
- `functioning` is true for a county subdivision that is a functioning government (the towns and townships of New
  England, NY, NJ, PA and the Midwest) and false for a statistical one (CCDs, census subareas, unorganized territory;
  also the "city" subdivisions of states where a city is a place too, such as Minneapolis).
- `admin` is `{}` when the point is in no area (open ocean, the Great Lakes, Canada and Mexico: the boundaries are
  clipped to the shoreline).
- The member is absent when `admin` was not asked for, `ADMIN_KEY` is unset, or the blob is missing or unreadable.
  Admin is best effort and never turns a 200 into an error. In that last case the response is
  `Cache-Control: no-store`, so it is not cached for a day. With `layers=admin` alone, which has nothing else to give,
  it is a 503.

### Admin label rules

`label` is the most specific sensible display string:

1. The place;
2. else a functioning county subdivision (`Jackson Township`: a township is written with the word, a town, village or
   borough is not);
3. then the county;
4. then the state's abbreviation.

- The county is added to a place or subdivision label unless it only repeats the place's name (`San Francisco, CA`,
  `Richmond, VA`, `Anchorage, AK`, `New York, NY`) or the state's (`Washington, DC`). The county is always in the
  `county` member.
- No place and no functioning subdivision gives `Nye County, NV`. A state alone never appears when the point is in a
  county.
- Statistical subdivisions never make the label.

Territories and special cases:

- District of Columbia: the state, the county (`District of Columbia`, `05000US11001`) and the place (`Washington`,
  `16000US1150000`) all exist; the label is `Washington, DC`.
- Puerto Rico: the county is the municipio (`San Juan Municipio`, `05000US72127`), the place is a `comunidad` or
  `zona urbana`, the county subdivision a `barrio`; the label is `San Juan, PR`.
- American Samoa, Guam, the Northern Marianas and the Virgin Islands are in the blob the same way (islands, districts
  and villages as the Census defines them).
- Connecticut's counties are the Census's 2025 planning regions.

## GET /v1/usage

Today's (UTC) R2 read and uncached request totals and the daily R2 read budget, as `application/json`, cached for 60 s:
`{"enabled","day","r2Reads","uncachedRequests","budget","overBudget","resetsAt"}`; `{"enabled":false,"budget":0}` when the
budget is off. See [limits.md](limits.md).

## Response headers

| header | meaning |
| --- | --- |
| `Server-Timing` | `geocode;dur=<ms>, init;dur=<ms>, r2;dur=<ms>;desc="<n> reads", edge;dur=<ms>;desc="<n> hits"`. `r2` is the time waiting on R2 and the number of R2 reads, opens and the model included. `edge` is the time in Cache API lookups and the number of reads they answered without R2. On `/v1/reverse` the first entry is `reverse`, and `admin;dur=` is added when the admin lookup ran |
| `X-Range-Reads` | the number of block reads that really went to R2 (not opens, the model or edge hits). For `/v1/geocode` it counts block reads of every blob it used; for `/v1/reverse`, the uncached block reads of both lookups (0 to 2) |
| `X-Bias` | when a bias was used (`/v1/geocode`): `<lat>,<lon>;source=query` (from the URL) or `;source=auto` (Cloudflare location). The values are the rounded ones used for ranking |
| `Cache-Control` | `public, max-age=86400`; `no-store` for a `/v1/reverse` response where the admin lookup failed |

## Errors

| status | when |
| --- | --- |
| 400 | a missing or out-of-range `lat`/`lon` (both endpoints), a bad `limit`, `radius` or `layers` (`/v1/reverse`). The body has an `error` field |
| 429 | the client IP sent too many uncached `/v1` requests (default 60 per 10 s). Has `Retry-After` and `Cache-Control: no-store`; the body has an `error` field. See [limits.md](limits.md) |
| 502 | an internal error on `/v1/geocode`. The body is a FeatureCollection with an `error` field |
| 503 | `/v1/reverse` when `REVERSE_KEY` is unset or the blob is not in R2 (the rest of the Worker is not affected), or `layers=admin` alone when the admin blob is unavailable; and any uncached `/v1/geocode` or `/v1/reverse` request once the daily R2 read budget is used up (with `Retry-After`, at most 3600 s; cached responses keep working, see [limits.md](limits.md)). The body has an `error` field |
