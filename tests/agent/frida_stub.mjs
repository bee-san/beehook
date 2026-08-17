// A minimal, deterministic stand-in for the Frida QuickJS runtime globals that
// `src/beehook/agent/agent.js` depends on. It lets the agent's resolution,
// callback, geometry, RPC and teardown logic run under Node's test runner
// against a *synthetic* address space, with no game and no Frida present.
//
// This is a test harness, not a Frida reimplementation: it models only the
// surface the agent actually touches, and it models it faithfully enough that a
// bounds bug in the agent (an unchecked read, a read across a range edge, a
// non-unique signature installed anyway) fails a test here instead of crashing
// a real target. Reads outside a declared range throw, exactly as a native
// access violation would — so the agent's `Process.findRangeByAddress`
// pre-check is what keeps these tests green, which is the whole point (plan
// Part 4 "the pre-check is what actually keeps the game alive").

// ---------------------------------------------------------------------------
// Synthetic memory: a flat byte store addressed by BigInt, carved into ranges.
// ---------------------------------------------------------------------------

export class Memory {
  constructor() {
    this.bytes = new Map(); // BigInt address -> byte (0..255)
    this.ranges = []; // {base:BigInt, size:BigInt, protection:'rwx'...}
  }

  addRange(base, size, protection) {
    const b = BigInt(base);
    this.ranges.push({ base: b, size: BigInt(size), protection });
    return b;
  }

  // Write a byte string / array at addr; caller is responsible for the range.
  writeBytes(addr, arr) {
    let a = BigInt(addr);
    for (const byte of arr) {
      this.bytes.set(a, byte & 0xff);
      a += 1n;
    }
  }

  writeU32LE(addr, value) {
    const v = value >>> 0;
    this.writeBytes(addr, [v & 0xff, (v >>> 8) & 0xff, (v >>> 16) & 0xff, (v >>> 24) & 0xff]);
  }

  // Write a pointer-sized little-endian value (pointerSize bytes).
  writePointer(addr, value, pointerSize) {
    let v = BigInt(value);
    const out = [];
    for (let i = 0; i < pointerSize; i++) {
      out.push(Number(v & 0xffn));
      v >>= 8n;
    }
    this.writeBytes(addr, out);
  }

  rangeContaining(addr) {
    const a = BigInt(addr);
    for (const r of this.ranges) {
      if (a >= r.base && a < r.base + r.size) return r;
    }
    return null;
  }

  readByte(addr) {
    const a = BigInt(addr);
    const r = this.rangeContaining(a);
    if (!r) throw new Error(`access violation: read at ${a.toString(16)} (unmapped)`);
    return this.bytes.get(a) ?? 0;
  }
}

// ---------------------------------------------------------------------------
// NativePointer: BigInt-backed, matching the Frida method surface the agent uses.
// ---------------------------------------------------------------------------

export function makePointerFactory(mem, pointerSize) {
  class NativePointer {
    constructor(value) {
      if (typeof value === "string") {
        this.v = BigInt(value); // "0x…" or decimal
      } else {
        this.v = BigInt(value);
      }
      // Wrap to pointer width so arithmetic past 2**53 stays exact & bounded.
      const mask = (1n << BigInt(pointerSize * 8)) - 1n;
      this.v &= mask;
    }
    add(o) { return new NativePointer(this.v + BigInt(o instanceof NativePointer ? o.v : o)); }
    sub(o) { return new NativePointer(this.v - BigInt(o instanceof NativePointer ? o.v : o)); }
    equals(o) { return this.v === (o instanceof NativePointer ? o.v : BigInt(o)); }
    isNull() { return this.v === 0n; }
    compare(o) { const ov = o instanceof NativePointer ? o.v : BigInt(o); return this.v < ov ? -1 : this.v > ov ? 1 : 0; }
    toInt32() { const x = BigInt.asIntN(32, this.v); return Number(x); }
    toUInt32() { return Number(this.v & 0xffffffffn); }
    toString(radix) { return radix === 16 || radix === undefined ? "0x" + this.v.toString(16) : this.v.toString(radix); }

    readU8() { return mem.readByte(this.v); }
    readU32() {
      let out = 0;
      for (let i = 0; i < 4; i++) out |= mem.readByte(this.v + BigInt(i)) << (8 * i);
      return out >>> 0;
    }
    readS32() { return this.readU32() | 0; }
    readPointer() {
      let v = 0n;
      for (let i = 0; i < pointerSize; i++) v |= BigInt(mem.readByte(this.v + BigInt(i))) << BigInt(8 * i);
      return new NativePointer(v);
    }
    readByteArray(n) {
      if (n <= 0) return null;
      // Faithful to Frida: touching any unmapped byte throws.
      const buf = new Uint8Array(n);
      for (let i = 0; i < n; i++) buf[i] = mem.readByte(this.v + BigInt(i));
      return buf.buffer;
    }
  }
  return (value) => new NativePointer(value);
}

// ---------------------------------------------------------------------------
// Interceptor stub: records attachments, lets tests fire onEnter/onLeave.
// ---------------------------------------------------------------------------

export class Interceptor {
  constructor() {
    this.attachments = new Map(); // key (hex addr) -> {onEnter, onLeave, listener}
    this.flushed = 0;
  }
  attach(addr, callbacks) {
    const key = BigInt(addr instanceof Object ? addr.v : addr).toString(16);
    const self = this;
    const listener = {
      detached: false,
      detach() {
        this.detached = true;
        // Faithful to Frida: a detached listener stops intercepting, so the
        // attachment is gone from the active set.
        self.attachments.delete(key);
      },
    };
    this.attachments.set(key, { onEnter: callbacks.onEnter, onLeave: callbacks.onLeave, listener });
    return listener;
  }
  detachAll() {
    for (const a of this.attachments.values()) a.listener.detached = true;
    this.attachments.clear();
  }
  flush() { this.flushed++; }
}
