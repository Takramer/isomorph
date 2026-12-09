// Isomorph Node worker. Loads one target once, then serves calls.
// Protocol: JSON lines over two dedicated pipe fds named in ISOMORPH_FDS.
// stdin/stdout/stderr belong to the target code and never carry protocol,
// so a stray console.log in the code under test cannot corrupt a result.
//
// Codec mirrors isomorph/codec.py exactly.

import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { createRequire } from "node:module";
import { StringDecoder } from "node:string_decoder";

const SAFE_INT = Number.MAX_SAFE_INTEGER;
const MAX_DEPTH = 64;
const UNDEF = { $undefined: 1 };

// ---------------------------------------------------------------- encode
function canonicalKey(enc) {
  return JSON.stringify(sortKeys(enc));
}
function sortKeys(v) {
  if (Array.isArray(v)) return v.map(sortKeys);
  if (v && typeof v === "object") {
    const o = {};
    for (const k of Object.keys(v).sort()) o[k] = sortKeys(v[k]);
    return o;
  }
  return v;
}

function encodeNumber(x) {
  if (Number.isNaN(x)) return { $float: "nan" };
  if (x === Infinity) return { $float: "inf" };
  if (x === -Infinity) return { $float: "-inf" };
  if (x === 0 && 1 / x < 0) return { $float: "-0" };
  // Past 2^53 an integral Number is a double, not an exact integer: tag it so Python
  // decodes a float (1152921504606847000 must not read back as a different exact int).
  if (Number.isInteger(x) && Math.abs(x) > SAFE_INT) return { $float: String(x) };
  return x;
}

function encode(v, depth = 0, seen = new Set()) {
  if (depth > MAX_DEPTH) return { $repr: "<max depth>" };
  if (v === undefined) return UNDEF;
  if (v === null || typeof v === "boolean" || typeof v === "string") return v;
  if (typeof v === "number") return encodeNumber(v);
  if (typeof v === "bigint") return { $bigint: v.toString() };
  if (typeof v === "symbol") return { $repr: v.toString() };
  if (typeof v === "function") return { $repr: `function ${v.name || "anonymous"}` };
  if (seen.has(v)) return { $repr: "<cycle>" };
  seen.add(v);
  try {
    const d = depth + 1;
    if (v instanceof Error) return { $error: { type: v.name || v.constructor?.name || "Error", message: String(v.message ?? "") } };
    if (v instanceof Date) return { $date: Number.isNaN(v.getTime()) ? "Invalid Date" : v.toISOString() };
    if (v instanceof Uint8Array) return { $bytes: Buffer.from(v).toString("base64") };
    if (ArrayBuffer.isView(v)) return Array.from(v, (x) => encode(x, d, seen));
    if (Array.isArray(v)) {
      const out = new Array(v.length);
      for (let i = 0; i < v.length; i++) out[i] = i in v ? encode(v[i], d, seen) : UNDEF; // holes -> undefined
      return out;
    }
    if (v instanceof Set) {
      const items = [...v].map((x) => encode(x, d, seen));
      items.sort((a, b) => (canonicalKey(a) < canonicalKey(b) ? -1 : canonicalKey(a) > canonicalKey(b) ? 1 : 0));
      return { $set: items };
    }
    if (v instanceof Map) return { $map: [...v].map(([k, x]) => [encode(k, d, seen), encode(x, d, seen)]) };
    const proto = Object.getPrototypeOf(v);
    const fields = {};
    for (const k of Object.keys(v)) fields[k] = encode(v[k], d, seen);
    if (proto === Object.prototype || proto === null) {
      return Object.keys(fields).some((k) => k.startsWith("$")) ? { $esc: fields } : fields;
    }
    if (Object.keys(fields).length === 0) {
      // only #private state: {} == {} would hide every difference; use its own string form if any
      if (typeof v.toString === "function" && v.toString !== Object.prototype.toString) {
        try { return { $repr: String(v).slice(0, 200) }; } catch {}
      }
      return { $repr: `<${v.constructor?.name ?? "Object"} with no public fields>` };
    }
    return { $object: { class: v.constructor?.name ?? "Object", fields } };
  } finally {
    seen.delete(v);
  }
}

// ---------------------------------------------------------------- decode
// opts.ints: "number" (default) decodes {$int} lossily to Number, like a
// JSON.parse port would; "bigint" decodes to BigInt.
function decode(v, opts) {
  if (Array.isArray(v)) return v.map((x) => decode(x, opts));
  if (!v || typeof v !== "object") return v;
  const keys = Object.keys(v);
  if (keys.length === 1 && keys[0].startsWith("$")) {
    const p = v[keys[0]];
    switch (keys[0]) {
      case "$float": {
        const special = { nan: NaN, inf: Infinity, "-inf": -Infinity, "-0": -0 }[p];
        return special !== undefined ? special : Number(p);
      }
      case "$int":
        return opts.ints === "bigint" ? BigInt(p) : Number(p);
      case "$bigint":
        return BigInt(p);
      case "$undefined":
        return undefined;
      case "$bytes":
        return new Uint8Array(Buffer.from(p, "base64"));
      case "$tuple":
        return p.map((x) => decode(x, opts));
      case "$set":
        return new Set(p.map((x) => decode(x, opts)));
      case "$map":
        return new Map(p.map(([a, b]) => [decode(a, opts), decode(b, opts)]));
      case "$date":
        return new Date(p);
      case "$esc": {
        const o = {};
        for (const k of Object.keys(p)) o[k] = decode(p[k], opts);
        return o;
      }
      case "$error": {
        const e = new Error(p.message);
        e.name = p.type;
        return e;
      }
      default:
        return v;
    }
  }
  const o = {};
  for (const k of keys) o[k] = decode(v[k], opts);
  return o;
}

// ---------------------------------------------------------------- target
function getPath(obj, dotted) {
  if (!dotted) return obj;
  let cur = obj;
  for (const part of dotted.split(".")) {
    if (cur == null) throw new Error(`export path ${dotted} not found at ${part}`);
    cur = cur[part];
  }
  return cur;
}

async function loadTarget(cfg) {
  const file = path.resolve(cfg.root || ".", cfg.module);
  let mod;
  if (/\.(cjs)$/.test(file)) {
    mod = createRequire(import.meta.url)(file);
  } else {
    try {
      mod = await import(pathToFileURL(file).href);
    } catch (e) {
      // CommonJS file with .js extension inside a non-module package
      if (e && /require is not defined|module is not defined|exports is not defined/.test(String(e.message))) {
        mod = createRequire(import.meta.url)(file);
      } else throw e;
    }
  }
  const candidates = [mod, mod && mod.default];
  for (const c of candidates) {
    if (c == null) continue;
    try {
      const t = getPath(c, cfg.export);
      if (t !== undefined) return t;
    } catch {}
  }
  throw new Error(`export '${cfg.export}' not found in ${cfg.module}`);
}

function deepClone(v) {
  try {
    return structuredClone(v);
  } catch {
    return undefined;
  }
}

function errObj(e) {
  if (e instanceof Error) return { type: e.name || e.constructor?.name || "Error", message: String(e.message ?? "") };
  return { type: "Thrown", message: (() => { try { return JSON.stringify(encode(e)); } catch { return String(e); } })() };
}

// ---------------------------------------------------------------- loop
const [RFD, WFD] = (process.env.ISOMORPH_FDS || "3,4").split(",").map(Number);
delete process.env.ISOMORPH_FDS;
const out = fs.createWriteStream(null, { fd: WFD });
function reply(obj) {
  out.write(JSON.stringify(obj) + "\n");
}

let target = null;
let cfg = null;
let ctorTarget = null;

async function handle(msg) {
  if (msg.init) {
    cfg = msg.init;
    try {
      // seed-pinned Math.random so targets using it are reproducible
      if (cfg.seed != null) pinRandom(cfg.seed);
      target = await loadTarget(cfg);
      reply({ id: msg.id, ready: true, kind: typeof target });
    } catch (e) {
      reply({ id: msg.id, ready: false, error: errObj(e) });
    }
    return;
  }
  const opts = { ints: cfg.ints || "number" };
  const t0 = process.hrtime.bigint();
  let res;
  try {
    if (msg.ops) {
      res = await runOps(msg, opts);
    } else {
      const args = (msg.args || []).map((a) => decode(a, opts));
      const before = cfg.observe_args ? args.map((a) => encode(deepClone(a))) : null;
      let value = target.apply(null, args);
      if (value && typeof value.then === "function" && cfg.await !== false) value = await value;
      res = { ok: encode(value) };
      if (before) {
        const after = args.map((a) => encode(a));
        if (canonicalKey(after) !== canonicalKey(before)) res.mutated = after;
      }
    }
  } catch (e) {
    res = { err: errObj(e) };
  }
  res.id = msg.id;
  res.us = Number((process.hrtime.bigint() - t0) / 1000n);
  reply(res);
}

// Stateful mode: construct (class or factory) then apply a sequence of ops.
async function runOps(msg, opts) {
  const ctorArgs = (msg.ctor || []).map((a) => decode(a, opts));
  let inst;
  try {
    inst = isClass(target) ? new target(...ctorArgs) : target(...ctorArgs);
  } catch (e) {
    return { ok: [{ $error: errObj(e) }] };
  }
  const results = [];
  for (const [name, rawArgs] of msg.ops) {
    try {
      const fn = inst[name];
      if (typeof fn !== "function") throw new TypeError(`no method ${name}`);
      let v = fn.apply(inst, (rawArgs || []).map((a) => decode(a, opts)));
      if (v && typeof v.then === "function") v = await v;
      results.push(encode(v));
    } catch (e) {
      results.push({ $error: errObj(e) });
    }
  }
  return { ok: results };
}

function isClass(f) {
  return typeof f === "function" && /^class[\s{]/.test(Function.prototype.toString.call(f));
}

function pinRandom(seed) {
  let s = (Number(BigInt.asUintN(32, BigInt(seed))) ^ 0x9e3779b9) >>> 0;
  Math.random = () => {
    // mulberry32
    s = (s + 0x6d2b79f5) >>> 0;
    let t = s;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// best-effort network denial: the harness is not a jail, but a target that
// reaches for the network inside a differential run fails loudly.
function denySideEffects() {
  const req = createRequire(import.meta.url);
  const net = () => { throw new Error("isomorph sandbox: network access is disabled"); };
  const spawn = () => { throw new Error("isomorph sandbox: process spawning is disabled"); };
  try { globalThis.fetch = net; } catch {}
  try { globalThis.WebSocket = net; } catch {}
  const patch = (name, keys, fn) => {
    try {
      const m = req(name);
      for (const k of keys) if (k in m) m[k] = fn;
    } catch {}
  };
  patch("node:net", ["connect", "createConnection", "createServer"], net);
  patch("node:tls", ["connect", "createServer"], net);
  patch("node:http", ["request", "get", "createServer"], net);
  patch("node:https", ["request", "get", "createServer"], net);
  patch("node:http2", ["connect", "createServer"], net);
  patch("node:dgram", ["createSocket"], net);
  patch("node:dns", ["lookup", "resolve", "resolve4", "resolve6"], net);
  patch("node:child_process", ["spawn", "spawnSync", "exec", "execSync", "execFile", "execFileSync", "fork"], spawn);
  try {
    const s = req("node:net").Socket.prototype;
    s.connect = net;
  } catch {}
  try { req("node:module").syncBuiltinESMExports(); } catch {}
}
denySideEffects();

// An async error after a call returned must not crash the worker during the *next* case.
process.on("unhandledRejection", (e) => { try { process.stderr.write(`isomorph: unhandled rejection: ${e}\n`); } catch {} });
process.on("uncaughtException", (e) => { try { process.stderr.write(`isomorph: uncaught exception: ${e}\n`); } catch {} });

const input = fs.createReadStream(null, { fd: RFD });
const decoder = new StringDecoder("utf8");
let buf = "";
let chain = Promise.resolve();
input.on("data", (chunk) => {
  buf += decoder.write(chunk);
  let nl;
  while ((nl = buf.indexOf("\n")) >= 0) {
    const line = buf.slice(0, nl);
    buf = buf.slice(nl + 1);
    if (!line.trim()) continue;
    const msg = JSON.parse(line);
    chain = chain.then(() => handle(msg));
  }
});
input.on("end", () => chain.then(() => process.exit(0)));
