"""Writer for the AGB1 blob container, shared by national/build_blob.py (addresses) and tiger/build_ranges_blob.py (ranges).

Input is a text file of lines sorted by key (bytes), where the key is the first tab-separated field of each line.
write_blob() cuts it into blocks of about block_bytes, each ending at a key boundary (all lines of one key share a block,
so one huge key makes one huge block), gzips them and writes:

  block 0 | block 1 | ... | block N-1 | index | trailer
  index    gzip of JSON {"version": 1, "rows": R, "keys": [first key of each block], "offsets": [N+1 byte offsets]}
           block i is bytes offsets[i] .. offsets[i+1]-1
  trailer  16 bytes: index offset (uint64 LE), index length (uint32 LE), magic "AGB1"

The reader is worker/src/blob.js.
"""
import gzip
import json
import multiprocessing
import struct


def blocks(path, target):
    """Yield (first_key, raw_bytes) for consecutive blocks of about target bytes, each ending at a key boundary."""
    with open(path, 'rb') as f:
        while True:
            buf = f.read(target)
            if not buf:
                return
            buf += f.readline()
            last = buf[buf.rfind(b'\n', 0, len(buf) - 1) + 1:].split(b'\t', 1)[0]
            while True:
                pos = f.tell()
                line = f.readline()
                if not line:
                    break
                if line.split(b'\t', 1)[0] != last:
                    f.seek(pos)
                    break
                buf += line
            yield buf.split(b'\t', 1)[0], buf


def compress(item):
    first, raw = item
    return first, gzip.compress(raw, 6, mtime=0), len(raw), raw.count(b'\n')


def write_index(out, rows, keys, offsets, extra=None):
    """Write the gzipped index and the trailer after the last block (out is positioned at offsets[-1]). `extra` adds keys to
    the index JSON (reverse/build_reverse_blob.py adds "spatial"); the reader ignores keys it does not know. Returns the
    gzipped index length."""
    doc = {'version': 1, 'rows': rows, 'keys': keys, 'offsets': offsets}
    if extra:
        doc.update(extra)
    index = gzip.compress(json.dumps(doc, separators=(',', ':')).encode(), 9, mtime=0)
    out.write(index)
    out.write(struct.pack('<QI4s', offsets[-1], len(index), b'AGB1'))
    return len(index)


def write_blob(lines_path, out_path, block_bytes=262144, procs=8):
    """Write the blob. Returns a dict of stats: rows, blocks, index_bytes, max_gz, max_rows, raw_total, and per block
    block_gz / block_rows / block_keys lists (so callers can report the biggest blocks)."""
    keys, offsets, rows, raw_total, max_gz, max_rows, prev = [], [0], 0, 0, 0, 0, None
    block_rows = []
    with open(out_path, 'wb') as out, multiprocessing.Pool(procs) as pool:
        for first, gz, raw_len, n in pool.imap(compress, blocks(lines_path, block_bytes), chunksize=4):
            assert prev is None or first > prev, (prev, first)   # keys must be strictly increasing across blocks
            prev = first
            keys.append(first.decode('ascii'))                    # the normalizers only emit ASCII
            out.write(gz)
            offsets.append(offsets[-1] + len(gz))
            rows += n
            block_rows.append(n)
            raw_total += raw_len
            max_gz = max(max_gz, len(gz))
            max_rows = max(max_rows, n)
        index = write_index(out, rows, keys, offsets)
    return dict(rows=rows, blocks=len(keys), index_bytes=index, max_gz=max_gz, max_rows=max_rows,
                raw_total=raw_total, block_keys=keys, block_rows=block_rows,
                block_gz=[offsets[i + 1] - offsets[i] for i in range(len(keys))])
