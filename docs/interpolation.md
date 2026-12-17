# TIGER interpolation (ranges blob)

When the address index has no match for a query with a house number, the Worker estimates a point on the street from
Census TIGER/Line address ranges. The result has `source: "census-ranges"` and `accuracy: "interpolated"`.

The offline tooling in `tiger/` that generates synthetic points as parquet (with its coverage mask and
accuracy experiments) is documented in [tiger/README.md](../tiger/README.md). This page covers the blob the Worker
reads.

## The blob

`data/ranges.agb` is a second blob in the same container format
([architecture.md](architecture.md#the-agb-container)): 59.1M lines for 37.1M TIGER/Line `ADDRFEAT` street-side
ranges, 1.71 GB (index 230,154 bytes).

- A line is `key, from_n, to_n, parity, side, street, city, state, zip, geom`.
- The key is `"<hundred block> <normalized street>"` (`1200 main st`), and a range is written under every hundred
  block it overlaps.
- `geom` is an encoded polyline.

The blob is built by `tiger/download.py`, `tiger/build_ranges.py` and `tiger/build_ranges_blob.py`; see
[building.md](building.md#rebuild-and-deploy) step 7. It needs the address index from step 4 to give each range a city
by ZIP. The current file lacks 8 counties that Census refused to serve: GA 13143, ID 16053, IN 18061, 18079 and 18143,
KS 20203, MI 26001 and PR 72151.

## Lookup

The Worker looks up `rangeKey(number, street)` (`worker/src/ranges.js`) and keeps the rows whose range contains the
number with the right parity. It places the point at the matching fraction of the line, 10 m toward the row's side
(`OFFSET_M` in `ranges.js`).

- Rows are filtered and ranked with the same rules as address rows (state, ZIP, city;
  [architecture.md](architecture.md#ranking-and-the-bias-point)).
- A range with no city (7% of rows) passes a query that names a city only when its ZIP matches.
- Points that fall within 40 m of a better one in the same city and ZIP (left and right sides, overlapping ranges)
  are merged.
- Up to 5 results.
- A street whose name displays as nothing (`N/a`, a placeholder in Puerto Rico) is dropped.
- The house number forms are the same as for the address index
  ([architecture.md](architecture.md#house-number-forms)).

## When it runs

- Only when the address index has no match for a query that has a house number and is not a partial street.
- If the query names no state, ZIP or city and there is no bias point, nothing is interpolated: a street such as
  "Main St" exists in thousands of towns and any pick would be arbitrary. (The index step still returns what it has.)
- With only a bias point, a street is interpolated only within 100 km of it. Even so, about 9% of those answers are a
  same-named street in the wrong town.
- The ranges blob is opened on the first request that needs it. `RANGES_KEY` in `wrangler.jsonc` selects it; leave it
  unset to turn interpolation off. `X-Range-Reads` counts block reads of both blobs.

## Accuracy

Measured with the address index switched off, 100 real addresses per state, 5,001 queries per form.

| query form | answered | median error | other |
| --- | --- | --- | --- |
| full address (street, city, state, ZIP) | 78% | 46 m | 81% within 100 m, 98% within 500 m, 0.1% in the wrong place (5 km or more off) |
| ZIP only | 77% | 46 m | |
| city and state only | 75% | 46 m | |
| city, no state | | | 1% of answers are in another town of that name |
| no place, bias point 15-25 km from the address | 86% | 57 m | 14% in the wrong place (the street name exists elsewhere nearer to the bias, or only elsewhere) |

A bias is a weak substitute for a place.

22% of full addresses get nothing. Of those:

- 59% have no range under that street's key at all in the hundred block (the street is not in TIGER under that
  normalized name, or the county is one of the 8 missing);
- 18% have the key only in other states;
- 7% have the street but the number is outside every range or has the wrong parity;
- 15% have a matching range whose ZIP or city contradicts the query.

Puerto Rico is essentially not covered: its TIGER street names differ from the address sources' (the full-address
test found no match for the single PR address it sampled). See also [limitations.md](limitations.md).
