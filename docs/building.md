# Building, testing and deploying

## Rebuild and deploy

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
   The bucket is `addressgeocoder-index`, and the key must match `BLOB_KEY` in `worker/wrangler.jsonc`. The same
   bucket must also hold `model.bin`, the parser model from openaddresses/extracter. Locally `model/model.bin` is
   `tok-v12` (the autocomplete model) and `model/model-general.bin` is the model it replaced; both load with the same
   wasm.
7. Build and upload the TIGER ranges blob (optional; without it the Worker works as before; see
   [interpolation.md](interpolation.md)). It needs the address index from step 4 (`data/national_index_v2`, used to
   give each range a city by ZIP):
   ```sh
   uv run python -I tiger/download.py --states ALL                    # ADDRFEAT county zips + state PLACE zips -> data/tiger_raw
   uv run --no-project --with duckdb --with pyarrow python -I tiger/build_ranges.py --states US   # -> data/tiger_ranges/state=XX/data.parquet
   uv run --no-project --with duckdb python -I tiger/build_ranges_blob.py                          # -> data/ranges.agb (1.71 GB)
   uv run --with=awscli aws s3 cp data/ranges.agb s3://<bucket>/ranges-v1.agb --endpoint-url https://<account id>.r2.cloudflarestorage.com
   ```
   The key must match `RANGES_KEY` in `worker/wrangler.jsonc`. The current file lacks 8 counties that Census refused
   to serve: GA 13143, ID 16053, IN 18061, 18079 and 18143, KS 20203, MI 26001 and PR 72151. See
   [tiger/README.md](../tiger/README.md).
8. Build and upload the places blob (optional; see [places.md](places.md)): `places/build_places.py`, then copy
   `data/places.agb` to R2 as `places-v2.agb` as in step 6 (a blob whose row format changed gets a new key, so the
   running Worker keeps working).
9. Build and upload the reverse blob (optional; see [reverse.md](reverse.md); without it `/v1/reverse` answers 503).
   It reads the same `data/national_index_v2` as step 5, builds one blob for the whole US, needs about 23 GB of RAM
   and takes 10-15 minutes (2.56 GB output; `--states MN,WY` makes a small test blob; a `.stats.json` with the
   largest blocks is written next to it):
   ```sh
   uv run --no-project --with duckdb --with numpy --with pyarrow python -I reverse/build_reverse_blob.py --index data/national_index_v2 --out data/reverse.agb
   uv run --with=awscli aws s3 cp data/reverse.agb s3://<bucket>/reverse-v1.agb --endpoint-url https://<account id>.r2.cloudflarestorage.com
   ```
   Check a build before uploading it (about 15 GB of RAM for the exact search; prints the table quoted in
   [reverse.md](reverse.md#validation)):
   ```sh
   node reverse/validate_reverse.mjs --blob data/reverse.agb
   ```
10. Build and upload the administrative areas blob (optional; see [admin.md](admin.md); without it `/v1/reverse`
    answers addresses only). It downloads the four Census boundary files it does not find in `data/admin_raw` or
    `data/places_raw/cb2025` (about 80 MB), reads `2026_Gaz_cousubs_national.zip` from `data/places_raw` (step 8), and
    takes under a minute and 1.5 GB of RAM:
    ```sh
    uv run --no-project --with shapely --with pyshp --with numpy python -I admin/build_admin_blob.py   # -> data/admin.agb (18.3 MB)
    uv run --no-project --with shapely --with pyshp --with numpy --with duckdb python -I admin/validate_admin.py   # prints the table quoted in admin.md
    uv run --with=awscli aws s3 cp data/admin.agb s3://<bucket>/admin-v1.agb --endpoint-url https://<account id>.r2.cloudflarestorage.com
    ```
    The key must match `ADMIN_KEY` in `worker/wrangler.jsonc`. A new boundary vintage or a changed block format gets
    a new key (`admin-v2.agb`) and a changed `ADMIN_KEY`, so the running Worker keeps working until the deploy.
11. Deploy the Worker:
    ```sh
    cd worker && wrangler deploy
    ```

## Worker settings

Settings are in `worker/wrangler.jsonc`: the R2 binding `INDEX`, and these vars:

| var | meaning |
| --- | --- |
| `BLOB_KEY`, `RANGES_KEY`, `PLACES_KEY`, `REVERSE_KEY`, `ADMIN_KEY` | R2 keys of the five blobs (`addresses-v1.agb`, `ranges-v1.agb`, `places-v2.agb`, `reverse-v1.agb`, `admin-v1.agb`) |
| `ALLOWED_ORIGIN` | the CORS origin (`https://censusreporter.org`) |
| `DAILY_R2_READ_BUDGET` | the global daily R2 read budget; `"0"` or unset disables it. The per-client rate limit is in `ratelimits`, not a var. See [limits.md](limits.md) |
| `CENSUS_FALLBACK` | `true` enables the Census geocoder fallback |
| `CACHE_EPOCH` | part of the edge-cache key of every R2 read. Bump it when overwriting an object in place (`model.bin` included) so the colos' edge-cached copies are not used; see [architecture.md](architecture.md#r2-reads-and-the-edge-cache) |

To publish a new blob without downtime, upload it under a new key and change `BLOB_KEY` (or `RANGES_KEY`,
`PLACES_KEY`, `REVERSE_KEY`, `ADMIN_KEY`).

The response cache names (`addressgeocoder-geojson-v16`, `addressgeocoder-reverse-v2` in `worker/src/index.js`) are
bumped when response shapes change, so a deploy does not serve day-old cached answers.

## Local testing

`worker/test/local.mjs` runs the geocoder against local blobs and a local `model.bin`, without the Worker runtime:

```sh
node worker/test/local.mjs "123 main st" [--lat 44.98 --lon -93.27] [--blob data/addresses.agb] [--model <path to model.bin>]
                           [--ranges data/ranges.agb | --no-ranges] [--places data/places.agb | --no-places] [--no-index]
node worker/test/local.mjs --batch queries.jsonl [--out results.jsonl]
node worker/test/local.mjs --reverse "44.9817,-93.27" [--reverse-blob data/reverse.agb] [--admin-blob data/admin.agb]
                           [--layers address,admin] [--radius 100] [--limit 3]
```

- `data/ranges.agb` and `data/places.agb` are used by default when they exist (a place result also prints its kind,
  geoid and population).
- `--no-index` replaces the address blob with an empty one, so the TIGER path can be tried on addresses the index
  would answer.
- With `--lat`/`--lon` each result is printed with its distance from the bias point; each result also shows
  `source/accuracy`.
- Batch mode reads one `{"q","lon","lat","bias_lat","bias_lon"}` object per line (`lon`/`lat` are the expected
  answer, the bias fields are optional) and reports the hit rate (top result within 0.0005 degrees), empty results and
  average range reads.
- `--reverse` needs only the reverse and admin blobs (no model, no other blob) and prints the admin label and areas,
  then each address with its distance. The admin blob defaults to `data/admin.agb` and is skipped if that file is
  missing; `--layers admin` needs no reverse blob.

## Legacy prototype scripts

The root-level scripts `build_index.py`, `build_shards.py`, `geocoder.py`, `evaluate.py`, `parity.py` and
`normalize.py` are the original Minnesota-only prototype (about 1,000 gzipped JSON shards). They are not part of the
current pipeline. `tiger/` still imports `normalize.py`, so leave that file in place.
