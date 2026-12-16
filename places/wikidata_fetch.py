"""Fetch Wikidata items (QID, English label, sitelink count, instance-of, English Wikipedia article) for a list of GNIS Feature IDs
(Wikidata property P590), for places/build_places.py. Standard library only. Wikidata data is CC0.

Services (the only hosts used): https://query.wikidata.org/sparql for the GNIS id -> item join, sitelink count, label and
instance-of; https://www.wikidata.org/w/api.php (wbgetentities) for the labels of the instance-of classes (a SPARQL join
for them takes 40 s per batch, the API 1 s per 50 items). One request at a time,
a generic User-Agent, a pause between requests, back-off on 429/5xx (Retry-After honoured). Every response is cached as a
file in `cache_dir` named by the batch's content, so a rerun fetches nothing. With an incomplete cache and no network the
batches that are missing are skipped, the rest are used, and the returned stats say what is missing (the caller must treat
the signal as partial).

fetch_all(gnis_ids, cache_dir) -> (items, stats), items = {gnis_id (no leading zeros): [ {qid, label, sitelinks,
types: [(class qid, class label)]} ]} (a GNIS id can have several items; the caller resolves that).
fetch_counties(cache_dir) -> {5-digit county FIPS: county name}
"""
import hashlib
import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

SPARQL = 'https://query.wikidata.org/sparql'
API = 'https://www.wikidata.org/w/api.php'
UA = 'addressgeocoder-places-build/1.0 (open-source geocoder build script)'
BATCH = 500
API_BATCH = 50
BUDGET_SECONDS = 60 * 60       # stop using the network after this long in total (a partial cache is still used)


class Client:
    def __init__(self, cache_dir):
        self.cache_dir = cache_dir
        self.t0 = time.time()
        self.dead = None
        self.fetched = self.cached = self.missing = 0
        os.makedirs(cache_dir, exist_ok=True)

    def get(self, name, make_request, pause):
        """Cached JSON for `name`; make_request() -> urllib Request. None if it is not cached and cannot be fetched."""
        path = os.path.join(self.cache_dir, name)
        if os.path.exists(path):
            self.cached += 1
            with open(path, encoding='utf-8') as f:
                return json.load(f)
        if self.dead:
            self.missing += 1
            return None
        for attempt in range(6):
            if time.time() - self.t0 > BUDGET_SECONDS:
                self.dead = 'time budget used'
                break
            try:
                with urllib.request.urlopen(make_request(), timeout=120) as r:
                    body = r.read()
                resp = json.loads(body)
                with open(path + '.part', 'w', encoding='utf-8') as f:
                    json.dump(resp, f)
                os.replace(path + '.part', path)
                self.fetched += 1
                time.sleep(pause)
                return resp
            except urllib.error.HTTPError as e:
                if e.code not in (429, 500, 502, 503, 504):
                    self.dead = f'HTTP {e.code}'
                    break
                try:
                    wait = int(e.headers.get('Retry-After', ''))
                except ValueError:
                    wait = 0
                wait = max(wait, 15 * 2 ** attempt)
                print(f'  wikidata HTTP {e.code}, waiting {wait}s', flush=True)
                time.sleep(wait)
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException) as e:
                if attempt >= 3:
                    self.dead = f'unreachable: {e}'
                    break
                wait = 15 * 2 ** attempt
                print(f'  wikidata unreachable ({e}), waiting {wait}s', flush=True)
                time.sleep(wait)
        else:
            self.dead = 'too many failures'
        self.missing += 1
        return None

    def sparql(self, name, query, pause=2.0):
        data = urllib.parse.urlencode({'query': query}).encode()
        return self.get(name, lambda: urllib.request.Request(SPARQL, data=data, headers={
            'User-Agent': UA, 'Accept': 'application/sparql-results+json', 'Content-Type': 'application/x-www-form-urlencoded'}), pause)

    def api(self, name, params, pause=1.0):
        url = API + '?' + urllib.parse.urlencode(dict(params, format='json', maxlag='5'))
        return self.get(name, lambda: urllib.request.Request(url, headers={'User-Agent': UA}), pause)


def gnis_query(ids):
    values = ' '.join(f'"{i}"' for i in ids)
    return ('SELECT ?g ?i ?lab ?sl ?t WHERE {\n'
            f'  VALUES ?g {{ {values} }}\n'
            '  ?i wdt:P590 ?g .\n'
            '  ?i wikibase:sitelinks ?sl .\n'
            '  OPTIONAL { ?i rdfs:label ?lab . FILTER(LANG(?lab) = "en") }\n'
            '  OPTIONAL { ?i wdt:P31 ?t }\n'
            '}')


def chunks(seq, n):
    return [seq[k:k + n] for k in range(0, len(seq), n)]


def key_of(items):
    return hashlib.md5(','.join(items).encode()).hexdigest()[:10]


def fetch_all(gnis_ids, cache_dir):
    ids = sorted({str(int(i)) for i in gnis_ids if str(i).strip().isdigit()}, key=int)
    cl = Client(cache_dir)
    items, stats = {}, {'gnis_batches': 0, 'api_batches': 0}
    value = lambda row, k: row[k]['value'] if k in row else None
    bs = chunks(ids, BATCH)
    for n, b in enumerate(bs, 1):
        resp = cl.sparql(f'gnis_{b[0]}_{b[-1]}_{key_of(b)}.json', gnis_query(b))
        if n % 10 == 0:
            print(f'  wikidata gnis batch {n}/{len(bs)}', flush=True)
        if resp is None:
            continue
        stats['gnis_batches'] += 1
        for row in resp['results']['bindings']:
            qid = value(row, 'i').rsplit('/', 1)[-1]
            lst = items.setdefault(value(row, 'g'), [])
            it = next((x for x in lst if x['qid'] == qid), None)
            if it is None:
                it = dict(qid=qid, label=value(row, 'lab'), sitelinks=int(value(row, 'sl')), types=[])
                lst.append(it)
            if value(row, 't'):
                t = value(row, 't').rsplit('/', 1)[-1]
                if t not in [x[0] for x in it['types']]:
                    it['types'].append((t, ''))
    # labels of the instance-of classes (a few hundred distinct ones; the English Wikipedia flag is not fetched for every
    # item: the Wikidata API throttles a 900-request run to hours, and the ranking uses the sitelink count, which includes it)
    classes = sorted({t for lst in items.values() for it in lst for t, _ in it['types']}, key=lambda q: int(q[1:]))
    labels = {}
    for b in chunks(classes, API_BATCH):
        resp = cl.api(f'classes_{b[0]}_{b[-1]}_{key_of(b)}.json',
                      dict(action='wbgetentities', ids='|'.join(b), props='labels', languages='en'))
        if resp is None or 'entities' not in resp:
            continue
        for q, e in resp['entities'].items():
            labels[q] = ((e.get('labels') or {}).get('en') or {}).get('value', '')
    for lst in items.values():
        for it in lst:
            it['types'] = [(t, labels.get(t, '')) for t, _ in it['types']]
    stats.update(requests_fetched=cl.fetched, requests_cached=cl.cached, requests_missing=cl.missing, dead=cl.dead)
    return items, stats


def fetch_fips_places(state_fips, cache_dir):
    """Items by FIPS 55-3 place code (P774, written "18-36003" = state FIPS, place FIPS), one query per state: the fallback
    join for a place whose GNIS id has no good item (a consolidated city-county such as Indianapolis has the Gazetteer's
    balance entity's GNIS id, which Wikidata gives to a stub item with 2 sitelinks, while the city's own item has 165).
    Returns ({'18-36003': [item, ...]}, missing request count); items as in fetch_all."""
    cl = Client(cache_dir)
    out = {}
    for ss in sorted(state_fips):
        q = ('SELECT ?p ?i ?lab ?sl ?t WHERE {\n'
             f'  ?i wdt:P774 ?p . FILTER(STRSTARTS(?p, "{ss}-"))\n'
             '  ?i wikibase:sitelinks ?sl .\n'
             '  OPTIONAL { ?i rdfs:label ?lab . FILTER(LANG(?lab) = "en") }\n'
             '  OPTIONAL { ?i wdt:P31 ?t }\n}')
        resp = cl.sparql(f'p774_{ss}.json', q)
        if resp is None:
            continue
        for row in resp['results']['bindings']:
            v = lambda k: row[k]['value'] if k in row else None
            qid = v('i').rsplit('/', 1)[-1]
            lst = out.setdefault(v('p'), [])
            it = next((x for x in lst if x['qid'] == qid), None)
            if it is None:
                it = dict(qid=qid, label=v('lab'), sitelinks=int(v('sl')), types=[])
                lst.append(it)
            if v('t'):
                t = v('t').rsplit('/', 1)[-1]
                if t not in [x[0] for x in it['types']]:
                    it['types'].append((t, ''))
    return out, cl.missing


def fetch_counties(cache_dir):
    """{5-digit county FIPS (P882): English county name} for US counties and county equivalents."""
    cl = Client(cache_dir)
    q = ('SELECT ?f ?lab WHERE { ?i wdt:P882 ?f . FILTER(STRLEN(?f) = 5) '
         '?i wdt:P17 wd:Q30 . ?i rdfs:label ?lab . FILTER(LANG(?lab) = "en") }')
    resp = cl.sparql('counties_p882.json', q)
    out = {}
    if resp:
        for row in resp['results']['bindings']:
            f, lab = row['f']['value'], row['lab']['value']
            if f.isdigit():
                out.setdefault(f, lab)
    return out
