# TIGER/Line address-range interpolation (fallback points)

Synthetic address points from the Census TIGER/Line `ADDRFEAT` address ranges, kept only where OpenAddresses (OA)
and, optionally, NAD have no better data. Output is the same shape as `data/us_by_state`, plus `source='tiger_interp'`,
`approximate=true` and `tlid` (traces a point back to its TIGER edge).

Everything lives in `tiger/`. Nothing outside it is touched. OA is read from `data/us_by_state_v2` (see `common.py: OA_DIR`).

## Run

```sh
R() { uv run --with duckdb --with numpy python -I "$@"; }     # -I = isolated mode (files read are untrusted)
R tiger/download.py    --states MN,OK            # ~160 files, 107 MB; 'ALL' for every state; restartable, 4 workers
R tiger/interpolate.py --states MN,OK            # edges + points -> <work>/synth/<ST>.parquet (unmasked)
R tiger/mask.py        --states MN,OK            # coverage mask -> data/tiger_interp/state=<ST>/part-0.parquet
R tiger/validate.py    --state MN [--mask-eval] [--tags a,b]   # accuracy + mask comparison, held-out tiles
```

Work dir default `/private/tmp/claude-501/s/048195673843/scratchpad/tiger_work` (override `--work` or `$TIGER_WORK`):
`raw/<year>/<ST>/` downloads, `db/<ST>.duckdb` edges, `synth/` unmasked points. Delete `raw/` after loading.
Year defaults to 2026 (latest with ADDRFEAT; 3227 counties, 2025 also exists). MN: 87 counties, OK: 77. Runtime for MN
(77M points): interpolate ~45 s, mask ~10 s, on a 14-core Mac.

## Optional NAD input (not wired to real NAD data yet)

`mask.py --nad 'path/*.parquet'` adds extra "real" points. Required columns `lon`, `lat` (DOUBLE). Optional:
`street` (VARCHAR, full street string, enables same-street duplicate matching), `number`, `postcode` (VARCHAR),
`state` (2 letters; if present only rows for the processed state are used). Without `street`/`number`/`postcode`, NAD
still suppresses by proximity (the edge test needs only lon/lat), it just cannot do the exact-duplicate drop.
NAD zip is Deflate64 (needs `zipfile-deflate64` via uv). Likely mapping from the NAD text columns (untested, written from
memory of the NAD schema): `Longitude -> lon`, `Latitude -> lat`, `Add_Number -> number`, `Zip_Code -> postcode`,
`State -> state`, street = concat of `StN_PreDir, StN_PreTyp, StreetName, StN_PosTyp, StN_PosDir`. Convert it once to parquet
with DuckDB and pass the glob. Plug-in point in code: `mask.py: build_real()`.

## Interpolation design (`interpolate.py`)

* Fields actually present in the 2026 ADDRFEAT shapefiles differ slightly from the brief: `ARIDL/ARIDR` (not `ARID`) and
  `LINEARID`, `ROAD_MTFCC`, `PLUS4L/R`, `LFROMTYP/LTOTYP/RFROMTYP/RTOTYP`, `OFFSETL/OFFSETR`. CRS is NAD83 (EPSG:4269), lon/lat.
* One point per house number per side, using `LFROMHN/LTOHN` + `PARITYL` for the left, `RFROMHN/RTOHN` + `PARITYR` for the
  right. "Left/right" are relative to the digitised direction of the line, from-number at the line start.
* Parity: `E` -> even numbers only, `O` -> odd only, `B` -> every number; the first number is the first one >= min(from,to)
  with the right parity (so nonstandard ranges such as even parity with odd endpoints still work). If parity is missing
  or other, it is inferred from the endpoints (none occurred in MN/OK). Equal endpoints -> one point at the middle.
  Reversed ranges (from > to; 37% of sides) run along the line backwards.
* Position along the line: `centered` (default) puts k points at (i+0.5)/k of the edge; `ends` puts first/last number at the
  edge ends. Centered is slightly better (median 51.4 vs 52.0 m).
* Offset: perpendicular to the local line direction, toward the left or right side, `--offset` metres (default 12).
  All geometry is done in a local equirectangular frame (x scaled by cos(lat)).
* Skipped: non-numeric house numbers (PO boxes like `B0X1498`, hyphenated/Queens-style `562-6401`, anything not
  `^[0-9]{1,9}$`; 557 side ranges in MN, 1641 in OK), number 0, zero-length or single-vertex geometry, and any side whose
  range implies more than `--max-per-side` (500) points (8,086 MN and 3,022 OK sides: those are mostly bogus wide rural
  ranges; raise the cap if you want them, at a size cost).
* `street`: TIGER `FULLNAME` with token-level expansion (`W 109th St` -> `West 109th Street`, leading `St` -> `Saint`,
  `Ave/Rd/Dr/Ln/...` -> long forms; `common.py: expand_street`). Route names stay as TIGER writes them (`State Rte 5`,
  `Co Rd 10`). OA style is itself inconsistent (`42 ST S`, `Main Avenue West`, uppercase), so the real comparison key is the
  repo's normaliser (below), not the display string.
* `city`: ranges have none. Priority: (1) the most common OA city for the point's ZIP (needs >=10 OA points, >=50% share,
  and the edge must be within ~0.6 deg of the median OA position of that ZIP, because OA has bad ZIPs, e.g. OK 73439 on
  Oklahoma City rows), (2) the TIGER PLACE polygon containing the edge midpoint, (3) empty. Measured on MN held-out
  addresses (case-insensitive equality with OA city): zip then place 83.9%, zip only 80.0%, place only 63.8%,
  place then zip 77.6%. Postal city beats the municipal polygon because OA/users use mailing cities. City stays empty for
  33% of OK output and 17% of MN output (rural, no OA in the ZIP, outside any place); rely on postcode there.
  Needs OA for the state (the zip table is learned from it); with no OA, only PLACE is used.
* Reused from `normalize.py`: `norm_street` (directional/suffix/`saint`/`state`/`united states` mapping and tokenising).
  Added in `interpolate.py: match_key`: strip ordinal suffixes (42nd -> 42) and sort tokens, so `S 42nd St`, `42 ST S` and
  `South 42nd Street` compare equal. `norm_city`/`shard_for` not used. `normalize.py` itself is unmodified.

## Coverage mask (`mask.py`) and the decision

Real = OA (+ NAD if given). Methods compared on MN with OA hidden in a random 30% of 0.1-degree tiles (about 8 km squares):
`holdout` (all OA in those tiles removed = no data) and `sparse` (only 10% of OA kept there = thin data). Metrics:
`recall` = share of hidden OA addresses that still have a surviving synthetic point with the same street key + number + ZIP
(ceiling with no mask is 0.740 in both, because 26% of OA addresses have no synthetic twin: street name mismatch, number
outside TIGER ranges, capped ranges); `surv/real` = surviving synthetic points in the intact tiles per real OA address there
(unmasked = 24.7; this is mostly phantom numbers, see below); `dup` = share of those survivors that exactly equal a real
address (street key, number, ZIP). Full tables: `validate.py --mask-eval` (72 configs).

| method | holdout recall | sparse recall | surv/real | dup |
|---|---|---|---|---|
| none | 0.740 | 0.740 | 24.7 | - |
| (a) edge, any real point within 50 m | 0.716 | **0.233** | 6.3 | 0.33% |
| (b) edge, same street name within 50 m | 0.719 | 0.288 | 9.7 | 0.27% |
| (a) + >= 2 real per 100 m of edge | 0.730 | 0.589 | 16.3 | 0.7% |
| **(a) + >= 5 real per 100 m of edge (chosen)** | 0.735 | **0.702** | 18.4 | 0.95% |
| (a) + >= 10 per 100 m | 0.738 | 0.728 | 21.0 | 1.5% |
| (a) radius 25 m, >= 1 | 0.728 | n/a | 11.6 | 1.4% |
| (c) grid 100 m cell, >= 1 real | 0.734 | 0.442 | 13.9 | 0.5% |
| (c) grid 250 m cell, >= 1 real | 0.716 | 0.186 | 9.1 | 0.29% |

Findings:

* Plain "any real point near the edge" (a) never leaves a hole where data is absent, but one stray OA point on a block
  hides the whole block: with 10% density it keeps only 23% of the recoverable addresses. (b) is only slightly better
  and depends on OA street names being usable, so it was not chosen. Coarse grids (c) are worse at both ends.
* Requiring a real-point density (per 100 m of edge) keeps both failure modes in check: 99% of recoverable addresses in
  empty areas and 95% in thin areas (vs the 0.740 ceiling), with dup rate under 1%. The knee is at ~5/100 m (2 -> 5 gains 11 points of sparse recall for 2 extra
  survivors per real; 5 -> 10 gains 3 points for 2.6 more).
* Chosen defaults: `--method edge --radius 50 --min-count 1 --min-per-100m 5`, not name-matched, plus the exact-duplicate
  drop (street key + number + ZIP). Candidate for you to change: `--min-per-100m 0` gives much smaller output but leaves holes
  in thin-data areas (that is a size vs coverage call, see below).

## Accuracy (MN, OA hidden in 30% of tiles, no mask, default parameters)

855,367 real addresses in held-out tiles; for each, the nearest synthetic point with the same street key, number and ZIP.

| metric | value |
|---|---|
| match rate (a synthetic twin exists) | 78.7% |
| median error | 51 m |
| p75 | 95 m |
| p90 | 191 m |
| p99 | 723 m |
| > 100 m / > 500 m | 23.3% / 2.0% |

Offset sensitivity (median m): 0 m 56.3, 12 m 51.4, 20 m 49.5, 30 m 48.8. The side offset matters little (OA points are
parcel centroids, typically 20-40 m off the centre line); error is dominated by along-street position (ranges are wider
than the real house count, so interpolated numbers drift) and by edges on which the range does not match reality.
Default 12 m kept as requested; 20-30 m is slightly better against OA parcel points but would be worse against true
rooftop points, which I could not test. Caveats: errors are measured against OA points, themselves imprecise;
"same street+number+ZIP" matching hides the 21% (or so) that failed to match, which is probably the harder cases, so the
percentiles are optimistic for those. I did not investigate the causes of the 2% of errors over 500 m.

## Output sizes (default parameters)

| state | synthetic generated | after mask (written) | real points used |
|---|---|---|---|
| MN | 76,846,690 | 56,925,577 | 3,055,471 (OA v2) |
| OK | 44,975,514 | 35,603,425 | 1,046,736 (OA v2) |

OK with `--min-per-100m 0`: 29,043,584; with 2: 33,395,985.

Important: the volume is dominated by phantom numbers, not by missing addresses. TIGER ranges are theoretical (e.g. 100-198 on a
140 m block = 50 numbers, ~5 real houses; rural 1-999 ranges on empty roads). MN unmasked has ~25 synthetic points per real OA
address; OK 43 per OA address (partly thin OA). If the index size matters, consider a minimum-spacing rule or limiting synthetic
points to edges within some distance of any building/OA point; neither is implemented. Output files: ~1.2 GB parquet for the two states.

## Not done / not verified

* No NAD data was available, so the NAD input path is untested (OA-only runs).
* Only MN and OK were run; other states untested (AK/HI/PR and territories use the same code but `PLACE`/FIPS were not tried).
* OK mask results were not validated against ground truth (OA there is itself the thin data); only MN was validated.
* Mask and accuracy numbers come from OA as ground truth, so they inherit OA's errors and its missing coverage.
