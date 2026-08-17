// RED→GREEN tracer tests for the agent's text-emission path: reading the frame,
// resolving the pointer source (register vs stack slot), following the deref
// chain, applying each length mode, clamping to maxBytes, and emitting the raw
// bytes exactly once per event with a stable stream identity. The agent never
// decodes: it ships bytes + a label, and these tests assert on the bytes.
import { test } from "node:test";
import assert from "node:assert/strict";
import { SyntheticTarget } from "./harness.mjs";

function cfg(hook, overrides = {}) {
  return {
    v: 1,
    module: "Game.exe",
    maxTextBytes: 8192,
    hooks: [hook],
    ...overrides,
  };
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

function bytesOf(send) {
  return send.data ? Array.from(send.data) : null;
}

test("emits raw bytes from a register pointer once per call (strlen scan, 1-byte NUL)", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const buf = t.alloc(64);
  // "Hi" + NUL
  t.mem.writeBytes(buf, [0x48, 0x69, 0x00, 0x99]); // trailing 0x99 must NOT be read
  t.load(cfg(baseHook()));

  t.fireEnter(entry, { threadId: 7, context: { rcx: buf } });

  const texts = t.sendsOfType("text");
  assert.equal(texts.length, 1, "exactly one text emitted");
  const m = texts[0].message;
  assert.equal(m.id, "h");
  assert.equal(m.threadId, 7);
  assert.equal(m.encoding, "cp932");
  assert.equal(m.unit, 1);
  assert.deepEqual(bytesOf(texts[0]), [0x48, 0x69], "bytes are exactly 'Hi', NUL excluded");
});

test("fixed length reads exactly fixedBytes regardless of content", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const buf = t.alloc(64);
  t.mem.writeBytes(buf, [0x41, 0x00, 0x42, 0x43, 0x44]);
  t.load(cfg(baseHook({ lenMode: "fixed", fixedBytes: 4 })));

  t.fireEnter(entry, { threadId: 1, context: { rcx: buf } });
  const m = t.sendsOfType("text")[0];
  assert.deepEqual(bytesOf(m), [0x41, 0x00, 0x42, 0x43]);
});

test("utf-16 scan (unit=2) terminates on a 2-byte NUL and keeps whole code units", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const buf = t.alloc(64);
  // 'A' 'B' in UTF-16LE then NUL16
  t.mem.writeBytes(buf, [0x41, 0x00, 0x42, 0x00, 0x00, 0x00, 0x43, 0x00]);
  t.load(cfg(baseHook({ unit: 2, encoding: "utf-16-le", lenMode: "scan", nulRun: 1 })));

  t.fireEnter(entry, { threadId: 1, context: { rcx: buf } });
  const m = t.sendsOfType("text")[0];
  assert.deepEqual(bytesOf(m), [0x41, 0x00, 0x42, 0x00]);
  assert.equal(m.message.unit, 2);
});

test("a deref chain walks pointers before reading the string", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const strbuf = t.alloc(32);
  t.mem.writeBytes(strbuf, [0x58, 0x59, 0x00]); // "XY"
  const box = t.alloc(32);
  // box+0x10 -> pointer to strbuf
  t.mem.writePointer(box + 0x10n, strbuf, t.pointerSize);
  t.load(cfg(baseHook({ deref: [0x10] })));

  t.fireEnter(entry, { threadId: 1, context: { rcx: box } });
  const m = t.sendsOfType("text")[0];
  assert.deepEqual(bytesOf(m), [0x58, 0x59]);
});

test("reads are clamped to the smaller of maxBytes and the config ceiling", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const buf = t.alloc(4096);
  // 300 non-NUL bytes, no terminator inside the clamp window.
  const data = [];
  for (let i = 0; i < 300; i++) data.push(0x41 + (i % 26));
  t.mem.writeBytes(buf, data);
  // maxBytes 16 clamps hard even though there is no terminator.
  t.load(cfg(baseHook({ lenMode: "scan", nulRun: 1, maxBytes: 16 }), { maxTextBytes: 64 }));

  t.fireEnter(entry, { threadId: 1, context: { rcx: buf } });
  const m = t.sendsOfType("text")[0];
  assert.equal(bytesOf(m).length, 16, "clamped to maxBytes");
});

test("stack-slot pointer source reads the entry argument slot", () => {
  const t = new SyntheticTarget({ arch: "ia32" });
  const entry = t.addExport("Draw", 0x1200);
  const strbuf = t.alloc(16);
  t.mem.writeBytes(strbuf, [0x5a, 0x00]); // "Z"
  // Build a stack: esp -> [retaddr][arg0]; arg0 at esp+4 holds the string ptr.
  const stack = t.alloc(64);
  const esp = stack + 0x20n;
  t.mem.writePointer(esp + 4n, strbuf, t.pointerSize);
  t.load(
    cfg(baseHook({ via: "export", export: "Draw", from: "stack", offset: 4 }))
  );

  t.fireEnter(entry, { threadId: 1, context: { esp: esp } });
  const m = t.sendsOfType("text")[0];
  assert.deepEqual(bytesOf(m), [0x5a]);
});
