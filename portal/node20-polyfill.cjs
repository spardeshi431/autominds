// Lets vitest + jsdom 31 (which need Node >= 22) run on Node 20: each shim is installed only when
// the runtime lacks it. Loaded into the test workers via `test.execArgv` in vite.config.ts.
const zlib = require("zlib");
if (typeof zlib.createZstdDecompress !== "function") {
  zlib.createZstdDecompress = () => { throw new Error("zstd needs Node >= 22.15"); };
}
const wt = require("worker_threads");
if (typeof wt.markAsUncloneable !== "function") wt.markAsUncloneable = () => {};

function installIterator(g) {
  if (typeof g.Iterator !== "undefined") return;
  const proto = Object.getPrototypeOf(Object.getPrototypeOf([][Symbol.iterator]()));
  function Iterator() {}
  Iterator.prototype = proto;
  Object.defineProperty(proto, "constructor", { value: Iterator, writable: true, configurable: true });
  const helpers = {
    *map(fn) { let i = 0; for (const v of this) yield fn(v, i++); },
    *filter(fn) { let i = 0; for (const v of this) if (fn(v, i++)) yield v; },
    *take(n) { if (n <= 0) return; for (const v of this) { yield v; if (--n <= 0) return; } },
    *drop(n) { for (const v of this) { if (n > 0) { n--; continue; } yield v; } },
    *flatMap(fn) { let i = 0; for (const v of this) yield* fn(v, i++); },
    toArray() { return [...this]; },
    forEach(fn) { let i = 0; for (const v of this) fn(v, i++); },
    some(fn) { let i = 0; for (const v of this) if (fn(v, i++)) return true; return false; },
    every(fn) { let i = 0; for (const v of this) if (!fn(v, i++)) return false; return true; },
    find(fn) { let i = 0; for (const v of this) if (fn(v, i++)) return v; return undefined; },
  };
  for (const [k, v] of Object.entries(helpers)) {
    if (!(k in proto)) Object.defineProperty(proto, k, { value: v, writable: true, configurable: true });
  }
  Object.defineProperty(g, "Iterator", { value: Iterator, writable: true, configurable: true });
}
installIterator(globalThis);
const vm = require("vm");
const create = vm.createContext;
vm.createContext = function (...args) {
  const ctx = create.apply(this, args);
  vm.runInContext(`(${installIterator})(globalThis)`, ctx);
  return ctx;
};

// vitest's reporter (main process) uses Map.groupBy (Node >= 21)
if (typeof Map.groupBy !== "function") {
  Map.groupBy = (items, key) => {
    const out = new Map();
    let i = 0;
    for (const item of items) {
      const k = key(item, i++);
      if (!out.has(k)) out.set(k, []);
      out.get(k).push(item);
    }
    return out;
  };
}
