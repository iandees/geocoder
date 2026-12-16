"""Shared address normalization: used by the index build and the query path so both sides agree."""
import re

DIRS = {
    'north': 'n', 'south': 's', 'east': 'e', 'west': 'w',
    'northeast': 'ne', 'northwest': 'nw', 'southeast': 'se', 'southwest': 'sw',
}
# Common USPS Pub 28 street suffixes (subset); both the long and short forms map to the short one
TYPES = {
    'avenue': 'ave', 'av': 'ave', 'street': 'st', 'str': 'st', 'road': 'rd', 'drive': 'dr', 'lane': 'ln',
    'court': 'ct', 'circle': 'cir', 'trail': 'trl', 'boulevard': 'blvd', 'place': 'pl', 'parkway': 'pkwy',
    'highway': 'hwy', 'terrace': 'ter', 'square': 'sq', 'alley': 'aly', 'crossing': 'xing', 'heights': 'hts',
    'point': 'pt', 'ridge': 'rdg', 'valley': 'vly', 'curve': 'curv', 'expressway': 'expy', 'freeway': 'fwy',
    'junction': 'jct', 'loop': 'loop', 'path': 'path', 'pass': 'pass', 'run': 'run', 'way': 'way',
    'center': 'ctr', 'centre': 'ctr', 'creek': 'crk', 'lake': 'lk', 'mount': 'mt', 'mountain': 'mtn',
    'saint': 'st', 'fort': 'ft', 'county': 'co', 'township': 'twp', 'route': 'rte', 'state': 'st',
    'united': 'us', 'states': '',
}
_WORD = re.compile(r"[a-z0-9]+")


def norm_street(s):
    """'North Main Street' / 'N. Main St' -> 'n main st'. Keeps word order; maps directionals and suffixes."""
    toks = _WORD.findall((s or '').lower().replace("'", ''))
    out = []
    for t in toks:
        t = DIRS.get(t, t)
        t = TYPES.get(t, t)
        if t:
            out.append(t)
    return ' '.join(out)


def norm_city(s):
    toks = _WORD.findall((s or '').lower())
    out = []
    for t in toks:
        out.append({'saint': 'st', 'mount': 'mt', 'fort': 'ft'}.get(t, t))
    return ' '.join(out)


def shard_for(street_norm):
    """First two alphanumeric characters of the normalized street: one small file per prefix."""
    k = re.sub(r'[^a-z0-9]', '', street_norm)[:2]
    return k.ljust(2, '_') if k else '__'
