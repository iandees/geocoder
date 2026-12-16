"""Download TIGER/Line ADDRFEAT county zips (+ the state PLACE zip) from census.gov.

usage: uv run python -I tiger/download.py --states MN,OK [--year 2026] [--workers 4] [--work DIR]

Layout: <work>/raw/<year>/<STATE>/tl_<year>_<FIPS5>_addrfeat.zip and <work>/raw/<year>/<STATE>/place/...
Restartable: finished files are skipped; partial downloads use a .part suffix and are renamed on success.
Polite: default 4 parallel connections, retries with backoff.
"""
import argparse
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import BASE_URL, DEFAULT_WORK, DEFAULT_YEAR, STATE_FIPS, parse_states  # noqa: E402

UA = 'tiger-addrfeat-download/0.1'


def fetch_text(url):
    for k in range(8):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode('utf-8', 'replace')
        except Exception:  # noqa: BLE001
            if k == 7:
                raise
            time.sleep(20 * (k + 1))


def fetch_file(url, dest: Path, tries=8):
    if dest.exists() and dest.stat().st_size > 1024:
        return 'skip'
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + '.part')
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=120) as r, open(part, 'wb') as f:
                while chunk := r.read(1 << 20):
                    f.write(chunk)
            with open(part, 'rb') as f:
                if f.read(2) != b'PK':   # census.gov sometimes answers 200 with a "Request Rejected" HTML page
                    raise ValueError('not a zip file')
            part.rename(dest)
            time.sleep(0.5)   # spread requests out
            return 'ok'
        except Exception as e:  # noqa: BLE001
            if k == tries - 1:
                return f'FAIL {e}'
            wait = 2 ** (k + 1)
            if getattr(e, 'code', None) in (429, 503):   # rate limited: honor Retry-After, else back off harder
                try:
                    wait = max(wait, int(e.headers.get('Retry-After', 0)))
                except (TypeError, ValueError):
                    pass
                wait = max(wait, 15 * (k + 1))
            time.sleep(wait)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--states', required=True, help="'MN,OK' or ALL")
    ap.add_argument('--year', type=int, default=DEFAULT_YEAR)
    ap.add_argument('--workers', type=int, default=4, help='parallel downloads, at most 6 (be polite to census.gov)')
    ap.add_argument('--work', type=Path, default=DEFAULT_WORK)
    ap.add_argument('--raw', type=Path, default=None,
                    help='download root (default <work>/raw); files go to <raw>/<year>/<ST>/')
    a = ap.parse_args()
    a.workers = max(1, min(a.workers, 6))
    raw_root = a.raw if a.raw else a.work / 'raw'
    states = parse_states(a.states)
    y = a.year
    listing = fetch_text(f'{BASE_URL}/TIGER{y}/ADDRFEAT/')
    files = sorted(set(re.findall(rf'tl_{y}_(\d{{5}})_addrfeat\.zip', listing)))
    if not files:
        raise SystemExit(f'no ADDRFEAT files listed for TIGER{y}')
    jobs = []
    for st in states:
        fips = STATE_FIPS[st]
        root = raw_root / str(y) / st
        for c in files:
            if c.startswith(fips):
                jobs.append((f'{BASE_URL}/TIGER{y}/ADDRFEAT/tl_{y}_{c}_addrfeat.zip',
                             root / f'tl_{y}_{c}_addrfeat.zip'))
        jobs.append((f'{BASE_URL}/TIGER{y}/PLACE/tl_{y}_{fips}_place.zip',
                     root / 'place' / f'tl_{y}_{fips}_place.zip'))
    print(f'{len(jobs)} files, {a.workers} workers', flush=True)
    bad = 0
    with ThreadPoolExecutor(a.workers) as ex:
        for i, ((url, dest), res) in enumerate(zip(jobs, ex.map(lambda j: fetch_file(*j), jobs)), 1):
            if res.startswith('FAIL'):
                bad += 1
                print(url, res, flush=True)
            if i % 50 == 0:
                print(f'{i}/{len(jobs)}', flush=True)
    print(f'done, {bad} failures')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
