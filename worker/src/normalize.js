// The one address normalizer. The index build (national/normalize_cli.mjs) and the Worker's query path both import this
// file, so a street is spelled the same way on both sides. Output is always lowercase ASCII letters, digits and spaces,
// which keeps the sort order of keys identical in DuckDB (bytes) and JavaScript (UTF-16 code units).
const DIRS = Object.assign(Object.create(null), { north: 'n', south: 's', east: 'e', west: 'w', northeast: 'ne', northwest: 'nw', southeast: 'se', southwest: 'sw' });
const TYPES = Object.assign(Object.create(null), {
  avenue: 'ave', av: 'ave', street: 'st', str: 'st', road: 'rd', drive: 'dr', lane: 'ln',
  court: 'ct', circle: 'cir', trail: 'trl', boulevard: 'blvd', place: 'pl', parkway: 'pkwy',
  highway: 'hwy', terrace: 'ter', square: 'sq', alley: 'aly', crossing: 'xing', heights: 'hts',
  point: 'pt', ridge: 'rdg', valley: 'vly', curve: 'curv', expressway: 'expy', freeway: 'fwy',
  junction: 'jct', loop: 'loop', path: 'path', pass: 'pass', run: 'run', way: 'way',
  center: 'ctr', centre: 'ctr', creek: 'crk', lake: 'lk', mount: 'mt', mountain: 'mtn',
  saint: 'st', fort: 'ft', county: 'co', township: 'twp', route: 'rte', state: 'st',
  united: 'us', states: '',
});
const CITY = Object.assign(Object.create(null), { saint: 'st', mount: 'mt', fort: 'ft' });
const ORDINAL = /^(\d+)(?:st|nd|rd|th)$/;

// lowercase, strip accents (ñ -> n), drop apostrophes, split on anything that isn't a letter or digit
const words = (s) => (s || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase().replace(/['’]/g, '').match(/[a-z0-9]+/g) || [];

/** "North 5th Avenue" -> "n 5 ave". Sources spell numbered streets both "5th Ave" and "5 Ave", so the suffix is dropped. */
export function normStreet(s) {
  const out = [];
  for (let t of words(s)) {
    t = DIRS[t] ?? t;
    t = TYPES[t] ?? t;
    const m = ORDINAL.exec(t);
    if (m) t = m[1];
    if (t) out.push(t);
  }
  return out.join(' ');
}

export function normCity(s) {
  return words(s).map((t) => CITY[t] ?? t).join(' ');
}

/** The lookup key of an address: house number (digits only), a space, the normalized street. "350", "5th Ave" -> "350 5 ave". */
export function addressKey(number, street) {
  return `${number} ${normStreet(street)}`;
}
