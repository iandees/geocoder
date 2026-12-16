# Geocoder prototype (Minnesota)

Sharded address index built from OpenAddresses data, queried with the `openaddresses/extracter` parser.
Not wired into censusreporter; `censusreporter` still uses the Census geocoder via `/geocode/`.

- `normalize.py`: street/city normalization shared by build and query (directionals, USPS suffixes).
- `build_index.py`: CSV -> `index/shard=<2 chars of normalized street>/data_0.parquet`, sorted by street, number.
- `geocoder.py`: `geocode(q)` exact lookup, `suggest(q)` typeahead. Each call reads one shard file.
- `evaluate.py`: compares against the Census geocoder on sampled addresses.

## Reproduce
```sh
# data: us/mn/statewide source -> https://data.openaddresses.io/cache/uploads/iandees/2025-04-11-vrni2/Snapshot20250401.gdb.zip
unzip Snapshot20250401.gdb.zip
ogr2ogr -f CSV mn.csv Snapshot20250401.gdb SSAP -lco GEOMETRY=AS_XY
# parser: git clone openaddresses/extracter; uv run maturin develop --release --uv -m rust/Cargo.toml
# model:  curl -LO https://openaddresses.github.io/extracter/model.bin
uv pip install duckdb
python build_index.py mn.csv index
INDEX_DIR=index PARSER_MODEL=model.bin python evaluate.py 200
```

## Worker (Hono + R2)
`worker/` serves `GET /v1/geocode?q=<text>` -> a GeoJSON `FeatureCollection` of Point features (`application/geo+json`).
`properties` has `label` and `source` (`"index"` | `"census"`); index matches also have `housenumber` (string), `street`,
`city`, `state`, `postcode`. `GET /health` is unversioned. It parses with the extracter wasm build, reads 1-4 small
gzipped JSON shards from R2, ranks, and falls back to the Census geocoder when the index has nothing for a full address.

```sh
python build_shards.py index shards 15000      # -> shards/manifest.json + shards/s/<key>.json.gz (~18 MB, ~970 objects for MN)
# R2 holds: manifest.json, model.bin (the extracter model), s/<key>.json.gz
wrangler r2 bulk put addressgeocoder-index --filename r2-upload.json [--local]   # [{"key","file"}, ...]
cd worker && npm install && npx wrangler dev --local     # local R2 sim; needs compatibility_date <= the local runtime's
python parity.py http://localhost:8799 300     # Worker vs Python prototype (needs INDEX_DIR, PARSER_MODEL)
```
The wasm is built from the extracter repo: `web/build.sh --wasm-only`, then copy `bindings/js/addressparser.{mjs,wasm}` to `worker/src/`.
