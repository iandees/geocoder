// R2 reads for the Worker, with the colo's Cache API in front of them.
//
// An R2 range read costs 200-400 ms; a Cache API hit in the same colo is a few ms. Blocks are immutable per object, so they are
// cached for a long time under a synthetic URL that holds the R2 key, the object's etag and the byte range:
//   https://r2-cache.invalid/<CACHE_EPOCH>/<r2 key>/<etag>/<offset>-<length>
// The etag is the version. It is learned when a blob is opened (the open's suffix read returns it at no extra cost) and every
// later read of that blob uses it, so a blob overwritten in place has new etag, hence new cache keys, and old entries are never
// served for it. The open itself (the suffix read with the trailer and index, which is where the etag comes from) and the model
// are cached too, but only for OPEN_TTL seconds, under keys without an etag. As a guard, a block read from R2 also carries `onlyIf: {etagMatches}`; if the object changed since it was
// opened the read fails with StaleBlobError and index.js drops its opened blobs so the next request opens them again.
//
// Entries hold the bytes exactly as stored in R2 (gzip'd blocks, never decoded here), as application/octet-stream without a
// Content-Encoding so the runtime does not touch them.
//
// The Cache API is per colo and best effort: any failure (no `caches`, match or put throwing, a short body) is a miss and the
// read goes to R2. Puts happen in ctx.waitUntil after the response.
//
// Rule that applies here as in blob.js and index.js: the Workers runtime ties a promise to the request that created it. Nothing
// in this file keeps a promise at module level, and a read is never shared between requests. The per-request state (ctx and
// counters) travels in AsyncLocalStorage, because blob readers are built once per isolate but are used by many requests.
import { AsyncLocalStorage } from 'node:async_hooks';
import { countRead } from './meter.js';

export const CACHE_NAME = 'addressgeocoder-r2-v1';
const ORIGIN = 'https://r2-cache.invalid';
const BLOCK_TTL = 31536000; // blocks are immutable for a given etag
// Opens (trailer + index) and the model have no etag in their key, so they expire quickly: an object overwritten in place is
// picked up within this many seconds, at the cost of one R2 read of each per colo per period.
const OPEN_TTL = 300;
const MODEL_KEY = 'model.bin';

const als = new AsyncLocalStorage();

/** Per-request counters and the execution context. Run the request's work inside withRequest(). */
export function newRequestStats(ctx) {
  return { ctx, r2ms: 0, r2n: 0, blockReads: 0, edgems: 0, edgeHits: 0 };
}
export const withRequest = (stats, fn) => als.run(stats, fn);
const current = () => als.getStore() ?? null;
export const requestStats = () => als.getStore() ?? newRequestStats(null);

export class StaleBlobError extends Error {}
export class MissingObjectError extends Error {}

// R2 keys whose next open (or model read) must skip the cache: set when a block read finds the object changed. Strings only.
const refresh = new Set();
let staleSeen = false;
/** True once, after a stale blob was detected: the caller drops its opened blobs so they are reopened. */
export function takeStale() {
  const s = staleSeen;
  staleSeen = false;
  return s;
}

const cacheOk = () => typeof caches !== 'undefined';
const encode = (key) => key.split('/').map(encodeURIComponent).join('/');

async function edgeGet(url, expectLength) {
  const s = current(), t = Date.now();
  try {
    if (!cacheOk()) return null;
    const res = await (await caches.open(CACHE_NAME)).match(url);
    if (!res) return null;
    const buf = await res.arrayBuffer();
    if (expectLength !== undefined && buf.byteLength !== expectLength) return null;
    if (s) s.edgeHits++;
    return { buf, headers: res.headers };
  } catch { return null; } finally { if (s) s.edgems += Date.now() - t; }
}

function edgePut(url, buf, ttl, extraHeaders = {}) {
  const s = current();
  if (!s || !s.ctx || !cacheOk()) return;
  try {
    s.ctx.waitUntil((async () => {
      try {
        const res = new Response(buf, { headers: { 'Content-Type': 'application/octet-stream', 'Cache-Control': `public, max-age=${ttl}`, ...extraHeaders } });
        await (await caches.open(CACHE_NAME)).put(url, res);
      } catch { /* a failed put only costs a later miss */ }
    })());
  } catch { /* no usable ctx */ }
}

// One R2 read. `kind` 'block' reads count in X-Range-Reads. Returns {buf, etag}, or null when onlyIf did not match.
async function r2Read(env, key, options, kind) {
  const s = current(), t = Date.now();
  try {
    const obj = await env.INDEX.get(key, options);
    if (!obj) throw new MissingObjectError(`${key} missing from R2`);
    if (!obj.body) return null; // the precondition failed: R2 returns the object's metadata only
    return { buf: await obj.arrayBuffer(), etag: obj.etag };
  } finally {
    countRead(); // for the daily budget (meter.js): every read that really went to R2
    if (s) { s.r2ms += Date.now() - t; s.r2n++; if (kind === 'block') s.blockReads++; }
  }
}

/** readRange for openBlob() over the R2 object `key`. One reader per opened blob; it remembers the etag its open saw. */
export function r2Reader(env, key) {
  const epoch = env.CACHE_EPOCH || '0';
  const url = (part) => `${ORIGIN}/${epoch}/${encode(key)}/${part}`;
  let etag = null;
  return async function readRange(range) {
    if (range.suffix !== undefined) {
      // The open is the one step that is not keyed by the etag (it is where the etag comes from), so its entry is short-lived.
      const openUrl = url(`open/${range.suffix}`);
      if (!refresh.has(key)) {
        const hit = await edgeGet(openUrl);
        const cachedEtag = hit && hit.headers.get('X-R2-Etag');
        if (cachedEtag) { etag = cachedEtag; return hit.buf; }
      }
      const r = await r2Read(env, key, { range: { suffix: range.suffix } }, 'open');
      etag = r.etag;
      refresh.delete(key);
      edgePut(openUrl, r.buf, OPEN_TTL, { 'X-R2-Etag': etag });
      return r.buf;
    }
    if (etag === null) throw new Error('read before open');
    const part = `${etag}/${range.offset}-${range.length}`;
    const hit = await edgeGet(url(part), range.length);
    if (hit) return hit.buf;
    const r = await r2Read(env, key, { range: { offset: range.offset, length: range.length }, onlyIf: { etagMatches: etag } }, 'block');
    if (!r) {
      refresh.add(key);
      refresh.add(MODEL_KEY);
      staleSeen = true;
      throw new StaleBlobError(`${key} changed since it was opened`);
    }
    edgePut(url(part), r.buf, BLOCK_TTL);
    return r.buf;
  };
}

/** The parser model (model.bin, 18 MB): the whole object, from the colo cache if it has it (short-lived, like an open). */
export async function readModel(env, key = MODEL_KEY) {
  const modelUrl = `${ORIGIN}/${env.CACHE_EPOCH || '0'}/model/${encode(key)}`;
  if (!refresh.has(key)) {
    const hit = await edgeGet(modelUrl);
    if (hit) return hit.buf;
  }
  const r = await r2Read(env, key, undefined, 'model');
  refresh.delete(key);
  edgePut(modelUrl, r.buf, OPEN_TTL);
  return r.buf;
}
