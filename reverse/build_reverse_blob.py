"""Build the reverse-geocoding blob: every address, ordered by a 48-bit Hilbert key over lon/lat, with a halo around each block.

usage (from the addressgeocoder repo root):
  uv run --no-project --with duckdb --with numpy --with pyarrow python -I reverse/build_reverse_blob.py [--index data/national_index_v2]
        [--out data/reverse.agb] [--block-bytes 262144] [--halo-m 150] [--states ALL|MN,WY] [--procs 10]

Input: the deduped per-state parquet files from national/build_national.py (the same input as national/build_blob.py). The output
is ONE blob for the whole US, not per state. Peak RAM is about 23 GB for the whole US (all row text is held in memory, 8.3 GB),
the build takes about 10 minutes; no scratch files are written. --states MN,WY builds a small test blob.

Row (a line of the block, tab-separated):
  hkey \t housenumber \t street \t city \t state \t zip \t lon \t lat \t src \n
  hkey         12 lowercase hex digits: the Hilbert index of (lon, lat) on a 2^24 x 2^24 grid over lon [-180, 180), lat [-90, 90)
               (reverse/hilbert.py, worker/src/reverse.js). Fixed width, so string order is numeric order.
  housenumber  always present, in the forward blob's form: prefix + number [+ " " + suffix], lowercase, e.g. "350", "350 b", "n20 w29504"
  street, city as the source spelled them; zip as stored; src 0 = OpenAddresses, 1 = NAD (as in addresses.agb)
  (units are not stored: build_national.py ignores them, so the forward blob has none either)

File layout: the AGB1 container of national/agb.py, with these differences from addresses.agb:
  - the index keys are hkeys, not address keys: keys[i] is the first (lowest) hkey of block i, and the REGION of block i is every
    point whose key is in [keys[i], keys[i+1]) (the last block's region runs to the end of the key space; keys below keys[0] belong to
    block 0)
  - the index JSON has one more member, "spatial": {"curve": "hilbert", "bits": 24, "halo_m": R}, which readers use to check the
    format; the container magic and trailer are unchanged (AGB1), and a reader that ignores "spatial" still opens the file
  - block i = gzip of its OWN rows (hkey order), then its HALO rows: a copy of every address within R metres of the block's region
    (reverse/halo.py). Halo rows are not in key order and a row is never both own and halo in the same block. Because of the halo, one
    block read answers a query for the nearest address within R metres of any point in the block's region, exactly.
  - blocks are cut after about --block-bytes of own rows (before the halo), never inside one hkey. Halo rows add about 27% (R = 150 m).
"""
import argparse
import gzip
import json
import multiprocessing as mp
import os
import struct
import sys
import time

import duckdb
import numpy as np
import pyarrow as pa

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, here)                      # -I does not add the script's directory
sys.path.insert(0, os.path.join(here, '..', 'national'))
from agb import write_index  # noqa: E402  (index + trailer, shared with the other builders)
from halo import halo_pairs  # noqa: E402
from hilbert import hilbert, hilbert_decode  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument('--index', default='data/national_index_v2')
ap.add_argument('--out', default='data/reverse.agb')
ap.add_argument('--block-bytes', type=int, default=262144)
ap.add_argument('--halo-m', type=float, default=150)
ap.add_argument('--halo-div', type=int, default=4, help='halo precision: higher = fewer needless copies, more CPU (see halo.py)')
ap.add_argument('--states', default='ALL', help='comma-separated subset, for small test blobs')
ap.add_argument('--procs', type=int, default=10)
args = ap.parse_args()
t0 = time.time()


def log(*a):
    print(f'[{time.time() - t0:5.0f}s]', *a, flush=True)


G = {}


def gather(i):
    """gzip of block i: its own rows (key order), then its halo copies (key order). Returns (gz, raw length, own rows, halo rows)."""
    s, e = G['starts'][i], G['starts'][i + 1]
    perm, off, data, key = G['perm'], G['off'], G['data'], G['key']
    parts = []
    for p in perm[s:e]:
        parts.append(b'%012x\t' % int(key[p]))
        parts.append(data[off[p]:off[p + 1]])
        parts.append(b'\n')
    hs, he = G['hstart'][i], G['hstart'][i + 1]
    for p in G['hpts'][hs:he]:
        parts.append(b'%012x\t' % int(key[p]))
        parts.append(data[off[p]:off[p + 1]])
        parts.append(b'\n')
    raw = b''.join(parts)
    return gzip.compress(raw, 6, mtime=0), len(raw), e - s, he - hs


def load(states):
    """Row text (everything after the hkey) as one bytes buffer with offsets, plus lon and lat arrays."""
    con = duckdb.connect()
    con.execute("set threads=10; set memory_limit='12GB'")
    clean = lambda c: f"regexp_replace(coalesce({c}, ''), '[\\t\\n\\r]', ' ', 'g')"
    datas, offs, lons, lats, base = [], [], [], [], 0
    for st in states:
        t = con.sql(f"""select lon, lat, concat_ws(chr(9),
              coalesce(prefix, '') || number::varchar || case when coalesce(suffix, '') <> '' then ' ' || suffix else '' end,
              {clean('street')}, {clean('city')}, state, coalesce(zip, ''), lon::varchar, lat::varchar, src::varchar) as line
            from read_parquet('{args.index}/state={st}/data.parquet')""").to_arrow_table()
        col = t.column('line').combine_chunks().cast(pa.large_string())
        bufs = col.buffers()
        o = np.frombuffer(bufs[1], dtype=np.int64, count=len(col) + 1, offset=col.offset * 8)
        datas.append(np.frombuffer(bufs[2], dtype=np.uint8)[o[0]:o[-1]].copy())
        offs.append(o[:-1] - o[0] + base)
        base += int(o[-1] - o[0])
        lons.append(t.column('lon').to_numpy())
        lats.append(t.column('lat').to_numpy())
    data = np.concatenate(datas).tobytes()
    off = np.concatenate(offs + [np.array([base])])
    return data, off, np.concatenate(lons), np.concatenate(lats)


if __name__ == '__main__':
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    if args.states == 'ALL':
        states = sorted(p[6:] for p in os.listdir(args.index) if p.startswith('state='))
    else:
        states = [s.strip().upper() for s in args.states.split(',')]
    data, off, lon, lat = load(states)
    n = len(lon)
    log('rows', n, 'text', round(len(data) / 1e9, 2), 'GB')

    key = np.empty(n, dtype=np.uint64)
    for i in range(0, n, 10_000_000):
        key[i:i + 10_000_000] = hilbert(lon[i:i + 10_000_000], lat[i:i + 10_000_000])
    perm = np.argsort(key, kind='stable')
    sk = key[perm]

    # cut blocks: about block_bytes of own rows each (12 hex + tab + newline per row on top of the text), never inside one key
    rawlen = (off[1:] - off[:-1] + 14)[perm]
    cum = np.cumsum(rawlen)
    starts = [0]
    s = 0
    while s < n:
        e = min(int(np.searchsorted(cum, (cum[s - 1] if s else 0) + args.block_bytes, 'left')), n - 1)
        e = int(np.searchsorted(sk, sk[e], 'right'))
        starts.append(e)
        s = e
    starts = np.array(starts, dtype=np.int64)
    nb = len(starts) - 1
    assert nb < (1 << 24)
    own = np.repeat(np.arange(nb), np.diff(starts))
    firstk = sk[starts[:-1]]
    log('blocks', nb)

    hp, hb = halo_pairs(lon[perm], lat[perm], own, firstk, args.halo_m, m=args.halo_div)   # point positions are in sorted order
    o = np.lexsort((hp, hb))
    hp, hb = hp[o], hb[o]
    hstart = np.searchsorted(hb, np.arange(nb + 1))
    log('halo copies', len(hp), f'{100 * len(hp) / n:.2f}% of rows')
    del lon, lat, own, rawlen, cum, o, hb

    G.update(starts=starts, perm=perm, off=off, data=data, key=key, hpts=perm[hp], hstart=hstart)
    offsets, raw_total, gzs, raws, halos = [0], 0, [], [], []
    with open(args.out, 'wb') as out, mp.get_context('fork').Pool(args.procs) as pool:
        for gz, rl, _, nh in pool.imap(gather, range(nb), chunksize=16):
            out.write(gz)
            offsets.append(offsets[-1] + len(gz))
            raw_total += rl
            gzs.append(len(gz))
            raws.append(rl)
            halos.append(nh)
        index_bytes = write_index(out, int(n), [f'{int(k):012x}' for k in firstk], offsets,
                                  {'spatial': {'curve': 'hilbert', 'bits': 24, 'halo_m': args.halo_m}})
    gzs, raws = np.array(gzs), np.array(raws)
    worst = []
    for b in np.argsort(-gzs)[:10]:
        lo, la = hilbert_decode(int(firstk[b]))
        worst.append(dict(block=int(b), gz=int(gzs[b]), raw=int(raws[b]), own_rows=int(starts[b + 1] - starts[b]), halo_rows=int(halos[b]),
                          first_key=f'{int(firstk[b]):012x}', lon=round(lo, 5), lat=round(la, 5)))
    stats = dict(rows=int(n), blocks=int(nb), halo_m=args.halo_m, block_bytes=args.block_bytes, halo_copies=int(len(hp)),
                 file_bytes=os.path.getsize(args.out), raw_bytes=int(raw_total), index_gz_bytes=index_bytes,
                 block_gz_p50=float(np.percentile(gzs, 50)), block_gz_p90=float(np.percentile(gzs, 90)), block_gz_max=int(gzs.max()),
                 block_raw_max=int(raws.max()), largest_blocks=worst, secs=round(time.time() - t0))
    log(json.dumps({k: v for k, v in stats.items() if k != 'largest_blocks'}))
    with open(args.out + '.stats.json', 'w') as f:
        json.dump(stats, f, indent=1)
