// Place-name geocoding: "Springfield, IL", "saint paul", "minneap". Used when the query has no house number.
// The data is the places blob (places/build_places.py): one line per place and normalized name, sorted by key, read with the
// same blob reader as the address blob (blob.js). One lookup is one or two prefix reads of the same few blocks.
//
// Reading the query. A trailing ZIP is ignored. A query with another digit is not a place query (a street such as "5th Ave"
// has digits). A trailing state, as a code or a full name ("IL", "illinois", "new york", "district of columbia"), with or
// without a comma, is split off and filters the results; the whole text is always tried as a name too, because it may be one
// ("Kansas City", "Oregon City", "New York", "Washington"). Both readings are looked up, merged by geoid and ranked together.
// "West Virginia" reads as a state alone, so it finds nothing (a state is not a place).
//
// Street guard. If the last word is a street type ("main st", "university ave", "oak ct"), only a place with exactly that name
// is returned ("Sun Valley" is not affected, "valley" is not in the list), so a street typed without a number does not turn
// into whichever town shares a name with it.
//
// Ranking. Candidates are the places whose key starts with the typed name, under both spellings (normCity, which folds
// Saint/Fort/Mount to st/ft/mt, and normCityPlain, as spelled). Then, highest first,
//   score = importance + 5 * [name is exactly the typed name] - 2 * ln(1 + km / 50)
//   importance = ln(1 + population) + 2 * ln(max(sitelinks, 20) / 20) - kind penalty
// km is the distance to the bias point (the term is 0 without a bias); sitelinks is the Wikidata item's sitelink count (CC0, the
// `sitelinks` column; none or fewer than 20 counts as 20, so a missing or stub item costs nothing); the kind penalty is 3 for a
// township and 0.5 for a CDP / comunidad / zona urbana. A log distance term (not 1/d) keeps big cities reachable from anywhere.
// Why (full tables in the README, "Place names"; each place looked up by its own name over 2,000 most populous, 2,000 random
// and 2,000 most-linked places, right place first, against population alone with an exact-name tier, same rows):
//  - Exact name as a bonus of 5 (a factor of 150 in importance) instead of a hard tier: with a tier "Chicago" ND (a township of
//    42 people) came before Chicago Heights (27k) and "new york" listed a 197-person township second; now neither. Alone it
//    gains "first 6 letters, with bias" +7 points on the populous set and +0.5 on the random one.
//  - The bias weight 2 (was 1): the sitelink term spreads importance, and with weight 1 a place 22 km from the bias lost to a
//    more-linked namesake farther away ("name with bias" 98.8 -> 93.0 on the populous set); with 2 it is 96.4 (random: 72.3 -> 78.1).
//  - Sitelinks and the township penalty are for what population gets wrong: Washington IN (a township, 138k) listed before
//    Washington UT / IL, Paris OH township before Paris TX, Franklin NJ / IN townships before Franklin MA / OH. On the population-
//    defined set they cost 3.6 points of "name only, no bias" (87.1 -> 83.5; population wins that set by construction); on the
//    most-linked set they gain 4.1 (79.0 -> 83.1); on the random set they change nothing (53.5 -> 53.5).
// Springfield with a bias in Massachusetts is still Springfield MA (155k, 100 km) before MO (169k, 2,000 km); Portland ME (68k)
// beats Portland OR when the bias is in Maine and OR wins when it is in Kansas.
import { normCity, normCityPlain } from './normalize.js';
import { toStateCode } from './states.js';

const PLACE_LIMIT = 8;
const PLACE_BLOCKS = 6;
const PLACE_ROWS = 4000;
const BIAS_KM = 50;
const BIAS_WEIGHT = 2;
const EXACT_BONUS = 5;
const SITELINK_WEIGHT = 2;
const SITELINK_FLOOR = 20;
const KIND_PENALTY = { township: 3, cdp: 0.5, comunidad: 0.5, 'zona urbana': 0.5 };

/** The ranking importance of a place row (the same formula places/build_places.py sorts a key's lines by). */
export function placeImportance(r) {
  return Math.log1p(r.population ?? 0) + SITELINK_WEIGHT * Math.log(Math.max(r.sitelinks ?? 0, SITELINK_FLOOR) / SITELINK_FLOOR)
    - (KIND_PENALTY[r.kind] ?? 0);
}

const STREET_WORDS = new Set(['st', 'street', 'ave', 'avenue', 'av', 'blvd', 'boulevard', 'rd', 'road', 'dr', 'drive', 'ln', 'lane',
  'ct', 'court', 'cir', 'circle', 'pl', 'place', 'way', 'pkwy', 'parkway', 'hwy', 'highway', 'ter', 'terrace', 'trl', 'trail',
  'sq', 'square', 'aly', 'alley', 'expy', 'expressway', 'fwy', 'freeway', 'loop', 'path', 'pike', 'rte', 'route', 'cv', 'cove']);

/** A line of the places blob: key, name, state, kind, geoid, population, land_km2, lon, lat, wikidata, sitelinks, county,
 *  qualifier, west, south, east, north. population and sitelinks are null when unknown, bbox is null when unknown (west > east
 *  when the box crosses the antimeridian). The last eight columns are absent from a blob built before they existed. */
export function parsePlaceLine(line) {
  const [key, name, state, kind, geoid, pop, area, lon, lat, wikidata, sitelinks, county, qual, w, s, e, n] = line.split('\t');
  const bbox = w ? [Number(w), Number(s), Number(e), Number(n)] : null;
  return { key, name, state, kind, geoid, population: pop === '' ? null : Number(pop), landKm2: Number(area), lon: Number(lon), lat: Number(lat),
    wikidata: wikidata || null, sitelinks: sitelinks ? Number(sitelinks) : null, county: county || '', qual: qual || '', bbox };
}

/** q -> {readings: [{name, state | null}], streetLike} or null if q cannot be a place query. name is lowercase ASCII words. */
export function parsePlaceQuery(q) {
  let t = (q || '').trim();
  const zip = /(?:^|[\s,]+)\d{5}(?:-\d{4})?$/.exec(t);
  if (zip) t = t.slice(0, zip.index);
  if (/\d/.test(t)) return null;
  const text = normCityPlain(t).replace(/ (?:united states(?: of america)?|usa|us)$/, ''); // "Springfield, IL, USA"
  const words = text.split(' ').filter(Boolean);
  if (!words.length) return null;
  const readings = [{ name: words.join(' '), state: null }];
  for (let k = Math.min(3, words.length); k >= 1; k--) {
    const state = toStateCode(words.slice(-k).join(' '));
    if (!state) continue;
    if (words.length > k) {
      const rest = words.slice(0, -k);
      readings.push({ name: rest.join(' '), state });
      // "glendale monroe county wi": the name, then a county. Every split with a county of two or more words ("monroe county").
      if (rest.length >= 3 && (rest[rest.length - 1] === 'county' || rest[rest.length - 1] === 'parish')) {
        for (let j = 1; j <= rest.length - 2; j++) readings.push({ name: rest.slice(0, j).join(' '), state, county: rest.slice(j).join(' ') });
      }
    }
    break; // the longest state suffix only: "west virginia" is not "west" + Virginia
  }
  return { readings, streetLike: STREET_WORDS.has(words[words.length - 1]) };
}

const km = (a, b) => {
  const r = Math.PI / 180, h = Math.sin((b.lat - a.lat) * r / 2) ** 2 + Math.cos(a.lat * r) * Math.cos(b.lat * r) * Math.sin((b.lon - a.lon) * r / 2) ** 2;
  return 12742 * Math.asin(Math.sqrt(h));
};

// The label carries the county ("Glendale, Monroe County, WI") on every place but the most important one of its name in the
// state, so two places in a state never share a label (the builder decides: qual).
function placeFeature(r) {
  const label = r.qual ? `${r.name}, ${r.qual}, ${r.state}` : `${r.name}, ${r.state}`;
  const properties = { label, source: 'census-places', accuracy: 'place', name: r.name, state: r.state, kind: r.kind, geoid: r.geoid };
  if (r.county) properties.county = r.county;
  if (r.population !== null) properties.population = r.population;
  if (r.wikidata) properties.wikidata = r.wikidata;
  const feature = { type: 'Feature', geometry: { type: 'Point', coordinates: [r.lon, r.lat] }, properties };
  if (r.bbox) feature.bbox = r.bbox; // [west, south, east, north]; west > east when the box crosses the antimeridian
  return feature;
}

/** Up to PLACE_LIMIT place features for q, best first, or []. places is an openBlob() result over the places blob
 *  (parsePlaceLine); bias is {lat, lon} or null (ranking only). */
export async function placeMatches(places, q, bias) {
  const parsed = parsePlaceQuery(q);
  if (!parsed) return [];
  const found = new Map(); // geoid -> {r, exact}
  for (const { name, state, county } of parsed.readings) {
    for (const key of new Set([normCity(name), normCityPlain(name)])) {
      if (!key) continue;
      for (const r of await places.prefix(key, PLACE_BLOCKS, PLACE_ROWS)) {
        if (state && r.state !== state) continue;
        if (county && normCityPlain(r.county) !== county) continue;
        const exact = r.key === key;
        const had = found.get(r.geoid);
        if (!had) found.set(r.geoid, { r, exact });
        else if (exact) had.exact = true;
      }
    }
  }
  let list = [...found.values()];
  if (parsed.streetLike) list = list.filter((c) => c.exact);
  list.forEach((c) => { c.score = placeImportance(c.r) + (c.exact ? EXACT_BONUS : 0) - (bias ? BIAS_WEIGHT * Math.log1p(km(bias, c.r) / BIAS_KM) : 0); });
  list.sort((a, b) => (b.score - a.score) || (a.r.name < b.r.name ? -1 : a.r.name > b.r.name ? 1 : 0)
    || (a.r.geoid < b.r.geoid ? -1 : 1));
  return list.slice(0, PLACE_LIMIT).map((c) => placeFeature(c.r));
}
