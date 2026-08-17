"use strict";
// beehook Frida agent (QuickJS).
//
// This is the ONLY script injected into a target. It receives its entire job
// description from the host as source: the host prepends exactly one line
//
//     globalThis.__BEEHOOK__ = {…};
//
// before this file (plan Part 4 "config arrives as source, not a message"),
// where the object is the descriptor produced by
// `beehook.agent_config.compile_agent_config`. The agent does property lookups
// on that object; it never parses an H-code, never chooses a register from a
// negative offset (the host resolved that already), and never decodes text or
// writes target memory (D4/D16). It resolves each hook, requires a *unique*
// match, validates readable ranges before every read, clamps read lengths, and
// emits raw bytes plus optional geometry once per event.
//
// The agent is written against the narrow Frida surface it actually needs:
// Process, Module, Memory.scanSync, Interceptor, ptr/NULL, send, Script.runtime
// and rpc. A test harness (tests/agent/harness.mjs) supplies faithful stand-ins
// so the resolution, callback, bounds, and teardown logic run under Node with a
// synthetic address space and no game — a bounds bug fails a test here instead
// of crashing a real target.

(function () {
  var CONFIG = (typeof globalThis !== "undefined" && globalThis.__BEEHOOK__) || __BEEHOOK__;

  // --- message helpers: every wire message is tagged with a `t` field. --------
  function emit(message, data) {
    // data is an ArrayBuffer or null. Frida's send() second arg ships bytes
    // out-of-band; we never put raw target bytes in the JSON message body.
    send(message, data || null);
  }
  function diag(level, msg, extra) {
    var m = { t: "diag", level: level, msg: String(msg) };
    if (extra) for (var k in extra) m[k] = extra[k];
    emit(m, null);
  }

  // --- signature scanning: require a UNIQUE match across executable ranges. ---
  // A pattern that matches twice is ambiguous and MUST NOT install (plan Part 4
  // "unique match or nothing"): a wrong address is a wild read into the game.
  function scanUnique(module, pattern) {
    var hits = [];
    var ranges = Process.enumerateRanges({ protection: "r-x" });
    for (var i = 0; i < ranges.length; i++) {
      var r = ranges[i];
      // Restrict to the target module's image; ignore unrelated executable maps.
      var rbase = r.base;
      var rend = r.base.add(r.size);
      var mbase = module.base;
      var mend = module.base.add(module.size);
      // Intersect [rbase,rend) with [mbase,mend).
      var lo = rbase.compare(mbase) >= 0 ? rbase : mbase;
      var hi = rend.compare(mend) <= 0 ? rend : mend;
      if (lo.compare(hi) >= 0) continue;
      // hi.sub(lo) is a NativePointer; derive a JS number for the scan span
      // (a single module image always fits a Number).
      var size = ptrToNumber(hi.sub(lo));
      if (size <= 0) continue;
      var found = Memory.scanSync(lo, size, pattern);
      for (var j = 0; j < found.length; j++) {
        hits.push({
          address: found[j].address,
          rangeBase: rbase,
          rangeEnd: rend,
        });
      }
    }
    return hits;
  }

  function ptrToNumber(p) {
    // NativePointer -> Number for lengths that always fit a module image.
    var s = p.toString();
    return parseInt(s, 16);
  }

  // --- resolution: one hook descriptor -> absolute entry address. -------------
  // Returns {address, rva, matchCount} or throws Error(reason).
  function resolve(hook, module) {
    if (hook.via === "export") {
      var exp = Module.getExportByName(module.name, hook.export);
      if (!exp || exp.isNull()) throw new Error("export '" + hook.export + "' not found");
      if (hook.exportOffset) exp = exp.add(hook.exportOffset);
      requireExecutableAddress(exp, module);
      return { address: exp, rva: rvaOf(exp, module), matchCount: 1 };
    }
    if (hook.via === "rva") {
      var offset = boundedRva(hook.rva, module);
      var addr = module.base.add(offset);
      requireExecutableAddress(addr, module);
      return { address: addr, rva: rvaOf(addr, module), matchCount: 1 };
    }
    if (hook.via === "signature") {
      var hits = scanUnique(module, hook.pattern);
      if (hits.length === 0) throw new Error("signature not found");
      if (hits.length !== 1) throw new Error("signature ambiguous: " + hits.length + " matches");
      var hit = hits[0];
      var entry = hit.address;
      if (hook.entryDelta) entry = entry.add(hook.entryDelta);
      if (
        entry.compare(hit.rangeBase) < 0 ||
        entry.compare(hit.rangeEnd) >= 0
      ) {
        throw new Error(
          "signature entry delta leaves the matching executable range"
        );
      }
      requireExecutableAddress(entry, module);
      return { address: entry, rva: rvaOf(entry, module), matchCount: 1 };
    }
    throw new Error("unknown resolve mode '" + hook.via + "'");
  }

  function boundedRva(value, module) {
    var text = String(value);
    if (!/^0x[0-9a-f]+$/i.test(text)) throw new Error("rva must be hexadecimal");
    var offset = parseInt(text, 16);
    if (!Number.isSafeInteger(offset) || offset < 0 || offset >= module.size) {
      throw new Error("rva is outside module '" + module.name + "'");
    }
    return offset;
  }

  function requireExecutableAddress(address, module) {
    var moduleEnd = module.base.add(module.size);
    if (
      moduleEnd.compare(module.base) <= 0 ||
      address.compare(module.base) < 0 ||
      address.compare(moduleEnd) >= 0
    ) {
      throw new Error("resolved address is outside module '" + module.name + "'");
    }
    var range = Process.findRangeByAddress(address);
    if (!range || !range.protection || range.protection.indexOf("x") < 0) {
      throw new Error("resolved address is not in an executable range");
    }
    var rangeEnd = range.base.add(range.size);
    if (address.compare(range.base) < 0 || address.compare(rangeEnd) >= 0) {
      throw new Error("resolved address is not in an executable range");
    }
  }

  function rvaOf(addr, module) {
    // NativePointer.toString(16) already carries the "0x" prefix; do not double it.
    return addr.sub(module.base).toString(16);
  }

  // ---------------------------------------------------------------------------
  // Startup sequence (plan Part 4).
  // ---------------------------------------------------------------------------
  var STATE = {
    module: null,
    listeners: [], // {id, listener, hook, entry, disabled}
    installed: [], // ready-inventory entries
  };

  function main() {
    var cfg = CONFIG;
    if (!cfg || typeof cfg !== "object") {
      diag("error", "no __BEEHOOK__ config present");
      return;
    }

    var module = Process.findModuleByName(cfg.module);
    if (!module) {
      // A missing target module is fatal but SAFE: report and install nothing.
      diag("error", "target module not found: " + cfg.module);
      return;
    }
    STATE.module = module;

    var installedHooks = [];
    var failed = [];
    var hooks = cfg.hooks || [];
    for (var i = 0; i < hooks.length; i++) {
      var hook = hooks[i];
      if (hook.enabled === false) continue;
      try {
        var hookModule = moduleForHook(hook);
        var res = resolve(hook, hookModule);
        installOne(hook, res);
        installedHooks.push({
          id: hook.id,
          via: hook.via,
          rva: res.rva,
          matchCount: res.matchCount,
        });
      } catch (e) {
        failed.push({ id: hook.id, reason: String(e && e.message ? e.message : e) });
      }
    }

    STATE.installed = installedHooks;

    emit(
      {
        t: "ready",
        agent: 1,
        pid: Process.id,
        arch: Process.arch,
        runtime: (typeof Script !== "undefined" && Script.runtime) || "unknown",
        module: { name: module.name, base: module.base.toString() },
        hooks: installedHooks,
        failed: failed,
      },
      null
    );
  }

  // Attach an interceptor for one resolved hook. Records the listener keyed by
  // id so the RPC surface can remove exactly one hook (detach cleanup).
  function installOne(hook, res) {
    var descriptor = {
      id: hook.id,
      listener: null,
      hook: hook,
      entry: res.address,
      disabled: false,
    };
    var listener = Interceptor.attach(res.address, {
      onEnter: function (args) {
        if (descriptor.disabled) return;
        onEnter(descriptor, this, args);
      },
    });
    descriptor.listener = listener;
    STATE.listeners.push(descriptor);
  }

  function isInstalled(id) {
    for (var i = 0; i < STATE.listeners.length; i++) {
      if (STATE.listeners[i].id === id) return true;
    }
    return false;
  }

  function moduleForHook(hook) {
    var name = typeof hook.module === "undefined" ? CONFIG.module : hook.module;
    if (typeof name !== "string" || !name) throw new Error("hook module is required");
    var module = Process.findModuleByName(name);
    if (!module) throw new Error("hook module not found: " + name);
    return module;
  }

  // Install one descriptor at runtime (host RPC). Returns {ok, rva?|reason}.
  // Refuses a duplicate id and refuses to run before the module is resolved.
  function rpcInstall(hook) {
    if (!STATE.module) return { ok: false, reason: "module not resolved" };
    if (!hook || !hook.id) return { ok: false, reason: "descriptor missing id" };
    if (isInstalled(hook.id)) return { ok: false, reason: "duplicate hook id '" + hook.id + "'" };
    try {
      var res = resolve(hook, moduleForHook(hook));
      installOne(hook, res);
      var entry = { id: hook.id, via: hook.via, rva: res.rva, matchCount: res.matchCount };
      STATE.installed.push(entry);
      return { ok: true, rva: res.rva, matchCount: res.matchCount };
    } catch (e) {
      return { ok: false, reason: String(e && e.message ? e.message : e) };
    }
  }

  // Remove one hook by id (host RPC). Returns true iff a hook was detached.
  function rpcRemove(id) {
    var removed = false;
    var kept = [];
    for (var i = 0; i < STATE.listeners.length; i++) {
      var l = STATE.listeners[i];
      if (l.id === id) {
        l.disabled = true;
        try {
          l.listener.detach();
        } catch (e) {
          /* detach is best-effort; never let teardown throw */
        }
        removed = true;
      } else {
        kept.push(l);
      }
    }
    STATE.listeners = kept;
    STATE.installed = STATE.installed.filter(function (h) {
      return h.id !== id;
    });
    return removed;
  }

  // Detach every hook (detach cleanup on session end / target exit). Returns
  // the number of listeners removed.
  function rpcDetachAll() {
    var n = STATE.listeners.length;
    for (var i = 0; i < STATE.listeners.length; i++) {
      STATE.listeners[i].disabled = true;
    }
    for (var j = 0; j < STATE.listeners.length; j++) {
      try {
        STATE.listeners[j].listener.detach();
      } catch (e) {
        /* best-effort */
      }
    }
    STATE.listeners = [];
    STATE.installed = [];
    return n;
  }

  // Placeholder callback; the text-emission slice implements the real read path.
  function onEnter(descriptor, invocation, args) {
    var hook = descriptor.hook;
    try {
      if (descriptor.disabled) return;
      var basePtr = resolvePointerSource(hook, invocation);
      if (basePtr === null || basePtr.isNull()) return; // null pointer: nothing to read, no crash
      var strPtr = walkDeref(hook, basePtr);
      if (strPtr === null || strPtr.isNull()) return;
      if (hook.padding) strPtr = strPtr.add(hook.padding);

      var maxBytes = clampCeiling(hook.maxBytes);
      var length = resolveLength(hook, invocation, strPtr, maxBytes);
      if (length <= 0) return;
      if (length > maxBytes) length = maxBytes;

      // Validate the whole span is inside one readable range before touching it.
      // The pre-check is what keeps the game alive (plan Part 4): a bad pointer
      // is contained here instead of faulting the target.
      if (!spanReadable(strPtr, length)) return;

      var buf = strPtr.readByteArray(length);
      if (!buf) return;
      if (descriptor.disabled) return;

      emit(
        {
          t: "text",
          id: hook.id,
          threadId: invocation.threadId,
          callSite: callSiteRva(invocation),
          len: length,
          unit: hook.unit,
          encoding: hook.encoding,
        },
        buf
      );
    } catch (e) {
      // A read fault or unexpected shape degrades to silence for this event; the
      // agent never lets a target-side exception escape a callback (D16).
      diag("warn", "hook '" + hook.id + "' skipped an event: " + (e && e.message ? e.message : e));
    }
  }

  // Resolve the base pointer the hook reads from: a named register or the
  // entry-frame stack slot the host computed (plan Part 4; the negative-offset
  // to register-name mapping was already resolved host-side).
  function resolvePointerSource(hook, invocation) {
    if (hook.from === "reg") {
      var ctx = invocation.context || {};
      var v = ctx[hook.reg];
      if (v === undefined || v === null) return null;
      return v;
    }
    if (hook.from === "stack") {
      var sp = stackPointer(invocation);
      if (sp === null) return null;
      var slot = sp.add(hook.offset || 0);
      if (!spanReadable(slot, Process.pointerSize)) return null;
      return slot.readPointer();
    }
    return null;
  }

  function stackPointer(invocation) {
    var ctx = invocation.context || {};
    // Frida names the stack pointer rsp (x64) / esp (ia32) / sp (arm64).
    return ctx.rsp || ctx.esp || ctx.sp || null;
  }

  // Follow the deref chain: each element adds an offset then dereferences.
  function walkDeref(hook, ptr0) {
    var p = ptr0;
    var chain = hook.deref || [];
    for (var i = 0; i < chain.length; i++) {
      p = p.add(chain[i]);
      if (!spanReadable(p, Process.pointerSize)) return null;
      p = p.readPointer();
      if (p === null || p.isNull()) return null;
    }
    return p;
  }

  // Clamp a hook's declared maxBytes against the session ceiling (config-wide).
  function clampCeiling(maxBytes) {
    var ceiling = (CONFIG && CONFIG.maxTextBytes) || 65536;
    var m = maxBytes | 0;
    if (m <= 0) return 0;
    return m < ceiling ? m : ceiling;
  }

  // Resolve the number of bytes to read for one event.
  function resolveLength(hook, invocation, strPtr, maxBytes) {
    var mode = hook.lenMode;
    var unit = hook.unit || 1;
    if (mode === "fixed") {
      return hook.fixedBytes | 0;
    }
    if (mode === "arg") {
      // Length lives in another entry-frame slot; count is in code units.
      var sp = stackPointer(invocation);
      if (sp === null) return 0;
      var slot = sp.add(hook.lenOffset || 0);
      if (!spanReadable(slot, 4)) return 0;
      var count = slot.readU32();
      return Math.min(count * unit, maxBytes);
    }
    if (mode === "char") {
      // Single code unit; for legacy DBCS a lead byte pulls its trailing byte.
      if (unit === 2) return 2;
      var b0 = readByteSafe(strPtr);
      if (b0 === null) return 0;
      if (isLeadByte(hook, b0)) return 2;
      return 1;
    }
    // "scan": forward scan for a run of nulRun terminator code units.
    return scanLength(hook, strPtr, unit, hook.nulRun || 1, maxBytes);
  }

  function scanLength(hook, strPtr, unit, nulRun, maxBytes) {
    var i = 0;
    while (i + unit <= maxBytes) {
      // Read one code unit; a non-readable byte ends the string safely.
      var allZero = true;
      for (var k = 0; k < unit; k++) {
        var b = readByteSafe(strPtr.add(i + k));
        if (b === null) return i; // ran off a readable range: stop before it
        if (b !== 0) allZero = false;
      }
      if (allZero) {
        // Confirm a full terminator run of `nulRun` code units.
        if (isTerminatorRun(strPtr, i, unit, nulRun)) return i;
      }
      i += unit;
    }
    return maxBytes - (maxBytes % unit);
  }

  function isTerminatorRun(strPtr, at, unit, nulRun) {
    for (var u = 0; u < nulRun; u++) {
      for (var k = 0; k < unit; k++) {
        var b = readByteSafe(strPtr.add(at + u * unit + k));
        if (b === null) return true; // treat an edge as a terminator
        if (b !== 0) return false;
      }
    }
    return true;
  }

  function isLeadByte(hook, b) {
    var ranges = hook.leadRanges || [];
    for (var i = 0; i < ranges.length; i++) {
      if (b >= ranges[i][0] && b <= ranges[i][1]) return true;
    }
    return false;
  }

  function readByteSafe(p) {
    if (!spanReadable(p, 1)) return null;
    try {
      return p.readU8();
    } catch (e) {
      return null;
    }
  }

  // Is [addr, addr+size) entirely inside one readable range? This is the guard
  // that turns a wild pointer into a dropped event instead of an access fault.
  function spanReadable(addr, size) {
    if (size <= 0) return false;
    var r = Process.findRangeByAddress(addr);
    if (!r) return false;
    if (r.protection[0] !== "r") return false;
    var end = addr.add(size);
    var rend = r.base.add(r.size);
    return addr.compare(r.base) >= 0 && end.compare(rend) <= 0;
  }

  function callSiteRva(invocation) {
    var ra = invocation.returnAddress;
    if (!ra || !STATE.module) return null;
    var rangeMod = Process.findModuleByName(STATE.module.name);
    if (!rangeMod) return null;
    // Only report a call site inside the target module image.
    var base = rangeMod.base;
    var end = base.add(rangeMod.size);
    if (ra.compare(base) < 0 || ra.compare(end) >= 0) return null;
    return STATE.module.name + "+0x" + ra.sub(base).toString(16).replace(/^0x/, "");
  }

  main();

  // rpc.exports is the host<->agent control surface (install/remove/status).
  rpc.exports = {
    status: function () {
      return {
        module: STATE.module ? STATE.module.name : null,
        pid: Process.id,
        arch: Process.arch,
        installed: STATE.installed.map(function (h) {
          return h.id;
        }),
        hooks: STATE.installed.slice(),
      };
    },
    install: function (descriptor) {
      return rpcInstall(descriptor);
    },
    remove: function (id) {
      return rpcRemove(id);
    },
    detachAll: function () {
      return rpcDetachAll();
    },
  };
})();
