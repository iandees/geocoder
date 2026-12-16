"""Shared constants/helpers for the TIGER address-range interpolation pipeline."""
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))  # reuse the repo's normalize.py (read-only import)
from normalize import norm_street, norm_city, DIRS, TYPES  # noqa: E402,F401

DATA = REPO / 'data'
OA_DIR = DATA / 'us_by_state_v2'  # v2 recovers rows whose region held a source path (e.g. 'us/ok/acog-counties')
OUT_DIR = DATA / 'tiger_interp'
DEFAULT_WORK = Path(os.environ.get(
    'TIGER_WORK', '/private/tmp/claude-501/s/048195673843/scratchpad/tiger_work'))
BASE_URL = 'https://www2.census.gov/geo/tiger'
DEFAULT_YEAR = 2026

STATE_FIPS = {
    'AL': '01', 'AK': '02', 'AZ': '04', 'AR': '05', 'CA': '06', 'CO': '08', 'CT': '09', 'DE': '10',
    'DC': '11', 'FL': '12', 'GA': '13', 'HI': '15', 'ID': '16', 'IL': '17', 'IN': '18', 'IA': '19',
    'KS': '20', 'KY': '21', 'LA': '22', 'ME': '23', 'MD': '24', 'MA': '25', 'MI': '26', 'MN': '27',
    'MS': '28', 'MO': '29', 'MT': '30', 'NE': '31', 'NV': '32', 'NH': '33', 'NJ': '34', 'NM': '35',
    'NY': '36', 'NC': '37', 'ND': '38', 'OH': '39', 'OK': '40', 'OR': '41', 'PA': '42', 'RI': '44',
    'SC': '45', 'SD': '46', 'TN': '47', 'TX': '48', 'UT': '49', 'VT': '50', 'VA': '51', 'WA': '53',
    'WV': '54', 'WI': '55', 'WY': '56', 'AS': '60', 'GU': '66', 'MP': '69', 'PR': '72', 'VI': '78',
}
FIPS_STATE = {v: k for k, v in STATE_FIPS.items()}


def parse_states(arg):
    """'MN,OK' or 'ALL' -> list of 2-letter codes."""
    if arg.upper() == 'ALL':
        return sorted(STATE_FIPS)
    if arg.upper() == 'US':   # 50 states + DC + PR (no other territories)
        return sorted(s for s in STATE_FIPS if s not in ('AS', 'GU', 'MP', 'VI'))
    out = [s.strip().upper() for s in arg.split(',') if s.strip()]
    for s in out:
        if s not in STATE_FIPS:
            raise SystemExit(f'unknown state {s}')
    return out


# --- street-name expansion (TIGER abbreviations -> OA-style long words) -------------------------
LONG_DIR = {'N': 'North', 'S': 'South', 'E': 'East', 'W': 'West',
            'NE': 'Northeast', 'NW': 'Northwest', 'SE': 'Southeast', 'SW': 'Southwest'}
LONG_TYPE = {
    'Ave': 'Avenue', 'St': 'Street', 'Rd': 'Road', 'Dr': 'Drive', 'Ln': 'Lane', 'Ct': 'Court',
    'Cir': 'Circle', 'Trl': 'Trail', 'Blvd': 'Boulevard', 'Pl': 'Place', 'Pkwy': 'Parkway',
    'Hwy': 'Highway', 'Ter': 'Terrace', 'Sq': 'Square', 'Aly': 'Alley', 'Xing': 'Crossing',
    'Hts': 'Heights', 'Pt': 'Point', 'Rdg': 'Ridge', 'Vly': 'Valley', 'Expy': 'Expressway',
    'Fwy': 'Freeway', 'Jct': 'Junction', 'Ctr': 'Center', 'Crk': 'Creek', 'Lk': 'Lake',
    'Mtn': 'Mountain', 'Mt': 'Mount', 'Ft': 'Fort', 'Rte': 'Route', 'Twp': 'Township',
    'Brg': 'Bridge', 'Cv': 'Cove', 'Gdn': 'Garden', 'Gdns': 'Gardens', 'Grv': 'Grove',
    'Hl': 'Hill', 'Hls': 'Hills', 'Holw': 'Hollow', 'Is': 'Island', 'Mdw': 'Meadow',
    'Mdws': 'Meadows', 'Orch': 'Orchard', 'Pass': 'Pass', 'Pk': 'Park', 'Plz': 'Plaza',
    'Rnch': 'Ranch', 'Rdg': 'Ridge', 'Riv': 'River', 'Spg': 'Spring', 'Spgs': 'Springs',
    'Vw': 'View', 'Vlg': 'Village', 'Wds': 'Woods', 'Byp': 'Bypass', 'Cres': 'Crescent',
}


def expand_street(fullname):
    """'W 109th St' -> 'West 109th Street'; 'St Croix Trl' -> 'Saint Croix Trail'.
    Only token-level, context-free expansion. A trailing/other 'St' is Street; a leading 'St' followed by
    more words is Saint. 'N'/'S'/'E'/'W' at the very end of a name are directionals too (Johnson Ave S).
    Everything else (route names like 'State Rte 5', 'Co Rd 10', 'US Hwy 12') is left as TIGER wrote it,
    apart from the type word; norm_street() maps both spellings to the same key."""
    if not fullname:
        return ''
    toks = fullname.split()
    out = []
    for i, t in enumerate(toks):
        last = i == len(toks) - 1
        if t == 'St' and i == 0 and len(toks) > 1:
            out.append('Saint')
        elif t in LONG_DIR:
            out.append(LONG_DIR[t])
        elif t in LONG_TYPE and not (t in ('Mt', 'Ft') and last):
            out.append(LONG_TYPE[t])
        else:
            out.append(t)
    return ' '.join(out)


def ensure_spatial(con):
    try:
        con.execute('load spatial')
    except Exception:
        con.execute('install spatial')
        con.execute('load spatial')
