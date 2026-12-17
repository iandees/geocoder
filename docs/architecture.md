# Architecture

There is no database server. Each dataset is one static file (a blob) in Cloudflare R2, and a Cloudflare Worker
(`worker/`) answers each request with one or a few R2 range reads.

## Blobs

| blob | R2 key (`wrangler.jsonc` var) | holds | size | details |
| --- | --- | --- | --- | --- |
| addresses | `addresses-v1.agb` (`BLOB_KEY`) | 143.6M address points, sorted by lookup key | 3.84 GB | [addresses.md](addresses.md) |
| ranges | `ranges-v1.agb` (`RANGES_KEY`) | 37.1M TIGER address ranges for interpolation | 1.71 GB | [interpolation.md](interpolation.md) |
| places | `places-v2.agb` (`PLACES_KEY`) | 45,388 US place names | 2.62 MB | [places.md](places.md) |
| reverse | `reverse-v1.agb` (`REVERSE_KEY`) | the same addresses, sorted by Hilbert key, with a halo | 2.56 GB | [reverse.md](reverse.md) |
| admin | `admin-v1.agb` (`ADMIN_KEY`) | state, county, place and county subdivision polygons | 18.3 MB | [admin.md](admin.md) |

The same bucket also holds `model.bin`, the parser model from openaddresses/extracter.

## The AGB container

All five blobs use one container, called AGB1. The format is documented in the docstring of
`national/build_blob.py`; `national/agb.py` is shared by the builders.

- The data is a sequence of lines, grouped into blocks of about 256 KB (before compression). Each block is gzipped
  separately.
- After the blocks comes a gzipped JSON index: the first key of every block and the byte offsets.
- The file ends with a 16-byte trailer: index offset, index length, magic `AGB1`.
- A reader fetches the trailer and index once, binary-searches the in-memory index for the one block that can hold a
  key, fetches that block with one R2 range read, and scans it.
- The reverse blob adds a `spatial` member to the index JSON, and the admin blob adds an `admin` member. Each reader
  refuses a blob without its member, so pointing a key at the wrong blob fails loudly. `worker/src/blob.js` (the
  address, ranges and places reader) ignores both.

## Request flow

At request time the Worker:

1. Loads the block index once per isolate.
2. Parses the query with the openaddresses/extracter address parser, compiled to WebAssembly (`model.bin` is read
   from R2).
3. Builds the lookup key, finds the block, reads it, and scans it.

Decoded blocks are cached in memory per isolate, the compressed bytes of every R2 read are cached in the colo's Cache
API (see [R2 reads and the edge cache](#r2-reads-and-the-edge-cache)), and responses are cached for a day.

## Normalization

There is one normalizer, `worker/src/normalize.js`. The Worker uses it per request and the build uses it through
`national/normalize_cli.mjs`, so keys written at build time match keys computed at query time.

City comparison (`normCity`) treats "City of X", "Town of X", "Village of X", "Borough of X", "Township of X",
"X Twp", "X Township" and "X (T)" as X, because sources spell the same place all of these ways. A trailing "City" is
kept ("Kansas City"). `normCity` is applied to the stored city and the typed one at request time, so no rebuild is
needed.

## Lookup order

`worker/src/geocoder.js`:

1. Exact key, restricted to the state, ZIP and city named in the query. Up to 5 results. The ZIP and city may still
   be being typed: a row passes if its ZIP starts with the typed digits or its city starts with the typed city.
2. Otherwise, rows whose key starts with the typed key (prefix matching, for type-ahead and for streets spelled
   longer than typed). Up to 8 results.
3. Otherwise the same lookup again with the query read differently, for the cases where the parser split it in the
   wrong place:
   - a two-letter region as the last word of the street;
   - a lone direction taken as the city ("183 W 1530 N");
   - the last one or two street words as the start of the city ("4019 Bentley Pearland");
   - a short word after the street as the start of a street type or direction ("308 Briarlake Co", "4066 Mercy LA").
     This reading only keeps rows with a street word that starts with that fragment.
4. Otherwise, if the ranges blob is configured, TIGER interpolation: an estimated point on the street. See
   [interpolation.md](interpolation.md).
5. Otherwise, if enabled, the Census geocoder (`CENSUS_FALLBACK`).

A query with no house number skips all of this and goes to the place lookup ([places.md](places.md)), if the places
blob is configured.

Steps 1 to 3 are exactly the lookup of the address blob alone, so a query the address index can answer, even by
prefix, is answered as before and the ranges blob is not read. (The first design tried interpolation before the
prefix suggestions; on the 3,000-address truncation sets that replaced 243 right suggestions with a wrong
interpolated point, so it was reversed.)

### House number forms

The house number is read as a number plus an optional prefix and suffix, shaped like the blob's housenumber field:
`W6128`, `350B` / `350 B` / `350-B`, `4400-4498`, `21900 1/2` (stored as suffix `12`) and the Wisconsin grid form
`N20 W29504` (prefix `n`, suffix `w29504`). The key uses the number only. The parser often splits the grid form
(`N61` + street `W` + `28160`, or `W293 S` + street `2663 ...`); `joinGridNumber` in `geocoder.js` puts it back
together.

## Ranking and the bias point

Rows are ranked by a score:

| component | points |
| --- | --- |
| ZIP exact | 8 |
| typed ZIP prefix | 4 |
| city exact | 4 |
| typed city prefix | 2 |
| named-state match | 2 |
| house number: row's prefix and suffix are what was typed | 1 |
| house number: plain number when something was typed | 0.5 |
| house number: row has a prefix or suffix that was not typed | 0 |

Ties go by distance from the bias point if there is one (nearest first, squared equirectangular distance), then by
blob order. The bias never removes a row. A state, ZIP or city named inside the query does filter. The bias point
comes from the `lat` and `lon` parameters or from the visitor's location; see [api.md](api.md#bias-point).

## R2 reads and the edge cache

An R2 range read costs 200-400 ms; the Worker's own CPU is a few ms. So every R2 read goes through the colo's Cache
API first (`worker/src/edgecache.js`), and a blob is opened with one read instead of two.

- Opening a blob is one suffix read of the last 512 KiB (16 KiB for places, 64 KiB for admin), which holds the
  16-byte trailer and the whole gzipped index in front of it. Index sizes today: addresses 467,487 bytes, ranges
  230,154, places 404, admin 7,426. 512 KiB covers the largest with about 12% to spare, and a bigger index only costs
  a second read.
- Data blocks are cached for a year under a synthetic URL
  `https://r2-cache.invalid/<CACHE_EPOCH>/<r2 key>/<etag>/<offset>-<length>`, as the compressed bytes R2 stores
  (`application/octet-stream`, no Content-Encoding, explicit `Cache-Control`).
  - The etag comes from the open's suffix read, so it costs nothing extra, and every later read of that blob uses
    it. An object overwritten in place has a new etag and so new keys, and the old entries are never asked for
    again.
  - Block reads to R2 also send `onlyIf: {etagMatches}`. If the object changed since this isolate opened it, the
    request reopens the blob once and goes on.
- The open (trailer and index, which is where the etag comes from) and `model.bin` have no etag in their key, so
  they are cached for 5 minutes only. An object overwritten in place is therefore picked up within 5 minutes (sooner
  in an isolate that reads a block, see above), at the cost of one R2 read of each per colo per 5 minutes.
  - To force it at once, bump `CACHE_EPOCH` in `worker/wrangler.jsonc` and deploy. Bump it when overwriting an object
    in place, or any object whose key you keep.
  - A new key (`places-v3.agb`) needs nothing.
- The Cache API is per colo and best effort. Any failure (no cache, a failed match or put, a short body) is a miss
  and the read goes to R2. Puts run in `ctx.waitUntil` after the response.
- A new isolate opens, in parallel with the model and the address index, the one other index the query probably
  needs (places for a query without a digit, else ranges) and, after the response, the other one.

### Workers cross-request promise rule

Only finished values are kept at module level (opened blobs, decoded blocks), never a pending promise: a promise
created in one request cannot be awaited from another. The per-request counters and the `waitUntil` context travel in
`AsyncLocalStorage` (compatibility flag `nodejs_als`), because opened blobs outlive the request that opened them.

### Expected R2 reads for one request

Excluding the response cache. "Cold colo" means the Cache API has none of it.

| scenario | before | after, cold colo | after, warm colo |
| --- | --- | --- | --- |
| address-index hit, new isolate | 4 (trailer, index, model, block) | 4 (suffix, model, block, and the ranges suffix opened in parallel; the places suffix follows after the response) | 0 |
| address-index hit, warm isolate, new block | 1 | 1 | 0 |
| address-index hit, block cached in the isolate | 0 | 0 | 0 |
| interpolated, new isolate | 7 | 5 (address suffix, ranges suffix, model, address block, ranges block) | 0 |
| interpolated, warm isolate | 2 | 2 | 0 |
| place name, new isolate | 6-7 | 4-5 (address suffix, places suffix, model, place block(s)) | 0 |
| place name, warm isolate | 1-2 | 1-2 | 0 |

## Response caches

Responses are cached for a day (`Cache-Control: public, max-age=86400`) in the Cache API under the names
`addressgeocoder-geojson-v16` (`/v1/geocode`) and `addressgeocoder-reverse-v2` (`/v1/reverse`), both in
`worker/src/index.js`. The names are bumped when response shapes change, so a deploy does not serve day-old cached
answers.
