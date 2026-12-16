// Display formatting for the API's label and its housenumber / street / city fields. Pure functions, no dependencies.
//   formatStreet(street)            "5 AVE" -> "5th Ave", "NORTH MAIN STREET" -> "N Main St"   (USPS style)
//   formatCity(city, state)         "CITY OF OSHKOSH" -> "Oshkosh"; junk ("Unincorporated", a county, "75182") -> ''
//   formatHouseNumber(hn, state)    the blob's housenumber field: "350 a" -> "350A", "21900 12" -> "21900 1/2", "n20 w29504" -> "N20 W29504"
//   formatLabel({housenumber, street, city, state, zip})
//
// A label pasted back into the search box must find the same address. The lookup key is normStreet() (normalize.js) and
// the keys in the blob were built with it, so a displayed street must have the same normStreet() as the stored one.
// formatStreet enforces that: an abbreviation is used only if it normalizes like the word it replaces, and if the whole
// result still differs the street falls back to the title-cased original spelling. The same is checked for cities
// (normCity) when the address has no ZIP to find it by.
import { normStreet, normCity } from './normalize.js';

const DIR_WORD = { north: 'n', south: 's', east: 'e', west: 'w', northeast: 'ne', northwest: 'nw', southeast: 'se', southwest: 'sw' };
const DIR_ABBR = new Set(Object.values(DIR_WORD));

// vetted street types: long form, USPS abbreviation, other spellings. Only types with no common use as a name word.
const TYPE_ROWS = [
  ['Avenue', 'Ave', 'av', 'aven', 'avn'], ['Street', 'St', 'str', 'strt'], ['Road', 'Rd'], ['Drive', 'Dr', 'drv'],
  ['Lane', 'Ln'], ['Court', 'Ct', 'crt'], ['Circle', 'Cir', 'circ'], ['Boulevard', 'Blvd', 'boulv', 'blv'],
  ['Place', 'Pl'], ['Trail', 'Trl', 'trails'], ['Parkway', 'Pkwy', 'pky', 'pkway'], ['Highway', 'Hwy', 'hiway', 'hgwy'],
  ['Terrace', 'Ter', 'terr'], ['Square', 'Sq'], ['Expressway', 'Expy', 'expwy'], ['Freeway', 'Fwy'], ['Alley', 'Aly'],
  ['Route', 'Rte', 'rt'], ['Turnpike', 'Tpke'], ['Crossing', 'Xing'], ['Heights', 'Hts'], ['Junction', 'Jct'],
  ['Extension', 'Ext', 'extn'], ['Way', 'Way', 'wy'], ['Loop', 'Loop', 'lp'], ['Pike', 'Pike'], ['Plaza', 'Plz'],
  ['Cove', 'Cv'], ['Trace', 'Trce', 'trc'], ['Hollow', 'Holw'], ['Landing', 'Lndg'], ['Ridge', 'Rdg'], ['Creek', 'Crk'],
];
const TYPE = Object.create(null); // lowercase variant -> {long, abbr}
for (const [long, abbr, ...more] of TYPE_ROWS) for (const k of [long, abbr, ...more]) TYPE[k.toLowerCase()] = { long, abbr };
const NO_AMBIG = new Set(['way', 'loop', 'pike']); // spelled the same in full and abbreviated form

const ROUTE_PREFIX = new Set(['us', 'sr', 'cr', 'fm', 'rm', 'rr', 'ih', 'sh', 'sl', 'fs', 'fr', 'nf', 'tr', 'co', 'cty', 'cnty', 'hy', 'i', 'mcr', 'bia', 'fsr', 'nfs']);
const STATE_CODES = new Set('al ak az ar ca co ct de dc fl ga hi id il in ia ks ky la me md ma mi mn ms mo mt ne nv nh nj nm ny nc nd oh ok or pa ri sc sd tn tx ut vt va wa wv wi wy pr'.split(' '));
const PARTICLES = new Set(['de', 'del', 'y', 'of', 'the', 'and', 'to', 'van', 'von', 'der', 'du', 'des', 'di', 'da']);
const ARTICLES = new Set(['la', 'las', 'los', 'el']);
const ORD_TYPES = new Set(['Street', 'Avenue', 'Place', 'Court', 'Terrace', 'Boulevard', 'Drive']); // "5 Ave" is 5th; "100 Road" (rural grid) is not
const ROMAN = new Set(['ii', 'iii', 'iv', 'vi', 'vii', 'viii', 'ix', 'xi', 'xii']);
const KEEP_UPPER = new Set(['jbsa', 'mlk', 'nas', 'afb', 'tv', 'dc', 'ymca', 'usa']);
const JUNK_STREET = /^(unknown|none|null|n\/a|unnamed|no name|undefined)$/i;

const cap = (w) => w.charAt(0).toUpperCase() + w.slice(1).toLowerCase();
const isUpper = (s) => /[A-Z]/.test(s) && s === s.toUpperCase();
const isLower = (s) => /[a-z]/.test(s) && s === s.toLowerCase();
const ordSuffix = (n) => { const m100 = n % 100, m10 = n % 10; return m100 >= 11 && m100 <= 13 ? 'th' : m10 === 1 ? 'st' : m10 === 2 ? 'nd' : m10 === 3 ? 'rd' : 'th'; };

/** Title-case one word: Mc / O' / D' / hyphens / apostrophes. `w` is the raw token (letters, digits, - ' .). */
function titleWord(w) {
  const lower = w.toLowerCase();
  if (/-/.test(lower) && !/^-|-$/.test(lower)) return lower.split('-').map(titleWord).join('-');
  let m = /^(o|d|l)'(.+)$/.exec(lower); // O'Brien, D'Arcy, L'Enfant
  if (m) return m[1].toUpperCase() + "'" + cap(m[2]);
  m = /^mc([a-z]{2,})$/.exec(lower); // McDonald (not Mac: Macon, Macarthur, Machado)
  if (m) return 'Mc' + cap(m[1]);
  if (/'/.test(lower)) return lower.split("'").map((p, i) => (i === 0 ? cap(p) : p)).join("'"); // Child's
  return cap(lower);
}

/** The fallback spelling: the original words, title-cased, nothing abbreviated, moved or dropped. */
function plainTitle(s) {
  return s.replace(/\s+/g, ' ').trim().split(' ').map((t) => {
    if (/^\d+(st|nd|rd|th)$/i.test(t)) return t.toLowerCase();
    if (/^([a-z]\.)+[a-z]?\.?$/i.test(t)) return t.toUpperCase(); // "S.E."
    if (/\d/.test(t)) return t.toUpperCase();
    return titleWord(t);
  }).join(' ');
}

function formatStreetUnguarded(street) {
  let s = street.replace(/\s+/g, ' ').trim();
  s = s.replace(/\b([NSEW])\.([NSEW])\b\.?/gi, '$1$2').replace(/\.(?=\s|$)/g, '').replace(/,\s*(jr|sr)\b/ig, ' $1'); // "St." -> "St", "KING, JR" -> "KING JR"
  let toks = s.split(' ');
  // AK-style doubled words from the source: "S S Twilight Dr Dr", "E E Ashmore Ave Ave"
  toks = toks.filter((t, i) => !(i > 0 && t.toLowerCase() === toks[i - 1].toLowerCase() && (DIR_ABBR.has(t.toLowerCase()) || TYPE[t.toLowerCase()]) && t.length <= 6));
  const n = toks.length;
  const low = toks.map((t) => t.toLowerCase());
  const wholeUpper = isUpper(s);
  const wholeLower = isLower(s) && !/^\d/.test(s);
  const out = new Array(n).fill(null);
  const typeAt = (i) => i >= 0 && i < n && TYPE[low[i]];
  const isNum = (i) => i >= 0 && i < n && /^\d+$/.test(low[i]);
  const isIdent = (i) => i >= 0 && i < n && (/^\d+[a-z]?$/.test(low[i]) || /^[a-z]$/.test(low[i]));
  const dirKey = (i) => (DIR_ABBR.has(low[i]) ? low[i] : DIR_WORD[low[i]]);
  // the abbreviation of the type word at i, only if it keys the same as the word typed; else the word as spelled, title-cased
  const abbrAt = (i) => {
    const t = TYPE[low[i]];
    const a = NO_AMBIG.has(low[i]) ? t.long : t.abbr;
    return normStreet(a) === normStreet(low[i]) ? a : titleWord(toks[i]);
  };

  // 1. leading directional: "N Main St", "North 5th Ave". Not when the street is just [dir, type] ("E St": a street named E).
  let first = 0;
  const lead = dirKey(0);
  if (lead && n >= 2 && !(n === 2 && typeAt(1))) {
    out[0] = lead.toUpperCase();
    first = 1;
  }
  // 2. trailing directional after a type or a route number: "Main St NW", "Highway 80 W". Not "Avenue H"-style names.
  let last = n - 1;
  const trail = n - 1 > first ? dirKey(n - 1) : undefined;
  if (trail && (typeAt(n - 2) || isNum(n - 2) || (n - 2 >= first && /^\d+(st|nd|rd|th)$/.test(low[n - 2])))
      && !(n - 2 === first && typeAt(first) && !lead && isIdent(n - 1) && low[n - 1].length === 1 && n === 2)) {
    out[n - 1] = trail.toUpperCase();
    last = n - 2;
  }
  // 3. the street type: last remaining token
  let typeIdx = -1;
  if (last > first) {
    // "ST" as the last word is a type; as the first word of the name it is Saint (handled in 6.)
    if (typeAt(last) && !(low[last] === 'st' && last === 0)) typeIdx = last;
  }
  if (typeIdx >= 0) out[typeIdx] = abbrAt(typeIdx);
  // 4. types that precede an identifier or number: "Highway 80", "County Road 5", "State Route 9", "Avenue H"
  for (let i = first; i < n - 1; i++) {
    if (out[i] !== null) continue;
    const t = typeAt(i);
    // an identifier after the type: a number anywhere ("Highway 35 Service Rd"), a single letter only at the end ("Avenue H", not "DR M L KING")
    if (t && low[i] !== 'st' && (isNum(i + 1) || (isIdent(i + 1) && i + 1 === last)) && !isNum(i - 1)) out[i] = abbrAt(i);
  }
  // "ST" before a route type or number ("ST RT 5", "ST HWY 12") is State
  for (let i = first; i < n - 1; i++) {
    if (low[i] === 'st' && out[i] === null && ['rt', 'rte', 'hwy', 'route', 'highway'].includes(low[i + 1]) && i === first) out[i] = 'State';
  }
  // "CO RD 5", "CO HWY 9", "CTY RD": county
  for (let i = first; i < n - 1; i++) {
    if (['co', 'cty', 'cnty'].includes(low[i]) && i === first && typeAt(i + 1) && out[i] === null) out[i] = 'Co';
  }
  // 5. ordinals: bare numbers that name a street ("5 AVE", "N 5 ST", "W 7TH 7ST") get the right suffix
  for (let i = first; i < n; i++) {
    if (out[i] !== null) continue;
    const m = /^(\d+)(st|nd|rd|th)$/.exec(low[i]);
    if (m) { out[i] = m[1] + ordSuffix(Number(m[1])); continue; }
    // numbers above 199 are grid / rural-road numbers ("S 4650 Road", "E 1118 Rd"), not ordinals
    if (isNum(i) && i === first && Number(low[i]) <= 199 && i + 1 < n && typeAt(i + 1) && ORD_TYPES.has(TYPE[low[i + 1]].long)) {
      // number then street type: "5 Ave" -> "5th Ave". "29 Palms Hwy" is not followed by a type, so it is left alone.
      out[i] = low[i] + ordSuffix(Number(low[i]));
    }
  }
  // 6. everything else: casing
  for (let i = 0; i < n; i++) {
    if (out[i] !== null) continue;
    const t = toks[i];
    const l = low[i];
    if (/\d/.test(t)) { out[i] = /^\d+$/.test(t) ? t : t.toUpperCase(); continue; } // 35W, T-8, A1A, I-35, 2A
    if (l.length === 1) { out[i] = t.toUpperCase(); continue; } // single letters: "AVENUE H", "E ST", "A"
    if (i === 0 && l === 'st' && n > 1) { out[i] = 'Saint'; continue; } // leading ST is Saint ("St Paul Ave")
    if (l === 'st' && i > 0 && i < n - 1 && i === first) { out[i] = 'Saint'; continue; } // "N ST CLAIR AVE"
    if (l === 'saint') { out[i] = 'Saint'; continue; }
    if (ROMAN.has(l)) { out[i] = t.toUpperCase(); continue; }
    if (l === 'jr' || l === 'sr') { out[i] = i + 1 < n && /^\d/.test(low[i + 1]) ? t.toUpperCase() : cap(l); continue; }
    if (l.length <= 3 && /^[a-z]+$/.test(l) && i + 1 < n && /^\d/.test(low[i + 1]) && !TYPE[l] && !ARTICLES.has(l) && l !== 'via' && (ROUTE_PREFIX.has(l) || STATE_CODES.has(l) || (wholeUpper && l.length === 2))) {
      out[i] = t.toUpperCase(); continue; // "CR 2230", "NC 308", "FM 1960", "US 80"
    }
    if (l === 'us' && i + 1 < n && (typeAt(i + 1) || low[i + 1] === 'highway')) { out[i] = 'US'; continue; }
    // a state code before a highway word: "KS HIGHWAY 52", "SD HWY 26"
    if (i === first && l.length === 2 && STATE_CODES.has(l) && i + 1 < n && ['highway', 'hwy', 'route', 'rte', 'rt', 'road', 'rd'].includes(low[i + 1]) && !(l === 'or' || l === 'in' || l === 'la' || l === 'de')) { out[i] = t.toUpperCase(); continue; }
    if (DIR_ABBR.has(l) && l.length === 2) { out[i] = t.toUpperCase(); continue; } // stray NW / SE
    if (ARTICLES.has(l) && i > 0 && low[i - 1] === 'de') { out[i] = l; continue; } // "de la", "de las", "de los"
    if (PARTICLES.has(l) && i > first && i < n - 1) { out[i] = l; continue; } // "Camino de Luz", "Avenue of the Americas"
    // two letters last after a route word: "County Highway TC", "County Road AB" (WI), in any source casing
    if (l.length === 2 && i === n - 1 && i > 0 && ['highway', 'road', 'route', 'hwy', 'rd', 'rte'].includes(low[i - 1])) { out[i] = t.toUpperCase(); continue; }
    if (KEEP_UPPER.has(l)) { out[i] = t.toUpperCase(); continue; }
    if (!wholeUpper && !wholeLower && !isUpper(t) && !isLower(t)) { out[i] = t; continue; } // already mixed case: McDonald, DeKalb
    if (!wholeUpper && !wholeLower && isUpper(t) && l.length <= 2 && /^[a-z]+$/.test(l)) { out[i] = t; continue; } // 2-letter acronym inside a mixed value
    out[i] = titleWord(t);
  }
  return out.join(' ');
}

/** Canonical display form of a street name, USPS style. Always has the same normStreet() as the input. */
export function formatStreet(street) {
  const s = (street || '').replace(/\s+/g, ' ').trim();
  if (!s || JUNK_STREET.test(s)) return '';
  const f = formatStreetUnguarded(s);
  return normStreet(f) === normStreet(s) ? f : plainTitle(s);
}

const CITY_PREFIX = /^(city|town|village|borough|township|charter township|municipality|city and borough) of\s+/i;
const COUNTY = /\b(county|parish)\b/i;
const STATE_ABBR_UP = new Set([...STATE_CODES].map((x) => x.toUpperCase()));

function formatCityUnguarded(c) {
  for (let k = 0; k < 2; k++) c = c.replace(/,\s*[A-Za-z]{2,4}\.?(\s+\d{5})?$/, '').replace(/,$/, '').replace(/\s+[A-Z]{2}\s+\d{5}$/, ''); // "TIVERTON, RI", "BEACH ND 58621"
  c = c.replace(/\s*\((t|v|c|city|town|village|twp|boro|cdp)\)\s*$/i, '').replace(/\s*\([^)]*\)\s*$/, ''); // "(T)", "(SL CO)"
  c = c.replace(/,\s*ward\s*\d+$/i, '').replace(CITY_PREFIX, '');
  c = c.replace(/^([NSEW])\.?\s+(?=[A-Za-z]{3})/i, (m, d) => ({ N: 'North ', S: 'South ', E: 'East ', W: 'West ' })[d.toUpperCase()]); // "W HARTFORD"
  if (/^unincorporated\b/i.test(c) || COUNTY.test(c) || /\d/.test(c) || c.length <= 2 || STATE_ABBR_UP.has(c.toUpperCase()) && c.length === 2) return '';
  if (/^(unknown|none|null|n\/a|other|tbd|not stated)$/i.test(c)) return '';
  if (/^[a-z]+(-[a-z]+)+$/.test(c)) c = c.replace(/-/g, ' '); // FL slugs "vero-beach"
  c = c.replace(/\bTwp\b\.?/i, 'Township');
  const upper = isUpper(c), lower = isLower(c);
  return c.split(' ').map((t, i) => {
    const l = t.toLowerCase().replace(/\.$/, '');
    if (i === 0 && (l === 'st' || l === 'saint')) return 'Saint'; // USPS spells Saint, Mount, Fort in names
    if (i === 0 && l === 'mt') return 'Mount';
    if (i === 0 && l === 'ft') return 'Fort';
    if (l === 'ste' && i === 0) return 'Sainte';
    if (ROMAN.has(l)) return t.toUpperCase();
    if (i > 0 && ['of', 'the', 'de', 'la', 'del', 'on', 'upon', 'in', 'le', 'les', 'or', 'and', 'by', 'to'].includes(l) && (upper || lower)) return l;
    if (!upper && !lower && t !== t.toUpperCase() && t !== t.toLowerCase()) return t;
    return titleWord(t.replace(/\.$/, ''));
  }).join(' ');
}

/** Display city, or '' when the value is a county, a state code, a number, "Unincorporated" or other junk.
 *  If the cleaned spelling would not match the stored city (normCity) and there is no ZIP to find the row by, the
 *  title-cased original is returned instead. */
export function formatCity(city, hasZip = true) {
  const c = (city || '').replace(/\s+/g, ' ').trim();
  if (!c) return '';
  const f = formatCityUnguarded(c);
  if (!f || hasZip || normCity(f) === normCity(c)) return f;
  return plainTitle(c);
}

const FRACTION = { 12: '1/2', 14: '1/4', 34: '3/4', 13: '1/3', 23: '2/3', 18: '1/8', 38: '3/8', 58: '5/8', 78: '7/8', 16: '1/6' };

/** hn: the blob's housenumber field: "350", "n20 w29504" (prefix+number, suffix), "350 a", "21900 12". */
export function formatHouseNumber(hn, state) {
  const h = (hn || '').trim();
  if (!h) return '';
  if (state === 'PR') return h.toUpperCase(); // PR prefixes/suffixes are urbanization codes, not letters or fractions
  const m = /^([a-z]*)(\d+)(?: (.+))?$/i.exec(h);
  if (!m) return h.toUpperCase();
  const [, pre, num, suf] = m;
  const p = pre.toUpperCase();
  let out = p ? (p.length <= 2 ? p + num : cap(pre) + ' ' + num) : num; // "N20", "Milepost 12" (words get a space)
  if (suf) {
    const s = suf.toLowerCase();
    if (/^[nsew]{1,2}\d+$/.test(s)) out += ' ' + s.toUpperCase(); // grid: N20 W29504
    else if (/^[a-z]$/.test(s)) out += p && /^[nsew]$/.test(s) ? '' : s.toUpperCase(); // 123A; the duplicate "n" of "N11560 N" is dropped
    else if (/^(12|14|34)$/.test(s) && !p) out += ' ' + FRACTION[s]; // 21900 1/2
    else if (/^\d+$/.test(s)) out += '-' + s; // unit-like number: 100-2
    else if (/^[a-z]+$/.test(s)) out += ' ' + cap(s); // "Rear", "Blk"
    else out += ' ' + s.toUpperCase();
  }
  return out;
}

/** The display parts and the label of an index row: "350 5th Ave, New York, NY 10118". Missing parts are left out. */
export function formatParts({ housenumber, street, city, state, zip }) {
  const z = (zip || '').slice(0, 5);
  const hn = formatHouseNumber(housenumber, state);
  const st = formatStreet(street);
  const c = formatCity(city, !!z);
  const label = [[hn, st].filter(Boolean).join(' '), c, [state, z].filter(Boolean).join(' ')].filter(Boolean).join(', ');
  return { label, housenumber: hn, street: st, city: c };
}

export const formatLabel = (row) => formatParts(row).label;
