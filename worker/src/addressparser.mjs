// addressparser: split a postal address into labelled components, in the browser or Node.
//
//   import { AddressParser } from "./addressparser.mjs";
//   const parser = await AddressParser.load({ wasm: "addressparser.wasm", model: "model.bin" });
//   parser.parse("10 Downing Street, London SW1A 2AA");
//   // [{label: "house_number", value: "10", start: 0, end: 2}, ...]
//   parser.parseMap("10 Downing Street, London SW1A 2AA");
//   // {house_number: "10", street: "Downing Street", city: "London", postcode: "SW1A 2AA"}
//
// `wasm` and `model` may each be a URL (string or URL, fetched), a Response, or the bytes
// (ArrayBuffer / Uint8Array; in Node read them with fs.readFile). Offsets are JavaScript
// string indices, so text.slice(start, end) === value.

const enc = new TextEncoder();
const dec = new TextDecoder();

async function bytesOf(src, onProgress) {
  if (src instanceof Uint8Array) return src;
  if (src instanceof ArrayBuffer) return new Uint8Array(src);
  const res = src instanceof Response ? src : await fetch(src);
  if (!res.ok) throw new Error(`addressparser: ${res.url || src}: HTTP ${res.status}`);
  const total = +res.headers.get("content-length") || 0;
  if (!onProgress || !res.body) return new Uint8Array(await res.arrayBuffer());
  const reader = res.body.getReader(), parts = [];
  let got = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    parts.push(value);
    got += value.length;
    onProgress(got, total);
  }
  const out = new Uint8Array(got);
  let o = 0;
  for (const p of parts) { out.set(p, o); o += p.length; }
  return out;
}

// code point offset -> UTF-16 index, for each code point boundary of text
function utf16Index(text) {
  const idx = [0];
  let i = 0;
  for (const ch of text) { i += ch.length; idx.push(i); }
  return idx;
}

export class AddressParser {
  #x;

  constructor(exports) { this.#x = exports; }

  /** Load the wasm runtime and a model. `onProgress(bytesReceived, bytesTotal)` reports the model download. */
  static async load({ wasm = new URL("addressparser.wasm", import.meta.url), model, onProgress } = {}) {
    if (!model) throw new Error("addressparser: pass {model: url-or-bytes}");
    const [w, m] = await Promise.all([bytesOf(wasm), bytesOf(model, onProgress)]);
    const { instance } = await WebAssembly.instantiate(w, {});
    const x = instance.exports;
    const p = x.ap_alloc(m.length);
    new Uint8Array(x.memory.buffer, p, m.length).set(m);
    const err = x.ap_load(p, m.length);
    x.ap_free(p, m.length);
    if (err) throw new Error("addressparser: " + dec.decode(new Uint8Array(x.memory.buffer, x.ap_out_ptr(), err)));
    return new AddressParser(x);
  }

  #raw(text) {
    const x = this.#x, b = enc.encode(text), p = x.ap_alloc(Math.max(1, b.length));
    new Uint8Array(x.memory.buffer, p, b.length).set(b);
    const n = x.ap_parse(p, b.length);
    x.ap_free(p, Math.max(1, b.length));
    return JSON.parse(dec.decode(new Uint8Array(x.memory.buffer, x.ap_out_ptr(), n)));
  }

  /** Components in input order: [{label, value, start, end}]. */
  parse(text) {
    const idx = utf16Index(text);
    return this.#raw(text).components.map(([label, value, s, e]) => ({ label, value, start: idx[s], end: idx[e] }));
  }

  /**
   * Addresses and phone numbers found anywhere in a long text (a web page, an email), in
   * order: [{kind: "address"|"phone", text, start, end, score, components: [{label, value,
   * start, end}]}]. Offsets are string indices into the text. Address matches scoring below
   * minScore are dropped; score is null for phone numbers.
   */
  extract(text, { minScore = 0.5 } = {}) {
    const x = this.#x, b = enc.encode(text), p = x.ap_alloc(Math.max(1, b.length));
    new Uint8Array(x.memory.buffer, p, b.length).set(b);
    const n = x.ap_extract(p, b.length, minScore);
    x.ap_free(p, Math.max(1, b.length));
    const r = JSON.parse(dec.decode(new Uint8Array(x.memory.buffer, x.ap_out_ptr(), n)));
    if (r.error) throw new Error("addressparser: " + r.error);
    const idx = utf16Index(text);
    return r.matches.map(([kind, t, s, e, score, comps]) => ({
      kind, text: t, start: idx[s], end: idx[e], score,
      components: comps.map(([label, value, cs, ce]) => ({ label, value, start: idx[cs], end: idx[ce] })),
    }));
  }

  /** {label: value}; a repeated label's values are joined with a space. */
  parseMap(text) {
    const m = {};
    for (const { label, value } of this.parse(text)) m[label] = label in m ? m[label] + " " + value : value;
    return m;
  }

  /**
   * Probability (0..1) that the text contains an address, or null if the model has no
   * address-score head. Words that are not part of an address are also left out of parse().
   */
  addressScore(text) {
    return this.#raw(text).score ?? null;
  }

  /** Components plus each token's top three tags with probabilities, for debugging. */
  explain(text) {
    const idx = utf16Index(text), r = this.#raw(text);
    return {
      score: r.score ?? null,
      components: r.components.map(([label, value, s, e]) => ({ label, value, start: idx[s], end: idx[e] })),
      tokens: r.tokens.map(([s, e, top]) => ({
        text: text.slice(idx[s], idx[e]), start: idx[s], end: idx[e],
        tags: top.map(([tag, p]) => ({ tag, p })),
      })),
    };
  }
}

// ---------------------------------------------------------------------------------------
// node-postal compatibility. node-postal loads synchronously at require time; here load once:
//
//   // before: const postal = require("node-postal");
//   import { loadPostal } from "./addressparser.mjs";
//   const postal = await loadPostal({ model: "model.bin" });
//   postal.parser.parse_address("781 Franklin Ave Crown Heights Brooklyn NY 11216");
//   // [{ value: "781", component: "house_number" }, { value: "franklin ave", component: "road" }, ...]
//
// Values are lowercased with whitespace collapsed and labels use libpostal's names.

const LIBPOSTAL_LABEL = {
  name: "house", house_number: "house_number", street: "road", unit: "unit", district: "suburb",
  city: "city", region: "state", postcode: "postcode", country: "country",
};

/** Our components as libpostal-style [{value, component}]. */
export function toLibpostal(components) {
  // labels libpostal doesn't have (phone) are left out
  return components.filter(({ label }) => label in LIBPOSTAL_LABEL).map(({ label, value }) => ({
    value: value.split(/\s+/).filter(Boolean).join(" ").toLowerCase(),
    component: LIBPOSTAL_LABEL[label] || "house",
  }));
}

/** Load a parser and wrap it in node-postal's shape: { parser: { parse_address } }. */
export async function loadPostal(options) {
  const parser = await AddressParser.load(options);
  return {
    parser: {
      // options ({language, country}) are accepted and ignored: the model is multilingual
      parse_address: (address, _options) => toLibpostal(parser.parse(String(address))),
    },
  };
}
