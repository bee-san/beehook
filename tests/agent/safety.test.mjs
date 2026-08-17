// RED→GREEN safety tests: the agent must contain a bad pointer instead of
// faulting the target, clamp reads, honor the single-char DBCS lead-byte rule,
// and never read across a readable-range edge (plan Part 4 "the pre-check is
// what actually keeps the game alive").
import { test } from "node:test";
import assert from "node:assert/strict";
import { SyntheticTarget } from "./harness.mjs";

function cfg(hook, overrides = {}) {
  return { v: 1, module: "Game.exe", maxTextBytes: 8192, hooks: [hook], ...overrides };
}
function baseHook(over = {}) {
  return {
    id: "h",
    enabled: true,
    via: "export",
    export: "TextOut",
    from: "reg",
    reg: "rcx",
    deref: [],
    padding: 0,
    maxBytes: 4096,
    unit: 1,
    encoding: "cp932",
    lenMode: "scan",
    nulRun: 1,
    ...over,
  };
}
function bytesOf(s) {
  return s.data ? Array.from(s.data) : null;
}

test("an unmapped register pointer produces no text and no throw", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  t.load(cfg(baseHook()));
  // rcx points into unmapped space entirely.
  const wild = 0xdead0000n;
  assert.doesNotThrow(() => t.fireEnter(entry, { threadId: 1, context: { rcx: wild } }));
  assert.equal(t.sendsOfType("text").length, 0, "wild pointer emits no text");
});

test("a NULL register pointer is dropped, not read", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  t.load(cfg(baseHook()));
  t.fireEnter(entry, { threadId: 1, context: { rcx: 0n } });
  assert.equal(t.sendsOfType("text").length, 0);
});

test("a string with no terminator inside its range stops at the range edge", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  // Carve a tiny standalone 8-byte range, fill it with non-NUL, no terminator.
  const isolated = 0x50000000n;
  t.mem.addRange(isolated, 8n, "r--");
  t.mem.writeBytes(isolated, [0x41, 0x42, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48]);
  t.load(cfg(baseHook({ maxBytes: 4096 })));
  t.fireEnter(entry, { threadId: 1, context: { rcx: isolated } });
  const texts = t.sendsOfType("text");
  assert.equal(texts.length, 1);
  // It may read up to the range edge (8 bytes) but never past it.
  assert.ok(bytesOf(texts[0]).length <= 8, "never reads past the readable range");
});

test("maxBytes is clamped down to the config-wide maxTextBytes ceiling", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const buf = t.alloc(4096);
  const data = [];
  for (let i = 0; i < 200; i++) data.push(0x61 + (i % 26));
  t.mem.writeBytes(buf, data);
  // Hook wants 4096, but the session ceiling is 32.
  t.load(cfg(baseHook({ maxBytes: 4096 }), { maxTextBytes: 32 }));
  t.fireEnter(entry, { threadId: 1, context: { rcx: buf } });
  assert.equal(bytesOf(t.sendsOfType("text")[0]).length, 32, "clamped to config ceiling");
});

test("single-char DBCS lead byte pulls its trailing byte (2 bytes emitted)", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const buf = t.alloc(16);
  // cp932 lead byte 0x82 + trailing 0xA0 (one full DBCS char).
  t.mem.writeBytes(buf, [0x82, 0xa0, 0x00]);
  t.load(
    cfg(
      baseHook({
        lenMode: "char",
        unit: 1,
        leadRanges: [
          [0x81, 0x9f],
          [0xe0, 0xfc],
        ],
      })
    )
  );
  t.fireEnter(entry, { threadId: 1, context: { rcx: buf } });
  assert.deepEqual(bytesOf(t.sendsOfType("text")[0]), [0x82, 0xa0]);
});

test("single-char ASCII (non-lead) emits exactly one byte", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const buf = t.alloc(16);
  t.mem.writeBytes(buf, [0x41, 0x42]);
  t.load(
    cfg(
      baseHook({
        lenMode: "char",
        unit: 1,
        leadRanges: [
          [0x81, 0x9f],
          [0xe0, 0xfc],
        ],
      })
    )
  );
  t.fireEnter(entry, { threadId: 1, context: { rcx: buf } });
  assert.deepEqual(bytesOf(t.sendsOfType("text")[0]), [0x41]);
});

test("a deref through an unmapped intermediate pointer is contained", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const box = t.alloc(32);
  // box+0x8 holds a wild pointer.
  t.mem.writePointer(box + 0x8n, 0xbadc0000n, t.pointerSize);
  t.load(cfg(baseHook({ deref: [0x8] })));
  assert.doesNotThrow(() => t.fireEnter(entry, { threadId: 1, context: { rcx: box } }));
  assert.equal(t.sendsOfType("text").length, 0);
});
