// Builds a synthetic Frida world and loads `src/beehook/agent/agent.js` into it.
//
// The agent is a plain script: it reads `globalThis.__BEEHOOK__`, calls the
// Frida globals, and assigns `rpc.exports`. We reproduce exactly the host's
// load contract (plan Part 4 startup + Part 5 step 7): prepend the one config
// line, then evaluate the script text with the Frida globals in scope. That is
// the same "config arrives as source, not a message" trick the real host uses.

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import {
  Memory as SynthMemory,
  makePointerFactory,
  Interceptor as InterceptorStub,
} from "./frida_stub.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
export const AGENT_PATH = join(HERE, "..", "..", "src", "beehook", "agent", "agent.js");

// A synthetic module laid out in the harness's memory, plus the ability to
// place export addresses, signature bytes, and readable data ranges.
export class SyntheticTarget {
  constructor({
    arch = "x64",
    moduleName = "Game.exe",
    base = null,
    executableSize = null,
    executableRanges = null,
  } = {}) {
    this.arch = arch;
    this.pointerSize = arch === "ia32" ? 4 : 8;
    this.moduleName = moduleName;
    this.mem = new SynthMemory();
    this.ptr = makePointerFactory(this.mem, this.pointerSize);
    this.interceptor = new InterceptorStub();
    this.sent = []; // {message, data:Uint8Array|null}
    this.pid = 4242;

    // Pick a base that fits the pointer width so absolute addresses do not wrap
    // when the agent masks them (ia32 modules load low; x64 modules load high).
    if (base === null) base = arch === "ia32" ? 0x00400000n : 0x140000000n;

    // 0x40000 bytes for the module, executable by default. Tests can make the
    // tail non-executable to prove final hook addresses are range-checked.
    this.base = BigInt(base);
    this.moduleSize = 0x40000n;
    const codeSize = executableSize === null ? this.moduleSize : BigInt(executableSize);
    this.modules = new Map();
    this._addModuleRanges(
      moduleName,
      this.base,
      this.moduleSize,
      codeSize,
      executableRanges,
    );
    this.exports = new Map(); // module + name -> BigInt absolute address

    // A scratch data heap for building string/glyph buffers.
    this.heapBase = this.base + 0x100000n; // outside the module on purpose
    this.heapNext = this.heapBase;
    this.mem.addRange(this.heapBase, 0x100000n, "rw-");
  }

  // Reserve `n` bytes of writable heap and return the base pointer (BigInt).
  alloc(n) {
    const at = this.heapNext;
    this.heapNext += BigInt(n) + 16n; // pad between allocations
    return at;
  }

  // Place raw signature bytes at a module RVA; return the absolute address.
  placeSignature(rva, byteArray, moduleName = this.moduleName) {
    const module = this.modules.get(moduleName);
    if (!module) throw new Error(`module not found: ${moduleName}`);
    const at = module.base + BigInt(rva);
    this.mem.writeBytes(at, byteArray);
    return at;
  }

  addModule(name, {
    base,
    size = 0x40000n,
    executableSize = size,
  }) {
    this._addModuleRanges(name, BigInt(base), BigInt(size), BigInt(executableSize));
  }

  addExport(name, rva, moduleName = this.moduleName) {
    const module = this.modules.get(moduleName);
    if (!module) throw new Error(`module not found: ${moduleName}`);
    const at = module.base + BigInt(rva);
    this.exports.set(`${moduleName}\0${name}`, at);
    return at;
  }

  _addModuleRanges(name, base, size, executableSize, executableRanges = null) {
    if (executableSize < 0n || executableSize > size) {
      throw new Error("executable size must fit inside the module");
    }
    this.modules.set(name, { name, base, size, path: `C:\\Games\\${name}` });
    if (executableRanges !== null) {
      let cursor = 0n;
      for (const pair of executableRanges) {
        const offset = BigInt(pair[0]);
        const rangeSize = BigInt(pair[1]);
        if (offset < cursor || rangeSize <= 0n || offset + rangeSize > size) {
          throw new Error("executable ranges must be ordered, disjoint, and fit the module");
        }
        if (offset > cursor) {
          this.mem.addRange(base + cursor, offset - cursor, "r--");
        }
        this.mem.addRange(base + offset, rangeSize, "r-x");
        cursor = offset + rangeSize;
      }
      if (cursor < size) this.mem.addRange(base + cursor, size - cursor, "r--");
      return;
    }
    if (executableSize > 0n) this.mem.addRange(base, executableSize, "r-x");
    if (executableSize < size) {
      this.mem.addRange(base + executableSize, size - executableSize, "r--");
    }
  }

  // Build the Frida global object graph the agent evaluates against.
  makeGlobals(config) {
    const self = this;
    const P = this.ptr;

    const Process = {
      id: this.pid,
      arch: this.arch,
      pointerSize: this.pointerSize,
      pageSize: 4096,
      getModuleByName(name) {
        const module = self.modules.get(name);
        if (!module) throw new Error(`module not found: ${name}`);
        return {
          name: module.name,
          base: P(module.base),
          size: Number(module.size),
          path: module.path,
        };
      },
      findModuleByName(name) {
        try { return this.getModuleByName(name); } catch { return null; }
      },
      enumerateRanges(spec) {
        const prot = typeof spec === "string" ? spec : spec.protection;
        return self.mem.ranges
          .filter((r) => self._protMatches(r.protection, prot))
          .map((r) => ({ base: P(r.base), size: Number(r.size), protection: r.protection }));
      },
      findRangeByAddress(addr) {
        const r = self.mem.rangeContaining(addr instanceof Object ? addr.v : addr);
        if (!r) return null;
        return { base: P(r.base), size: Number(r.size), protection: r.protection };
      },
    };

    const Module = {
      getExportByName(mod, name) {
        const at = self.exports.get(`${mod}\0${name}`);
        return at === undefined ? null : P(at);
      },
      findExportByName(mod, name) {
        const at = self.exports.get(`${mod}\0${name}`);
        return at === undefined ? null : P(at);
      },
    };

    const MemoryG = {
      // scanSync(address, size, pattern) -> [{address, size}]
      scanSync(address, size, pattern) {
        return self._scan(BigInt(address instanceof Object ? address.v : address), Number(size), pattern, P);
      },
    };

    const globals = {
      __BEEHOOK__: config,
      send: (message, data) => {
        // Frida ships an ArrayBuffer; normalize to Uint8Array for assertions.
        let bytes = null;
        if (data instanceof ArrayBuffer) bytes = new Uint8Array(data.slice(0));
        else if (data instanceof Uint8Array) bytes = new Uint8Array(data);
        self.sent.push({ message: JSON.parse(JSON.stringify(message)), data: bytes });
      },
      ptr: P,
      NULL: P(0),
      Process,
      Module,
      Memory: MemoryG,
      Interceptor: this.interceptor,
      Script: { runtime: "QJS" },
      rpc: {},
    };
    return globals;
  }

  _protMatches(have, want) {
    // 'r-x' matches want 'r-x'; '---' wildcards on '?' if ever used.
    for (let i = 0; i < 3; i++) {
      if (want[i] === "-" ) continue; // caller doesn't care
      if (want[i] === "?") continue;
      if (want[i] !== have[i]) return false;
    }
    return true;
  }

  _scan(base, size, pattern, P) {
    // pattern is "AA BB ?? CC" hex with ?? wildcards.
    const toks = pattern.trim().split(/\s+/);
    const needle = toks.map((t) => (t === "??" || t === "?" ? null : parseInt(t, 16)));
    const results = [];
    for (let off = 0; off + needle.length <= size; off++) {
      let hit = true;
      for (let j = 0; j < needle.length; j++) {
        const b = this.mem.bytes.get(base + BigInt(off + j)) ?? 0;
        if (needle[j] !== null && needle[j] !== b) { hit = false; break; }
      }
      if (hit) results.push({ address: P(base + BigInt(off)), size: needle.length });
    }
    return results;
  }

  // Load and evaluate agent.js with the synthetic globals; returns rpc.exports.
  load(config) {
    const globals = this.makeGlobals(config);
    const src = readFileSync(AGENT_PATH, "utf8");
    // Evaluate the agent body with the Frida globals bound as parameters, and a
    // `globalThis` shim so `globalThis.__BEEHOOK__` and `rpc` resolve.
    const shim = { ...globals };
    const names = Object.keys(shim);
    const values = names.map((n) => shim[n]);
    // The agent assigns rpc.exports; expose the rpc object we passed in.
    // Provide a synthetic globalThis carrying __BEEHOOK__.
    const gt = { __BEEHOOK__: config };
    const fn = new Function(...names, "globalThis", `"use strict";\n${src}\nreturn rpc.exports;`);
    const exportsObj = fn(...values, gt);
    this.rpc = globals.rpc;
    return exportsObj;
  }

  // Fire a hook that was attached at a given absolute address.
  fireEnter(absAddr, ctx) {
    const key = BigInt(absAddr).toString(16);
    const att = this.interceptor.attachments.get(key);
    if (!att) throw new Error(`no attachment at 0x${key}`);
    const invocation = this._invocation(ctx);
    if (att.onEnter) att.onEnter.call(invocation, ctx.args || []);
    return invocation;
  }

  fireLeave(absAddr, ctx, retval) {
    const key = BigInt(absAddr).toString(16);
    const att = this.interceptor.attachments.get(key);
    if (!att) throw new Error(`no attachment at 0x${key}`);
    const invocation = this._invocation(ctx);
    if (att.onLeave) att.onLeave.call(invocation, retval);
    return invocation;
  }

  _invocation(ctx) {
    const P = this.ptr;
    const context = {};
    for (const [k, v] of Object.entries(ctx.context || {})) context[k] = P(v);
    return {
      context,
      threadId: ctx.threadId ?? 1,
      returnAddress: ctx.returnAddress !== undefined ? P(ctx.returnAddress) : P(this.base + 0x1234n),
    };
  }

  lastSend() { return this.sent[this.sent.length - 1]; }
  sendsOfType(t) { return this.sent.filter((s) => s.message && s.message.t === t); }
}
