// Port of ../normalize.py: the index build and the query path must normalize identically.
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
const words = (s) => (s || '').toLowerCase().replace(/'/g, '').match(/[a-z0-9]+/g) || [];

export function normStreet(s) {
  const out = [];
  for (let t of words(s)) {
    t = DIRS[t] ?? t;
    t = TYPES[t] ?? t;
    if (t) out.push(t);
  }
  return out.join(' ');
}

export function normCity(s) {
  return words(s).map((t) => CITY[t] ?? t).join(' ');
}

export const alnum = (s) => s.replace(/[^a-z0-9]/g, '');
