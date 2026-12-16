// Load the addressparser (openaddresses/extracter) model into its wasm module.
import { AddressParser } from './addressparser.mjs';

/** wasmModule: a compiled WebAssembly.Module. model: Uint8Array of model.bin. */
export async function loadParser(wasmModule, model) {
  const { exports: x } = await WebAssembly.instantiate(wasmModule, {});
  const p = x.ap_alloc(model.length);
  new Uint8Array(x.memory.buffer, p, model.length).set(model);
  const err = x.ap_load(p, model.length);
  x.ap_free(p, model.length);
  if (err) throw new Error('addressparser: ' + new TextDecoder().decode(new Uint8Array(x.memory.buffer, x.ap_out_ptr(), err)));
  return new AddressParser(x);
}
