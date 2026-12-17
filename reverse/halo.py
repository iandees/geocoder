"""Halo assignment: which OTHER blocks must also hold a copy of a point, so that the ONE block whose key range holds a query
point contains every address within R metres of it.

Region of block b = all points whose 48-bit Hilbert key is in [firstk[b], firstk[b+1]). For a point p, the box p +- R (in
degrees, widened for latitude) is sampled on a grid of (m+1)^2 points; each sample falls in a cell of level L, chosen so a
cell is at least 2R/m on a side (so the sample spacing is at most one cell and every cell the box touches is hit). Every block
whose key range overlaps the key range of one of those cells gets a copy of p. A query q within R of p lies in the box, hence in
one of those cells, hence in one of those blocks: correct by construction (conservative: a few extra copies). validate_reverse.mjs
checks the result against brute force.
"""
import numpy as np

from hilbert import F, hilbert

MPD = 111195.0   # metres per degree of latitude


def halo_pairs(lon, lat, own, firstk, R, chunk=4_000_000, m=4):
    """lon, lat: points in key order; own[i]: the block that holds point i; firstk[b]: first key of block b.
    Returns (point_index, block) arrays of halo copies (block != own[point_index]). m=1 is the 2x2-corner version; a larger m
    makes fewer needless copies at more CPU."""
    P, B = [], []
    n = len(lon)
    for c0 in range(0, n, chunk):
        sl = slice(c0, min(n, c0 + chunk))
        lo_, la_ = lon[sl], lat[sl]
        rlat = R / MPD
        rlon = R / (MPD * np.cos(np.radians(np.minimum(89.0, np.abs(la_) + rlat))))
        L = np.minimum(np.floor(np.log2(360.0 * m / (2 * rlon))), np.floor(np.log2(180.0 * m / (2 * rlat)))).astype(np.int64)
        L = np.clip(L, 1, F)
        sh = (2 * (F - L)).astype(np.uint64)
        lows, highs = [], []
        steps = np.linspace(-1, 1, m + 1)
        for sx in steps:
            for sy in steps:
                ck = hilbert(lo_ + sx * rlon, la_ + sy * rlat) >> sh
                lows.append(np.searchsorted(firstk, ck << sh, 'right') - 1)
                highs.append(np.searchsorted(firstk, ((ck + np.uint64(1)) << sh) - np.uint64(1), 'right') - 1)
        lows = np.clip(np.stack(lows), 0, len(firstk) - 1)
        highs = np.clip(np.stack(highs), 0, len(firstk) - 1)
        o = own[sl]
        simple = np.all((lows == o) & (highs == o), axis=0)   # every sample cell lies inside the point's own block
        idx = np.flatnonzero(~simple)
        if len(idx) == 0:
            continue
        lw, hg = lows[:, idx].ravel(), highs[:, idx].ravel()
        pt = np.tile(idx, (m + 1) ** 2)
        cnt = hg - lw + 1                                      # blocks lw..hg all overlap the sample's cell
        ptx = np.repeat(pt, cnt)
        start = np.repeat(lw - np.concatenate([[0], np.cumsum(cnt)[:-1]]), cnt)
        blk = start + np.arange(len(ptx))
        gi = ptx.astype(np.int64) + c0
        pair = np.unique(gi * np.int64(1 << 24) + blk)
        gi, blk = pair >> 24, pair & ((1 << 24) - 1)
        keep = blk != own[gi]
        P.append(gi[keep])
        B.append(blk[keep])
    return np.concatenate(P) if P else np.zeros(0, np.int64), np.concatenate(B) if B else np.zeros(0, np.int64)
