// RED→GREEN tracer tests for src/beehook/agent/agent.js — startup, resolution,
// and the single-shot `ready` inventory (plan Part 4 "Startup sequence").
import { test } from "node:test";
import assert from "node:assert/strict";
import { SyntheticTarget } from "./harness.mjs";

function baseConfig(overrides = {}) {
  return {
    v: 1,
    module: "Game.exe",
    maxTextBytes: 8192,
    hooks: [],
    ...overrides,
  };
}

test("emits exactly one ready with agent inventory after load", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  t.addExport("TextOut", 0x4970);
  const cfg = baseConfig({
    hooks: [
      {
        id: "h1",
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
      },
    ],
  });
  const rpc = t.load(cfg);
  assert.ok(rpc, "agent must assign rpc.exports");

  const readys = t.sendsOfType("ready");
  assert.equal(readys.length, 1, "ready emitted exactly once");
  const r = readys[0].message;
  assert.equal(r.agent, 1);
  assert.equal(r.pid, t.pid);
  assert.equal(r.arch, "x64");
  assert.equal(r.module.name, "Game.exe");
  assert.equal(r.hooks.length, 1);
  assert.equal(r.hooks[0].id, "h1");
  assert.equal(r.hooks[0].via, "export");
  assert.equal(r.hooks[0].rva, "0x4970");
  assert.equal(r.failed.length, 0);
});

test("a hook resolving by non-unique signature is refused, not installed", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  // Place the same 4-byte pattern at two module RVAs.
  t.placeSignature(0x1000, [0xde, 0xad, 0xbe, 0xef]);
  t.placeSignature(0x2000, [0xde, 0xad, 0xbe, 0xef]);
  const cfg = baseConfig({
    hooks: [
      {
        id: "dup",
        enabled: true,
        via: "signature",
        pattern: "DE AD BE EF",
        from: "reg",
        reg: "rcx",
        deref: [],
        padding: 0,
        maxBytes: 4096,
        unit: 1,
        encoding: "cp932",
        lenMode: "scan",
        nulRun: 1,
      },
    ],
  });
  t.load(cfg);
  const r = t.sendsOfType("ready")[0].message;
  assert.equal(r.hooks.length, 0, "ambiguous signature must not install");
  assert.equal(r.failed.length, 1);
  assert.equal(r.failed[0].id, "dup");
  assert.match(r.failed[0].reason, /2/, "reason names the match count");
  assert.equal(t.interceptor.attachments.size, 0);
});

test("a unique signature installs and reports its rva", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  t.placeSignature(0x3000, [0x11, 0x22, 0x33, 0x44]);
  const cfg = baseConfig({
    hooks: [
      {
        id: "uniq",
        enabled: true,
        via: "signature",
        pattern: "11 22 33 44",
        from: "reg",
        reg: "rcx",
        deref: [],
        padding: 0,
        maxBytes: 4096,
        unit: 1,
        encoding: "cp932",
        lenMode: "scan",
        nulRun: 1,
      },
    ],
  });
  t.load(cfg);
  const r = t.sendsOfType("ready")[0].message;
  assert.equal(r.failed.length, 0);
  assert.equal(r.hooks.length, 1);
  assert.equal(r.hooks[0].rva, "0x3000");
  assert.equal(r.hooks[0].matchCount, 1);
  assert.equal(t.interceptor.attachments.size, 1);
});

test("refuses to run when the target module is absent", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  const cfg = baseConfig({ module: "Missing.exe" });
  t.load(cfg);
  // No text hooks fire; the agent reports its inability via a diag or a ready
  // with an explicit fatal flag. Contract: a single diag(level:error) and no
  // ready inventory of installed hooks.
  const diags = t.sendsOfType("diag");
  assert.ok(diags.length >= 1, "module-absent must emit a diagnostic");
  assert.equal(diags[0].message.level, "error");
  assert.match(diags[0].message.msg, /module/i);
  assert.equal(t.sendsOfType("ready").length, 0, "no ready when module missing");
});
