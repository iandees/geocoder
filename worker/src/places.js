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
// Saint/Fort/Mount to st/ft/mt, and normCityPlain, as spelled). Then:
//   1. a place whose name is exactly the typed name comes before a longer name that merely starts with it;
//   2. within each group, by score = ln(1 + population) - ln(1 + km / 50), where km is the distance to the bias point (the term
//      is 0 without a bias). Population ratios and distance ratios trade at the same rate: 10x the people is worth being
//      about 10x as far away (beyond ~50 km, where the distance term starts to bite).
// Why this formula (measured in the README): without a bias it is population order. A bias in Massachusetts puts Springfield MA
// (155k, 100 km away) ahead of Springfield MO (169k, 2,000 km): the distance term is 2.4 lower for MA beyond the 0.09 it loses on
// population. A major city is not beaten by a hamlet next door: a 500-person village 5 km away scores 6.2 - 0.1, Portland OR
// (640k) 2,500 km away scores 13.4 - 3.9, so it still wins; Portland ME (68k) beats Portland OR when the bias is in Maine, and
// OR wins when it is in Kansas. A weaker (log) distance term than 1/d keeps big cities reachable from anywhere.
import { normCity, normCityPlain } from './normalize.js';
import { toStateCode } from './states.js';

const PLACE_LIMIT = 8;
const PLACE_BLOCKS = 6;
const PLACE_ROWS = 4000;
const BIAS_KM = 50;

const STREET_WORDS = new Set(['st', 'street', 'ave', 'avenue', 'av', 'blvd', 'boulevard', 'rd', 'road', 'dr', 'drive', 'ln', 'lane',
  'ct', 'court', 'cir', 'circle', 'pl', 'place', 'way', 'pkwy', 'parkway', 'hwy', 'highway', 'ter', 'terrace', 'trl', 'trail',
  'sq', 'square', 'aly', 'alley', 'expy', 'expressway', 'fwy', 'freeway', 'loop', 'path', 'pike', 'rte', 'route', 'cv', 'cove']);

/** A line of the places blob: key, name, state, kind, geoid, population, land_km2, lon, lat. population is null when unknown. */
export function parsePlaceLine(line) {
  const [key, name, state, kind, geoid, pop, area, lon, lat] = line.split('\t');
  return { key, name, state, kind, geoid, population: pop === '' ? null : Number(pop), landKm2: Number(area), lon: Number(lon), lat: Number(lat) };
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
    if (words.length > k) readings.push({ name: words.slice(0, -k).join(' '), state });
    break; // the longest state suffix only: "west virginia" is not "west" + Virginia
  }
  return { readings, streetLike: STREET_WORDS.has(words[words.length - 1]) };
}

const km = (a, b) => {
  const r = Math.PI / 180, h = Math.sin((b.lat - a.lat) * r / 2) ** 2 + Math.cos(a.lat * r) * Math.cos(b.lat * r) * Math.sin((b.lon - a.lon) * r / 2) ** 2;
  return 12742 * Math.asin(Math.sqrt(h));
};

function placeFeature(r) {
  const properties = { label: `${r.name}, ${r.state}`, source: 'places', accuracy: 'place', name: r.name, state: r.state, kind: r.kind, geoid: r.geoid };
  if (r.population !== null) properties.population = r.population;
  return { type: 'Feature', geometry: { type: 'Point', coordinates: [r.lon, r.lat] }, properties };
}

/** Up to PLACE_LIMIT place features for q, best first, or []. places is an openBlob() result over the places blob
 *  (parsePlaceLine); bias is {lat, lon} or null (ranking only). */
export async function placeMatches(places, q, bias) {
  const parsed = parsePlaceQuery(q);
  if (!parsed) return [];
  const found = new Map(); // geoid -> {r, exact}
  for (const { name, state } of parsed.readings) {
    for (const key of new Set([normCity(name), normCityPlain(name)])) {
      if (!key) continue;
      for (const r of await places.prefix(key, PLACE_BLOCKS, PLACE_ROWS)) {
        if (state && r.state !== state) continue;
        const exact = r.key === key;
        const had = found.get(r.geoid);
        if (!had) found.set(r.geoid, { r, exact });
        else if (exact) had.exact = true;
      }
    }
  }
  let list = [...found.values()];
  if (parsed.streetLike) list = list.filter((c) => c.exact);
  const score = (r) => Math.log1p(r.population ?? 0) - (bias ? Math.log1p(km(bias, r) / BIAS_KM) : 0);
  list.forEach((c) => { c.score = score(c.r); });
  list.sort((a, b) => (b.exact - a.exact) || (b.score - a.score) || (a.r.name < b.r.name ? -1 : a.r.name > b.r.name ? 1 : 0)
    || (a.r.geoid < b.r.geoid ? -1 : 1));
  return list.slice(0, PLACE_LIMIT).map((c) => placeFeature(c.r));
}
