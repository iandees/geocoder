# Known limitations

## Address index

- Identical addresses in different towns are told apart only by the state, ZIP or city in the query, or ranked by
  distance from the bias point (`lat`/`lon`, or the visitor's approximate location). With no bias the order among
  them is arbitrary but stable.
- About 91,000 groups of the same address 0.5-2 km apart are kept as separate points.
- Some rows have no city.
- A source city that holds a state and ZIP without a comma ("BEACH ND 58621") is shown as is when the row has no ZIP.
- The address text "Unit 2730" and similar sometimes sits in the stored street.
- The Census fallback can return a different directional than the one asked for.
- Labels do not abbreviate a street type the normalizer does not know (`Cove`, `Trace`, `Extension`, `Wy`, `Lp`), and
  keep a doubled word from the source, because a pasted label has to normalize to the stored key. Fixing these needs
  a change to `normStreet` and a rebuild of the blob.

## Query parsing

- The parser sometimes folds part of a city into the street. The Worker retries a miss with the last one or two
  street words moved to the city, which recovers most of these, at the cost of up to a few extra range reads on a
  miss.
- The parser model in use is `tok-v12` (autocomplete-oriented). It reads a short fragment after the street as part of
  the street ("308 Briarlake Co"), tags a short number after the street as a ZIP ("10200 Belle Rive Blvd 4904"), and
  often splits the Wisconsin grid number. These are handled in `geocoder.js` where cheap (lookup step 3 in
  [architecture.md](architecture.md#lookup-order) and `joinGridNumber`), but a misread query can still return nothing
  or suggestions for a different street type.
- Street-only queries are not supported. They return nothing, or a place if one has exactly that name: "broadway"
  returns the small towns called Broadway. A half-typed street word with no street type ("universi") returns places
  that start with it.

## TIGER interpolation

Details and measurements are in [interpolation.md](interpolation.md#accuracy).

- Measured with the address index switched off, 100 real addresses per state, 5,001 queries per form:
  - Full address (street, city, state, ZIP): 78% get an interpolated point; of those the median error is 46 m, 81%
    are within 100 m, 98% within 500 m, and 0.1% are in the wrong place (5 km or more off).
  - With only a ZIP, or only a city and state, the same: 77% / 75% answered, median 46 m.
  - With a city but no state, 1% of answers are in another town of that name.
  - With no place at all but a bias point 15-25 km from the address: 86% get a point, median 57 m, but 14% are in the
    wrong place (the street name exists elsewhere nearer to the bias, or only elsewhere), so a bias is a weak
    substitute for a place.
  - 22% of full addresses get nothing. Of those, 59% have no range under that street's key at all in the hundred
    block (the street is not in TIGER under that normalized name, or the county is one of the 8 missing), 18% have
    the key only in other states, 7% have the street but the number is outside every range or has the wrong parity,
    and 15% have a matching range whose ZIP or city contradicts the query.
- Puerto Rico is essentially not covered, because its TIGER street names differ from the address sources' (the
  full-address test found no match for the single PR address it sampled).
- The 8 counties missing from the ranges blob (GA 13143, ID 16053, IN 18061, 18079 and 18143, KS 20203, MI 26001 and
  PR 72151) have no interpolation.
- Interpolated points are on the street, 10 m toward the side, not on the building. Results are estimates; check
  `accuracy`.

## Place names

Details are in [places.md](places.md).

- A county subdivision with a large population (Illinois, Indiana and Ohio townships hold whole suburbs: Maine
  township IL 137k, Washington township IN 138k) outranks smaller cities of the same name.
- Several subdivisions of one state can share a label ("Washington, PA" is dozens of townships; use `geoid` to tell
  them apart). The places of a state that share a normalized name with a more important one carry their county in the
  label; the county is not otherwise in the data for a place beyond the approximation described in
  [places.md](places.md#line-format).
- A subdivision that duplicates a place is dropped and takes the place's smaller population.
- Only a trailing state is read, and only whole (`il`, `illinois`; not `ill`).
- "St. Louis" is also found as "saint louis", but a first word typed half ("sain lou") finds nothing.
- Names are the Census names: no "Twin Cities", no neighborhoods, no counties.
- 59 places have no population estimate, and the ACS 2024 population is paired with the 2026 Gazetteer, so a place
  created in between has none.
- With at most 8 results, a common name ("Washington", "Franklin", 100+ places) is not fully listed.
- Sitelinks, county and bounding box approximations: see [places.md](places.md#limitations).

## Reverse and administrative areas

- Reverse geocoding never returns an address farther than 150 m, and `radius` cannot be raised above 150
  ([reverse.md](reverse.md#the-guarantee)).
- The reverse grid does not wrap at the antimeridian (far Aleutians; not tested).
- Admin boundaries are the 2025 vintage at 1:500,000, clipped to the shoreline; a point within a few metres of a
  boundary can be on either side, and Connecticut has planning regions instead of counties
  ([admin.md](admin.md#limits)).
