"""Check the Worker returns the same top match as the Python prototype.
usage: parity.py http://localhost:8799 [N]   (needs INDEX_DIR and PARSER_MODEL set, like evaluate.py)"""
import sys, requests, duckdb, statistics, time
import geocoder as g

base = sys.argv[1]; N = int(sys.argv[2]) if len(sys.argv) > 2 else 300
rows = duckdb.connect().execute(f"""select number, street, city, zip from read_parquet('{g.INDEX}/*/data_0.parquet')
    where zip <> '' using sample {N} rows (reservoir, 11)""").fetchall()
qs = []
for n, s, c, z in rows:
    qs += [f"{n} {s}, {c}, MN {z}", f"{n} {g.norm_street(s)} {c.lower()}", f"{n} {s[:max(3,len(s)-3)]}"]
same = diff = py_none = 0; lat = []; bad = []
for q in qs:
    mine = g.geocode(q)[0]
    t = time.time(); r = requests.get(base, params={'q': q}, timeout=30); lat.append((time.time()-t)*1000)
    feats = r.json()['features']
    if mine is None:
        py_none += 1; continue
    if feats and feats[0]['place_name'].lower() == mine['place_name'].lower() or (feats and all(abs(a-b) < 2e-5 for a, b in zip(feats[0]['center'], mine['center']))):
        same += 1
    else:
        diff += 1; bad.append((q, mine['place_name'], feats[0]['place_name'] if feats else None))
print(f"queries {len(qs)}: python hit {same+diff}, worker agrees {same}, differs {diff}, python no-match {py_none}")
for b in bad[:8]: print(' DIFF', b)
lat.sort(); print(f"latency ms p50 {lat[len(lat)//2]:.0f} p95 {lat[int(len(lat)*.95)]:.0f} max {lat[-1]:.0f}")
