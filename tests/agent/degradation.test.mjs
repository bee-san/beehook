// RED→GREEN degradation tests: the hook acquisition path has no glyph geometry
// (that is the polling/MAGES vertical), so every hook frame is text-only by
// construction. This is the safe degradation the plan requires: if geometry is
// unavailable the agent still ships exact text rather than dropping the line
// (plan Part 4 "text-only degradation where safe"). These tests pin that a
// text frame carries no geometry and never fabricates coordinates.
import { test } from "node:test";
import assert from "node:assert/strict";
import { SyntheticTarget } from "./harness.mjs";

function cfg(hooks, overrides = {}) {
  return { v: 1, module: "Game.exe", maxTextBytes: 8192, hooks, ...overrides };
}
function hook(over = {}) {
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

test("a hook text frame carries no geometry and never fabricates coordinates", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const buf = t.alloc(16);
  t.mem.writeBytes(buf, [0x41, 0x42, 0x00]);
  t.load(cfg([hook()]));
  t.fireEnter(entry, { threadId: 1, context: { rcx: buf } });
  const m = t.sendsOfType("text")[0].message;
  assert.equal(m.geometry, undefined, "no geometry object on a text-only frame");
  assert.equal(m.x, undefined);
  assert.equal(m.y, undefined);
  // The text is still delivered — degradation keeps the line, drops only coords.
  assert.deepEqual(Array.from(t.sendsOfType("text")[0].data), [0x41, 0x42]);
});

test("the frame carries a stream identity (id, threadId, callSite) for host keying", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const buf = t.alloc(16);
  t.mem.writeBytes(buf, [0x43, 0x00]);
  t.load(cfg([hook()]));
  // returnAddress inside the module image yields a module+0xRVA call site.
  t.fireEnter(entry, {
    threadId: 9,
    context: { rcx: buf },
    returnAddress: t.base + 0x2222n,
  });
  const m = t.sendsOfType("text")[0].message;
  assert.equal(m.id, "h");
  assert.equal(m.threadId, 9);
  assert.equal(m.callSite, "Game.exe+0x2222", "call site is module-relative, never absolute");
});

test("a return address outside the module image yields a null call site (never a raw address)", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const buf = t.alloc(16);
  t.mem.writeBytes(buf, [0x44, 0x00]);
  t.load(cfg([hook()]));
  t.fireEnter(entry, {
    threadId: 1,
    context: { rcx: buf },
    returnAddress: 0x7ffe0000n, // far outside the module
  });
  const m = t.sendsOfType("text")[0].message;
  assert.equal(m.callSite, null, "no absolute address leaks as a call site");
});
