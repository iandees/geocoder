"""Compare the prototype with the Census geocoder on sampled real Minnesota addresses (truth = the OpenAddresses point).

usage: evaluate.py N   (queries Census's public geocoder: ~N*3 requests, 4 at a time)
Variants: full (number street, city, MN zip) / nozip (number street, city MN) / loose (lowercase, abbreviated, no state)
"""
import sys, random, math, json, time, requests
from concurrent.futures import ThreadPoolExecutor
import duckdb
import geocoder as g

N = int(sys.argv[1]) if len(sys.argv) > 1 else 200
random.seed(7)
con = duckdb.connect()
rows = con.execute(f"""select number, street, city, zip, lon, lat from read_parquet('{g.INDEX}/*/data_0.parquet')
    where zip <> '' and prefix = '' and suffix = '' using sample {N} rows (reservoir, 7)""").fetchall()

def variants(r):
    number, street, city, zipc, lon, lat = r
    return {
        'full': f"{number} {street}, {city}, MN {zipc}",
        'nozip': f"{number} {street}, {city} MN",
        'loose': f"{number} {g.norm_street(street)} {city.lower()}",
    }

def dist_m(a, b):
    dx = (a[0]-b[0]) * 111320 * math.cos(math.radians(a[1])); dy = (a[1]-b[1]) * 110540
    return math.hypot(dx, dy)

def census(q):
    for _ in range(3):
        try:
            r = requests.get("https://geocoding.geo.census.gov/geocoder/locations/onelineaddress",
                             params={"address": q, "benchmark": "Public_AR_Current", "format": "json"}, timeout=15)
            m = r.json()['result']['addressMatches']
            return [m[0]['coordinates']['x'], m[0]['coordinates']['y']] if m else None
        except Exception:
            time.sleep(1)
    return 'error'

jobs = [(i, k, q) for i, r in enumerate(rows) for k, q in variants(r).items()]
t = time.time()
with ThreadPoolExecutor(4) as ex:
    cen = list(ex.map(lambda j: census(j[2]), jobs))
print(f"census calls done in {time.time()-t:.0f}s")

stats = {}
for (i, k, q), c in zip(jobs, cen):
    truth = [rows[i][4], rows[i][5]]
    mine = g.geocode(q)[0]
    s = stats.setdefault(k, {'n': 0, 'mine_hit': 0, 'mine_ok': 0, 'cen_hit': 0, 'cen_ok': 0, 'cen_err': 0})
    s['n'] += 1
    if c == 'error': s['cen_err'] += 1
    if mine:
        s['mine_hit'] += 1; s['mine_ok'] += dist_m(mine['center'], truth) < 100
    if c and c != 'error':
        s['cen_hit'] += 1; s['cen_ok'] += dist_m(c, truth) < 100
print("hit = returned a match; ok = within 100 m of the OpenAddresses point")
for k, s in stats.items():
    n = s['n']
    print(f"{k:6} n={n}  mine: hit {s['mine_hit']/n:.0%} ok {s['mine_ok']/n:.0%}   census: hit {s['cen_hit']/n:.0%} ok {s['cen_ok']/n:.0%} (errors {s['cen_err']})")
