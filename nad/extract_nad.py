"""Stream the NAD text file out of its (Deflate64) zip and turn it into parquet, one chunk of lines at a time.

usage (from the addressgeocoder repo root):
  uv run --no-project --with zipfile-inflate64 python -I nad/extract_nad.py <TXT.zip> <member, e.g. TXT/NAD_r24.txt> \
      <work dir for chunks> <output dir for parquet>

Each chunk of CHUNK_LINES lines gets the header line prepended, is converted by DuckDB using nad/extract_nad.sql,
then deleted, so disk and memory stay flat. Chunks split on physical lines, so a record with an embedded newline inside
a quoted field that straddles a chunk boundary is dropped by the CSV reader's ignore_errors (rare; check the counts).
Output: <output dir>/part_00000.parquet, part_00001.parquet, ...  Restartable: existing parts are skipped.
"""
import os
import subprocess
import sys
import zipfile_inflate64 as zipfile

CHUNK_LINES = 2_000_000
READ_BLOCK = 8 * 1024 * 1024

zip_path, member, work_dir, out_dir = sys.argv[1:5]
here = os.path.dirname(os.path.abspath(__file__))
template = open(os.path.join(here, 'extract_nad.sql'), encoding='utf-8').read()
os.makedirs(work_dir, exist_ok=True)
os.makedirs(out_dir, exist_ok=True)


def convert(chunk_path, out_path):
    sql = template.replace('{chunk}', chunk_path).replace('{out}', out_path)
    subprocess.run(['duckdb', '-no-agent', '-c', sql], check=True, capture_output=True, text=True)


def main():
    part = 0
    header = None
    lines = []
    carry = b''
    with zipfile.ZipFile(zip_path) as z, z.open(member) as f:
        while True:
            block = f.read(READ_BLOCK)
            if block:
                data = carry + block
                pieces = data.split(b'\n')
                carry = pieces.pop()  # last piece may be an incomplete line
            else:
                pieces = [carry] if carry else []
                carry = b''
            for line in pieces:
                if header is None:
                    header = line + b'\n'  # keeps a UTF-8 BOM if present; DuckDB handles it
                    continue
                lines.append(line)
                if len(lines) >= CHUNK_LINES:
                    part = flush(header, lines, part)
                    lines = []
            if not block:
                break
    if lines:
        part = flush(header, lines, part)
    print(f'done: {part} parts', flush=True)


def flush(header, lines, part):
    out_path = os.path.join(out_dir, f'part_{part:05d}.parquet')
    if not os.path.exists(out_path):
        chunk_path = os.path.join(work_dir, f'chunk_{part:05d}.csv')
        with open(chunk_path, 'wb') as c:
            c.write(header)
            c.write(b'\n'.join(lines))
            c.write(b'\n')
        convert(chunk_path, out_path + '.tmp')
        os.replace(out_path + '.tmp', out_path)
        os.remove(chunk_path)
    print(f'part {part} ({len(lines)} lines)', flush=True)
    return part + 1


main()
