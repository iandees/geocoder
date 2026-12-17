"""48-bit Hilbert keys over plain lon/lat: lon [-180, 180) and lat [-90, 90) are each cut into 2^F = 2^24 steps (cells of about
2 m x 1 m in the US). The Worker computes the same key in worker/src/reverse.js (hilbertKey); both must give identical numbers,
which validate_reverse.mjs checks.

Prefix property: key >> 2k is the key of the enclosing cell k levels up, so a cell at level L is the key range
[c << 2(F-L), ((c + 1) << 2(F-L)) - 1]. halo.py uses that.
"""
import numpy as np

F = 24


def grid(lon, lat, f=F):
    n = 1 << f
    ix = np.clip(((np.asarray(lon, dtype=np.float64) + 180.0) / 360.0 * n).astype(np.int64), 0, n - 1)
    iy = np.clip(((np.asarray(lat, dtype=np.float64) + 90.0) / 180.0 * n).astype(np.int64), 0, n - 1)
    return ix, iy


def hilbert_xy(ix, iy, f=F):
    """Standard Hilbert xy2d (Wikipedia), vectorized."""
    x = ix.astype(np.int64).copy()
    y = iy.astype(np.int64).copy()
    n = 1 << f
    d = np.zeros(x.shape, dtype=np.uint64)
    s = n >> 1
    while s > 0:
        rx = (x & s) > 0
        ry = (y & s) > 0
        d += (np.uint64(s) * np.uint64(s)) * ((3 * rx.astype(np.uint64)) ^ ry.astype(np.uint64))
        m = ~ry
        flip = m & rx
        x = np.where(flip, n - 1 - x, x)
        y = np.where(flip, n - 1 - y, y)
        x, y = np.where(m, y, x), np.where(m, x, y)
        s >>= 1
    return d


def hilbert(lon, lat, f=F):
    ix, iy = grid(lon, lat, f)
    return hilbert_xy(ix, iy, f)


def hilbert_decode(d, f=F):
    """Hilbert index (int) -> (lon, lat) of the centre of its cell. Scalar; used for reporting only."""
    n = 1 << f
    x = y = 0
    t = int(d)
    s = 1
    while s < n:
        rx = 1 & (t // 2)
        ry = 1 & (t ^ rx)
        if ry == 0:
            if rx == 1:
                x, y = s - 1 - x, s - 1 - y
            x, y = y, x
        x += s * rx
        y += s * ry
        t //= 4
        s *= 2
    return (x + 0.5) / n * 360.0 - 180.0, (y + 0.5) / n * 180.0 - 90.0


if __name__ == '__main__':
    rng = np.random.default_rng(1)
    lon = rng.uniform(-180, 180, 200000)
    lat = rng.uniform(-90, 90, 200000)
    h = hilbert(lon, lat)
    for k in (1, 5, 12):
        assert np.array_equal(h >> np.uint64(2 * k), hilbert(lon, lat, F - k)), k
    for i in range(200):
        x, y = hilbert_decode(int(h[i]))
        assert abs(x - lon[i]) < 360 / (1 << F) and abs(y - lat[i]) < 180 / (1 << F), (i, x, y, lon[i], lat[i])
    allx, ally = np.meshgrid(np.arange(1 << 10), np.arange(1 << 10))
    hk = hilbert_xy(allx.ravel(), ally.ravel(), 10)
    o = np.argsort(hk)
    assert np.all(np.abs(np.diff(allx.ravel()[o])) + np.abs(np.diff(ally.ravel()[o])) == 1)   # consecutive keys are neighbours
    assert np.array_equal(np.sort(hk), np.arange(1 << 20, dtype=np.uint64))
    print('ok')
