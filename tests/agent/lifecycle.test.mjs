// RED→GREEN lifecycle tests: the RPC control surface (status/install/remove),
// detach/re-attach cleanliness, no duplicate frames per event, and safe
// degradation. These drive the host<->agent control protocol (plan Part 4
// "install/remove/status RPC, detach cleanup").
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

test("status() reports the module and installed hook ids", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  t.addExport("TextOut", 0x4970);
  const rpc = t.load(cfg([hook()]));
  const s = rpc.status();
  assert.equal(s.module, "Game.exe");
  assert.deepEqual(s.installed, ["h"]);
});

test("remove(id) detaches the hook so later calls emit nothing", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const buf = t.alloc(16);
  t.mem.writeBytes(buf, [0x41, 0x00]);
  const rpc = t.load(cfg([hook()]));

  t.fireEnter(entry, { threadId: 1, context: { rcx: buf } });
  assert.equal(t.sendsOfType("text").length, 1);

  const removed = rpc.remove("h");
  assert.equal(removed, true, "remove reports success");
  assert.equal(t.interceptor.attachments.size, 0, "listener detached");
  assert.deepEqual(rpc.status().installed, [], "status no longer lists it");
});

test("remove disables a stale callback before a failing detach", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const entry = t.addExport("TextOut", 0x4970);
  const buf = t.alloc(16);
  t.mem.writeBytes(buf, [0x41, 0x00]);
  const rpc = t.load(cfg([hook()]));
  const key = entry.toString(16);
  const attachment = t.interceptor.attachments.get(key);
  attachment.listener.detach = () => {
    throw new Error("synthetic detach failure");
  };

  assert.equal(rpc.remove("h"), true);
  assert.deepEqual(rpc.status().installed, []);
  t.fireEnter(entry, { threadId: 1, context: { rcx: buf } });

  assert.equal(t.sendsOfType("text").length, 0);
});

test("install(descriptor) adds a new hook at runtime and it fires", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  t.addExport("TextOut", 0x4970);
  const draw = t.addExport("Draw", 0x5000);
  const buf = t.alloc(16);
  t.mem.writeBytes(buf, [0x5a, 0x00]);
  const rpc = t.load(cfg([hook()]));

  const res = rpc.install(hook({ id: "h2", export: "Draw" }));
  assert.equal(res.ok, true);
  assert.equal(res.rva, "0x5000");

  t.fireEnter(draw, { threadId: 3, context: { rcx: buf } });
  const texts = t.sendsOfType("text").filter((m) => m.message.id === "h2");
  assert.equal(texts.length, 1);
  assert.deepEqual(Array.from(texts[0].data), [0x5a]);
});

test("installing a duplicate id is refused and does not double-attach", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  t.addExport("TextOut", 0x4970);
  const rpc = t.load(cfg([hook()]));
  const res = rpc.install(hook({ id: "h" }));
  assert.equal(res.ok, false, "duplicate id refused");
  assert.equal(t.interceptor.attachments.size, 1, "no second attachment for same id");
});

test("one call fires exactly one frame even with two distinct hooks on other sites", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const a = t.addExport("TextOut", 0x4970);
  t.addExport("Draw", 0x5000);
  const buf = t.alloc(16);
  t.mem.writeBytes(buf, [0x42, 0x00]);
  const rpc = t.load(cfg([hook(), hook({ id: "h2", export: "Draw" })]));
  t.fireEnter(a, { threadId: 1, context: { rcx: buf } });
  // Only the hook on 'a' fires; no duplicate frame from the other listener.
  assert.equal(t.sendsOfType("text").length, 1);
  assert.equal(t.sendsOfType("text")[0].message.id, "h");
});

test("remove(unknown-id) reports false without throwing", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  t.addExport("TextOut", 0x4970);
  const rpc = t.load(cfg([hook()]));
  assert.equal(rpc.remove("nope"), false);
});

test("detachAll() removes every listener and reports the count", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  t.addExport("TextOut", 0x4970);
  t.addExport("Draw", 0x5000);
  const rpc = t.load(cfg([hook(), hook({ id: "h2", export: "Draw" })]));
  assert.equal(t.interceptor.attachments.size, 2);
  const n = rpc.detachAll();
  assert.equal(n, 2);
  assert.equal(t.interceptor.attachments.size, 0);
  assert.deepEqual(rpc.status().installed, []);
});

test("detachAll disables every stale callback before any detach can fail", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const textOut = t.addExport("TextOut", 0x4970);
  const draw = t.addExport("Draw", 0x5000);
  const buf = t.alloc(16);
  t.mem.writeBytes(buf, [0x42, 0x00]);
  const rpc = t.load(cfg([hook(), hook({ id: "h2", export: "Draw" })]));
  const stale = t.interceptor.attachments.get(textOut.toString(16));
  stale.listener.detach = () => {
    throw new Error("synthetic detach failure");
  };

  assert.equal(rpc.detachAll(), 2);
  assert.deepEqual(rpc.status().installed, []);
  t.fireEnter(textOut, { threadId: 1, context: { rcx: buf } });
  assert.equal(t.sendsOfType("text").length, 0);
  assert.equal(t.interceptor.attachments.has(draw.toString(16)), false);
});
