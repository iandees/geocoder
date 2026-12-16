"""Query side of the prototype: parse with addressparser (extracter), normalize, read ONE shard file, rank.

Each lookup touches exactly one parquet shard (the stand-in for one R2 object fetch).
"""
import os, re
import duckdb
import addressparser_native
from normalize import norm_street, norm_city, shard_for

INDEX = os.environ.get('INDEX_DIR', 'index')
MODEL = os.environ.get('PARSER_MODEL', 'model/model.bin')
_parser = addressparser_native.Parser(MODEL)
_con = duckdb.connect()


def parse_query(q):
    """-> dict(number, street, city, zip, partial). Handles partial typeahead input the parser mislabels:
    the parser tags '1600 penn' as house_number + city, so a house number with no street
    treats the leftover words as a street prefix."""
    parts = {}
    for label, val in _parser.parse(q):
        parts.setdefault(label, val)
    out = {'number': None, 'street': parts.get('street'), 'city': parts.get('city'),
           'zip': parts.get('postcode'), 'partial': False}
    m = re.match(r'\d+', parts.get('house_number', ''))
    if m:
        out['number'] = int(m.group())
    if out['number'] is not None and not out['street']:
        # leftover words are probably a half-typed street name
        out['street'] = parts.get('city') or parts.get('region') or parts.get('district')
        out['city'] = None
        out['partial'] = True
    return out


def _shard_file(street_norm):
    return f"{INDEX}/shard={shard_for(street_norm)}/data_0.parquet"


def _read(street_norm, where, params, limit):
    f = _shard_file(street_norm)
    if not os.path.exists(f):
        return []
    sql = f"""select number, prefix, suffix, street, city, zip, state, lon, lat, city_norm from read_parquet('{f}')
              where {where} limit {limit}"""
    return _con.execute(sql, params).fetchall()


def _rank(rows, p):
    city_n, zipc = norm_city(p['city'] or ''), (p['zip'] or '')[:5]
    def score(r):
        s = 0
        if zipc and r[5][:5] == zipc: s -= 2
        if city_n and r[9] == city_n: s -= 1
        return s
    return sorted(rows, key=score)


def geocode(q):
    """Exact lookup: -> (best_match | None, candidates)."""
    p = parse_query(q)
    if p['number'] is None or not p['street']:
        return None, []
    sn = norm_street(p['street'])
    rows = _read(sn, "street_norm = ? and number = ?", [sn, p['number']], 200)
    if not rows:
        return None, []
    rows = _rank(rows, p)
    # If the user named a city or ZIP and the top candidate matches neither, it's a different address: no match
    city_n, zipc = norm_city(p['city'] or ''), (p['zip'] or '')[:5]
    top = rows[0]
    if (zipc or city_n) and not ((zipc and top[5][:5] == zipc) or (city_n and top[9] == city_n)):
        return None, [_fmt(r) for r in rows[:5]]
    return _fmt(top), [_fmt(r) for r in rows[:5]]


def suggest(q, limit=8):
    """Typeahead: street prefix + optional number prefix; returns distinct addresses."""
    p = parse_query(q)
    if not p['street']:
        return []
    sn = norm_street(p['street'])
    if len(sn) < 2:
        return []
    where = "street_norm like ?"
    params = [sn.replace('%', '') + '%']
    if p['number'] is not None:
        where += " and cast(number as varchar) like ?"
        params.append(str(p['number']) + '%')
    rows = _read(sn, where + " order by street_norm, number", params, 4000)
    rows = _rank([r for r in rows], p)[:limit]
    return [_fmt(r) for r in rows]


def _fmt(r):
    number, prefix, suffix, street, city, zipc, state, lon, lat, _ = r
    num = f"{prefix or ''}{number}{(' ' + suffix) if suffix else ''}".strip()
    label = f"{num} {street}, {city}, {state} {zipc}".strip()
    return {'place_name': label, 'center': [lon, lat]}


if __name__ == '__main__':
    import sys, json
    for q in sys.argv[1:]:
        print(q, '->', json.dumps(geocode(q)[0]))
