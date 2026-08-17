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

function hook(overrides = {}) {
  return {
    id: "h",
    enabled: true,
    via: "rva",
    rva: "0x1000",
    from: "reg",
    reg: "rcx",
    deref: [],
    padding: 0,
    maxBytes: 4096,
    unit: 1,
    encoding: "cp932",
    lenMode: "scan",
    nulRun: 1,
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

test("an ia32 RVA that wraps at 0x100000000 is refused", () => {
  const t = new SyntheticTarget({ arch: "ia32" });
  t.load(baseConfig({ hooks: [hook({ id: "wrapped", rva: "0x100000000" })] }));

  const ready = t.sendsOfType("ready")[0].message;
  assert.equal(ready.hooks.length, 0);
  assert.equal(ready.failed.length, 1);
  assert.match(ready.failed[0].reason, /module|range|rva/i);
  assert.equal(t.interceptor.attachments.size, 0);
});

test("an export offset landing in a non-executable module range is refused", () => {
  const t = new SyntheticTarget({ arch: "x64", executableSize: 0x2000n });
  t.addExport("TextOut", 0x1fff);
  t.load(baseConfig({
    hooks: [hook({
      id: "data-export",
      via: "export",
      export: "TextOut",
      exportOffset: 1,
    })],
  }));

  const ready = t.sendsOfType("ready")[0].message;
  assert.equal(ready.hooks.length, 0);
  assert.equal(ready.failed.length, 1);
  assert.match(ready.failed[0].reason, /executable/i);
  assert.equal(t.interceptor.attachments.size, 0);
});

test("a unique signature delta that lands before the module is refused", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  t.placeSignature(0, [0xde, 0xad, 0xbe, 0xef]);
  t.load(baseConfig({
    hooks: [hook({
      id: "before-base",
      via: "signature",
      pattern: "DE AD BE EF",
      entryDelta: -1,
    })],
  }));

  const ready = t.sendsOfType("ready")[0].message;
  assert.equal(ready.hooks.length, 0);
  assert.equal(ready.failed.length, 1);
  assert.match(ready.failed[0].reason, /module|range/i);
  assert.equal(t.interceptor.attachments.size, 0);
});

test("a signature delta cannot jump into another executable range", () => {
  const t = new SyntheticTarget({
    arch: "x64",
    executableRanges: [
      [0x1000n, 0x100n],
      [0x1200n, 0x100n],
    ],
  });
  t.placeSignature(0x10f0, [0xde, 0xad, 0xbe, 0xef]);
  t.load(baseConfig({
    hooks: [hook({
      id: "cross-range",
      via: "signature",
      pattern: "DE AD BE EF",
      entryDelta: 0x120,
    })],
  }));

  const ready = t.sendsOfType("ready")[0].message;
  assert.equal(ready.hooks.length, 0);
  assert.equal(ready.failed.length, 1);
  assert.match(ready.failed[0].reason, /same|signature|range/i);
  assert.equal(t.interceptor.attachments.size, 0);
});

test("a hook resolves against its exact per-hook module", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  t.addModule("helper.dll", { base: 0x180000000n });
  t.addExport("TextOut", 0x2340, "helper.dll");
  t.load(baseConfig({
    hooks: [hook({
      id: "helper",
      module: "helper.dll",
      via: "export",
      export: "TextOut",
    })],
  }));

  const ready = t.sendsOfType("ready")[0].message;
  assert.equal(ready.failed.length, 0);
  assert.equal(ready.hooks.length, 1);
  assert.equal(ready.hooks[0].rva, "0x2340");
  assert.ok(t.interceptor.attachments.has((0x180000000n + 0x2340n).toString(16)));
});

test("a missing per-hook module does not fall back to the config module", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  t.addExport("TextOut", 0x2340);
  t.load(baseConfig({
    hooks: [hook({
      id: "missing",
      module: "missing.dll",
      via: "export",
      export: "TextOut",
    })],
  }));

  const ready = t.sendsOfType("ready")[0].message;
  assert.equal(ready.hooks.length, 0);
  assert.equal(ready.failed.length, 1);
  assert.match(ready.failed[0].reason, /module.*missing/i);
  assert.equal(t.interceptor.attachments.size, 0);
});

test("an explicitly empty per-hook module does not use the config default", () => {
  const t = new SyntheticTarget({ arch: "x64" });
  t.load(baseConfig({ hooks: [hook({ id: "empty-module", module: "" })] }));

  const ready = t.sendsOfType("ready")[0].message;
  assert.equal(ready.hooks.length, 0);
  assert.equal(ready.failed.length, 1);
  assert.match(ready.failed[0].reason, /module.*required/i);
  assert.equal(t.interceptor.attachments.size, 0);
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
