"""Turn the parquet index into Worker-friendly shards: gzipped JSON, one object per street-prefix.

usage: build_shards.py index_dir out_dir [max_rows=4000]
Shard key = first N alphanumeric chars of the normalized street (N>=2, grown until a shard has <= max_rows rows).
Output: out_dir/s/<key>.json.gz and out_dir/manifest.json ({"keys": [...sorted...]}).
A street's shard is the key that is the longest prefix of its alphanumeric name.
"""
import sys, os, re, json, gzip, shutil
import duckdb

index_dir, out = sys.argv[1], sys.argv[2]
MAX = int(sys.argv[3]) if len(sys.argv) > 3 else 4000
con = duckdb.connect()
rows = con.execute(f"""select street_norm, street, number, prefix, suffix, city, zip, state, lon, lat
    from read_parquet('{index_dir}/*/data_0.parquet') order by street_norm, number, city""").fetchall()

def alnum(s):
    return re.sub(r'[^a-z0-9]', '', s)

# group rows by street (already sorted)
streets = []
for r in rows:
    if streets and streets[-1]['sn'] == r[0]:
        streets[-1]['rows'].append(r)
    else:
        streets.append({'sn': r[0], 'a': alnum(r[0]), 'display': r[1], 'rows': [r]})

def key_of(a, n):
    return a[:n].ljust(2, '_')

shards = {}
def build(items, n):
    """items all share the same first n characters. Keep them in one shard if small enough; otherwise streets named
    exactly like the key stay here and longer names move into child shards keyed one character deeper."""
    key = key_of(items[0]['a'], n)
    if sum(len(s['rows']) for s in items) <= MAX or all(len(s['a']) <= n for s in items):
        shards[key] = items
        return
    exact = [s for s in items if len(s['a']) <= n]
    if exact:
        shards[key] = exact
    groups = {}
    for s in items:
        if len(s['a']) > n:
            groups.setdefault(key_of(s['a'], n + 1), []).append(s)
    for g in groups.values():
        build(g, n + 1)

top = {}
for s in streets:
    top.setdefault(key_of(s['a'], 2), []).append(s)
for g in top.values():
    build(g, 2)

# every street must be reachable: its shard key is a prefix of its name and the longest such key
keys = set(shards)
for k, items in shards.items():
    for s in items:
        a = s['a'].ljust(2, '_')
        longest = max((a[:i] for i in range(2, len(a) + 1) if a[:i] in keys), key=len)
        assert longest == k, (s['sn'], k, longest)

if os.path.exists(out):
    shutil.rmtree(out)
os.makedirs(f"{out}/s")
total_bytes = 0
biggest = (0, '')
for k, items in shards.items():
    cities, cidx = [], {}
    obj = {}
    for s in items:
        rs = []
        for (_, _, number, prefix, suffix, city, zipc, state, lon, lat) in s['rows']:
            if city not in cidx:
                cidx[city] = len(cities); cities.append(city)
            extra = f"{prefix or ''}|{suffix or ''}" if (prefix or suffix) else ''
            rs.append([number, extra, cidx[city], zipc, round(lon, 5), round(lat, 5)])
        obj[s['sn']] = {'d': s['display'], 'r': rs}
    payload = json.dumps({'cities': cities, 'state': 'MN', 'streets': obj}, separators=(',', ':')).encode()
    gz = gzip.compress(payload, 9)
    open(f"{out}/s/{k}.json.gz", 'wb').write(gz)
    total_bytes += len(gz)
    if len(gz) > biggest[0]:
        biggest = (len(gz), k)
json.dump({'keys': sorted(shards)}, open(f"{out}/manifest.json", 'w'))
print(f"{len(shards)} shards, {total_bytes/1e6:.1f} MB gz total, biggest {biggest[1]} = {biggest[0]/1e3:.0f} KB")
