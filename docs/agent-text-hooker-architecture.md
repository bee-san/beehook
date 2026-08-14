# 0xDC00/agent — Architecture and Implementation Reference

Upstream: <https://github.com/0xDC00/agent> (GUI, release-only)\
Scripts:  <https://github.com/0xDC00/scripts> (the actual API surface)

Analyzed: 2026-08-14

## Purpose of this document

Agent is a script-driven text hooker: it injects JavaScript into a running game
(or emulator, or managed runtime) with Frida, extracts dialogue text from
process memory at the moment the engine produces it, and forwards that text to
consumers (clipboard, WebSocket, overlay, machine translation).

This document describes how it works at implementation level, and is written to
be sufficient for someone building an equivalent tool. It covers the process
model, the host/agent RPC protocol, the script contract, every hooking
technique the script library uses, text decoding, line assembly, and the output
contracts.

Companion document: [`mages-ocrless-hook-analysis.md`](./mages-ocrless-hook-analysis.md),
which analyses a different tool (GameSentenceMiner) solving a narrower version
of the same problem. The contrast between the two is discussed in
[Design comparison](#design-comparison-agent-vs-gamesentenceminer).

## Provenance and confidence

What this analysis is based on:

- `0xDC00/agent` at commit `cc12308`. This repository contains only `README.md`
  and `.gitignore`. **The GUI is not open source**; it ships as a prebuilt
  Electron binary. Everything about GUI internals below is inferred from the
  protocol the agent side speaks.
- `0xDC00/scripts` at HEAD (574 JavaScript files, GPL-licensed). This is where
  all the substance is: platform libraries, engine libraries, and ~550
  per-title scripts.
- `scripts/libLoader.js` — the injected Frida agent runtime, shipped as a
  minified Browserify bundle. It was beautified locally and read directly. This
  is the authoritative source for the host protocol and the injected global
  API.
- `scripts/libLoader.js.qjs` — the same bundle precompiled to QuickJS bytecode
  (magic `02 be`). Inspected via string extraction only.

Confidence is marked inline where a claim is inferred rather than read.

## Component model

Three runtimes, not two. This is the single most important structural fact.

```text
┌──────────────────────────────────────────────────────────────────────┐
│ agent.exe  (Electron)                                                │
│                                                                      │
│  ┌────────────────────────────┐   ┌──────────────────────────────┐   │
│  │ Renderer (Vue) — "host"    │   │ Node/Electron main           │   │
│  │  __vue    settings state   │   │  fs, clipboard, screen snip  │   │
│  │  __translate  active NMT   │   │  ipc targets                 │   │
│  │  __nmtEngine  NMT registry │   └──────────────────────────────┘   │
│  │  libWebSocket.js  server   │                                      │
│  │  libOverlay.js    overlay  │      HOST-SIDE SCRIPTS run here      │
│  │  libTranslate*.js NMT      │      (Node + DOM available)          │
│  └────────────┬───────────────┘                                      │
│               │ Frida message channel (send / recv, JSON + binary)   │
└───────────────┼──────────────────────────────────────────────────────┘
                │
┌───────────────┼──────────────────────────────────────────────────────┐
│ Target process (game / emulator)                                     │
│  ┌────────────▼───────────────┐                                      │
│  │ Frida agent — QuickJS or V8│      TARGET-SIDE SCRIPTS run here    │
│  │  libLoader.js runtime      │      (Frida API, no Node, no DOM)    │
│  │   trans, Breakpoint, rpc   │                                      │
│  │   custom require()         │                                      │
│  │  → mission script          │                                      │
│  │  → libYuzu / libMono / ... │                                      │
│  └────────────────────────────┘                                      │
└──────────────────────────────────────────────────────────────────────┘
```

A file in the scripts repository belongs to exactly one of these runtimes, and
nothing in the filename says which. You tell them apart by what they touch:

| Runtime | Marker | Examples |
|---|---|---|
| Target (Frida) | Uses `Interceptor`, `Process`, `Memory`, `trans`, `Breakpoint` | `libYuzu.js`, `libMono.js`, `PC_HCode.js`, all per-title scripts |
| Host (renderer) | Uses `require('ws')`, `fetch`, `document`, `addEventListener`, `ipc` | `libWebSocket.js`, `libOverlay.js`, `libTranslate*.js` |
| Host (Android WebView) | `libLoaderAgent.js` shims Node/Electron onto an Android WebView | mobile builds only |

If Barry builds his own, this split is worth keeping deliberately: text
*acquisition* needs the target's address space; text *delivery* (HTTP, sockets,
translation, UI) needs Node and a DOM. Trying to do delivery from inside the
Frida agent means reimplementing HTTP and TLS in a sandbox that has neither.

## Distribution layout

From `agent/README.md`:

```text
agent.exe               <-- GUI
-data
  ├─scripts             <-- user scripts (synced from the scripts repo)
  └─user-data           <-- Electron cache
```

The GUI ships an auto-updater that syncs `data/scripts` from the scripts
repository, so shipping new game support requires no application release. This
is a significant operational property: the hook logic has a completely
different release cadence from the binary.

`libUI.js` references `../../resources/app/dist/bundle.css`, confirming a
standard Electron `resources/app` layout and that script-provided HTML is
rendered inside the application's own renderer.

## Injection and runtime selection

Frida does the attaching. Two modes are visible in script comments:

- **Attach** to an already-running process (the normal case).
- **Run/spawn**, required when hooks must be in place before the target
  initializes. `PC_JavaScript_Tyrano+.js:12` states the limitation explicitly:
  "AGENT RUN (does not support Attach/Detach; Select path to EXE instead
  drag-n-drop)". `libRyujinx.cjs` similarly requires relaunching the emulator
  and attaching *before* booting a game, because it must hook the .NET JIT
  before target methods are compiled.

Two JavaScript engines are supported, and the choice is user-visible. The V8
bundle emits `libRyujinx.js not found! Please switch to QuickJS runtime.`
(`libLoader.js`, entry module) — the Ryujinx backend exists only in the
QuickJS build. `libLoader.js.qjs` is that build, precompiled to bytecode to
avoid parsing ~300 KB of JavaScript at every injection.

Implementation note for Barry: precompiling the agent bundle to QuickJS
bytecode is a cheap, large win on attach latency. Frida supports loading
bytecode directly.

## Bootstrap sequence

`libLoader.js` entry point, verbatim after beautification:

```js
function main() {
    console.log("[+] Script Init");
    const e = "./libInit_global.js",
          t = fs_readFileSync(e, "utf8");
    null !== t && Script.evaluate(e, t);
    const r = remote_execute.apply("__mission");
    require(r), console.log("[+] Agent loaded: " + r)
}
```

Ordered:

1. The bundle installs its globals (see [Injected global API](#injected-global-api)).
2. It asks the host to read `./libInit_global.js`. If present, it is evaluated
   first. This is the user's global prelude — a per-installation hook for
   defaults and monkey-patches that must apply to every script. A missing file
   returns `null` and is skipped silently.
3. It asks the host for `__mission` — the path of the script the user selected.
4. It `require()`s that path. The mission script is the entry module.

There is no manifest, no capability declaration, and no target validation in
this path. The user picks a script; the script runs. Contrast with
GameSentenceMiner, which pins an exact executable SHA-256 before attaching.
Agent's model is far more flexible and has no fail-closed property at all: a
script written for build 1.0.1 will happily read garbage addresses in 1.0.2.
Scripts compensate by hand — see [Version and build handling](#version-and-build-handling).

## Host RPC protocol

Everything the agent cannot do itself is a message to the host over Frida's
`send()` / `recv()` channel. Every message is a JSON object with a `cmd` field.

### Calling convention

Fire-and-forget:

```js
send({ cmd: 'copy', text: s });
```

Synchronous request/response, using a monotonic-ish correlation key and a
blocking wait:

```js
const key = Date.now();
send({ cmd: 'prompt', text: msg, default: dflt, key: key });
let result;
recv(key, (msg) => { result = msg.result }).wait();
return result;
```

`recv(key, cb).wait()` blocks the agent's JS thread until the host replies with
that key. This makes host calls look like ordinary synchronous functions
(`fs_readFileSync`, `prompt`, `localStorage.getItem`), which is what makes
scripts readable — at the cost of a full round trip per call and a deadlock
risk if the host ever fails to answer. `Date.now()` as the key is a collision
hazard for calls issued in the same millisecond; in practice the blocking wait
serializes them.

Binary payloads ride Frida's second `send()` argument:

```js
send({ cmd: 'writeBytes', path: p, key: key }, arrayBuffer);
```

### Command table

Read from `libLoader.js`. This is the complete set of `cmd` values the agent
emits.

| `cmd` | Direction | Fields | Purpose |
|---|---|---|---|
| `copy` | → host | `text` | **The main text egress.** Emit one extracted line. |
| `eval` | → host, replies | `func`, `args`, `key` | Invoke a named host function. |
| `writeBytes` | → host, replies | `path`, `key` + binary | Write a binary file. |
| `prompt` | → host, replies | `text`, `default`, `key` | Modal input dialog. |
| `loadHtml` | → host | `text`, `fileName` | Render script-provided HTML in the host. |
| `detach` | → host | — | Terminate the session. |
| `re_attach` | → host | `script` | Detach and re-attach, running `script`. |
| `getScripts` | → host, replies | `key` | Enumerate available scripts. |
| `setTargetID` | → host | `id` | Set the target identifier. Presumed source of the `id` field in WebSocket output. |
| `rpc_send` | → host | `func`, `args` | Push an event to script-loaded HTML. |
| `rpc_invoke` | → host, replies | `func`, `args`, `key` | Call a function in script-loaded HTML. |
| `localStorage_*` | → host | `args`, `key` | `getItem`/`setItem`/`removeItem`/`clear`/`key`/`length`/`keys`. |
| `sessionStorage_*` | → host | `args`, `key` | Same, session-scoped. |

`eval` is the general escape hatch; `func` names a host-side function. Named
functions observed in use:

```text
__mission          selected script path
__dirname          scripts directory (used as the module resolution root)
fs_readFileSync    (path, encoding) -> string | null
fs_writeFileSync   (path, text)
fs_realpathSync    (path) -> string
path_dirname       (path) -> string
_statPath          (path, base) -> { path, isFile, isDir, errno }
evalJs             (source) — evaluate in the host
```

`_statPath` is the interesting one: module resolution runs in the agent but
every filesystem probe is a blocking IPC round trip to the host. Resolving one
`require()` costs several. Caching matters — and the loader does cache resolved
modules by realpath.

### Web Storage as cross-session state

`localStorage` and `sessionStorage` are exposed inside the agent as
Proxy-wrapped synchronous objects backed by the renderer's Web Storage. The
proxy implements `ownKeys` (via `sessionStorage_keys`) and a `length` getter, so
`Object.keys(sessionStorage)` works.

Values are structured, not strings — `sessionStorage.setItem('Yuzu_' + Date.now(), { guest, host })`
round-trips as an object, so the host is serializing.

This is load-bearing, not a convenience. `libYuzu.js:741` replays it:

```js
Object.keys(sessionStorage).map((key) => {
    const value = sessionStorage.getItem(key);
    if (key.startsWith('Yuzu_') === true) {
        const em_address = value.guest;
        const entrypoint = ptr(value.host);
        jitAttach(em_address, operations[em_address.toString(10)], ...);
    }
});
```

Because a JIT-compiled block is only observable at the moment it is compiled,
re-attaching to a *running* emulator would otherwise lose every mapping learned
before detach. Persisting guest→host pairs in the host's `sessionStorage`
survives agent teardown. Prefixes in use: `Yuzu_`, `PSP_`, `dbx_`, `JIT_`,
`NET_*`, plus `ASLR_Offset`, `NCE`, `Initialize_Params`.

**Design lesson:** any hooker that learns runtime facts (JIT mappings, resolved
signatures, ASLR bases) should persist them outside the injected agent, keyed by
session, so detach/re-attach is cheap.

## Injected global API

Installed by `libLoader.js` on top of the standard Frida API.

### Text egress: `trans`

```js
trans.send(text)                 // send one line now
trans.send(fn)                   // -> wrapped callback; sends fn's return value
trans.send(fn, mode)             // -> wrapped callback with line-assembly policy
trans.replace(fn [, exclusive])  // register a text transform
trans._copy(text)                // bypass _send's null check
```

`_send` drops `null` (that is the idiomatic "not text, ignore" return from a
handler); anything else goes to `send({cmd:'copy', text})`.

`trans.replace(fn)` **prepends** to the transform chain — the most recently
registered replacer runs first, then earlier ones. `trans.replace(fn, true)`
discards the existing chain instead of extending it. Per-title scripts use this
for name substitution and control-code stripping; see
`NS_01001DC01486A000_Tsukihime.js:11`, which registers ~80 regex replacements
before any hook is installed.

### `trans.send` line-assembly modes

The second argument is the whole line-assembly policy, and it is the most
easily misread part of the API. All modes return a function you install as your
hook callback.

| `mode` | Behaviour |
|---|---|
| `0` / omitted | Pass-through. Send `fn`'s result on every call. |
| `N > 0` | Trailing-edge debounce. Only the last call in an `N` ms burst is evaluated and sent. |
| `-N` | Leading-edge throttle. Send immediately, suppress until `N` ms of quiet; logs `>>>` when the window closes. |
| `"N"` | First-and-last. Capture the first result of a burst; if more than one call arrived, re-evaluate `fn` with the *last* call's arguments and send `first + "\n" + last`. |
| `"N+<sep>+"` | Accumulate in call order for `N` ms idle, then send `parts.join(sep)`. |
| `"N-<sep>-"` | Same, but `unshift` — reverse order. For engines that emit lines bottom-up. |

Separator parsing, from `libLoader.js` (`/(^\d+\+)(.*)(\+$)/s`) and confirmed
by the worked examples in `PC_HCode.js:19`:

```text
'200+'     => 200 ms, separator '\n'   (regex does not match; \n is the default)
'200++'    => 200 ms, separator ''     (empty — glyph-at-a-time engines)
'200+ +'   => 200 ms, separator ' '
```

One behavioural asymmetry worth knowing: when the separator is `'\n'`, the
accumulator skips `null` and drops *consecutive duplicate* fragments. With any
other separator it accumulates everything unconditionally. That difference is
what makes `'200++'` correct for per-character hooks (every glyph matters, even
a repeated one) and `'200+'` correct for per-line hooks (a re-rendered
identical line is noise).

This is a good design to copy. Text hooks fire at whatever granularity the
engine happens to use — per glyph, per line, per ruby run, twice for a
measurement pass. Pushing burst-assembly into the framework as a declarative
mode string keeps 550 per-title scripts from each reimplementing a debouncer.
`PC_HCode.js:41` nevertheless hand-rolls its own equivalent, which suggests the
mode strings did not quite cover its needs.

### `Breakpoint` — the primary hooking primitive

Lazily installed via `Object.defineProperty(globalThis, 'Breakpoint', {...})`.

```js
const bp = Breakpoint.add(address, function (regs) { /* this.context, this.threadId */ });
Breakpoint.remove(bp);
Breakpoint.removeAll();
Breakpoint.threadId          // the thread that installed it
hwbp.add(a, _, _, cb) / hwbp.remove(bp)   // compatibility alias
```

There are two entirely different implementations behind that name.

**Real INT3 breakpoints** are used only when all of these hold:

- `Process.arch` is `x64` or `ia32`, and
- `Process.platform === 'windows'`, and
- `globalThis.useBreakPoint !== false`, and
- `ntdll.dll!wine_get_version` is absent (i.e. not running under Wine).

**Otherwise it silently degrades** to `Interceptor.attach(address, {onEnter: cb})`,
and `removeAll` becomes `Interceptor.detachAll()`.

The INT3 implementation:

1. `Process.setExceptionHandler(handler)` is installed once.
2. `Memory.protect(address, 1, 'rwx')`, original byte saved, `0xCC` written.
3. On a `breakpoint` exception, a `GMutex` (allocated by a small inline
   `CModule` over glib) is taken — restoring a byte and single-stepping is a
   process-global race, so handling is serialized across threads.
4. The user callback is invoked on the faulting thread with a synthesized
   `this` carrying `threadId` and `context`. Notably it is skipped when the
   fault happens on the agent's own thread.
5. Resume takes one of two paths:
   - **Single-step:** restore the original byte, set the trap flag in the live
     native context (`nativeContext + 192` on ia32, `+ 68` on x64 — the `EFlags`
     offset in the respective `CONTEXT` struct; `|= 0x100`), and re-arm `0xCC`
     on the following `single-step` exception.
   - **Relocation ("softStep"):** at install time, `X86Relocator` copies the
     first instruction to a fresh RWX page and appends a `jmp` back to the
     following instruction. Resuming is then just `context.pc = softStep` — the
     `0xCC` never leaves the original address, no trap flag, no re-arm, no
     window during which another thread can run past a disarmed breakpoint.

Removal restores the original byte but defers deleting the bookkeeping entry by
500 ms, so a breakpoint that fires concurrently with its own removal is handled
rather than treated as a foreign exception. `rpc.exports.dispose` is chained to
disarm everything on unload.

**Why not just use `Interceptor`?** Because the primary targets are JIT caches.
Frida's `Interceptor` rewrites the prologue and relocates instructions, which
assumes the code is stable. Emulator JIT code is invalidated, recompiled, and
re-emitted at the same addresses constantly; `libPPSSPP.js:22` names the
failure mode directly — `// Fix Interceptor freeze (rejit same address)`.
`libYuzu.js:414` keeps the `Interceptor` version commented out with
`// detach = hook removed, but freeze`. A one-byte INT3 is the minimum-footprint
hook and survives what trampolines do not.

**For Barry:** this is the crux design decision in the whole project. If you are
hooking static native code, `Interceptor`-style trampolines are fine and much
faster. If you are hooking generated code, you want single-byte traps plus an
exception handler, and you need the relocation trick to avoid the disarm window.
Budget for it being Windows-x86-only unless you write the equivalent for each
platform's signal/exception model.

### Encoding-aware pointer readers

The bundle vendors **iconv-lite** and reimplements `TextEncoder`/`TextDecoder`
on top of it, so any iconv label works — including the legacy Japanese codepages
that matter here and that the WHATWG-standard classes will not give you.

Added to `NativePointer.prototype`:

```text
readShiftJisString([len])   Shift-JIS (CP932)
readUtf8String2([len])      UTF-8 via iconv (not Frida's built-in)
readUtf16StringLE/BE([len]) UTF-16, both endiannesses
readUtf32StringLE/BE([len]) UTF-32, both endiannesses
readMonoString()            Mono/.NET System.String, 64-bit layout: length at +16, chars at +20
readMonoString32()          same, 32-bit layout: length at +8, chars at +12
```

With `len` omitted, each scans forward for a terminator of the appropriate
width (1/2/4 bytes) before decoding. Big-endian UTF-16/32 readers exist because
the guest platforms include big-endian consoles.

### Other globals

```text
prompt(text, default)        blocking modal input
loadHtml(html, fileName)     render HTML in the host
localStorage / sessionStorage synchronous Web Storage proxies
remote_execute               .call('hostFn', ...args) -> result
fs_readFileSync / fs_writeFileSync / fs_realpathSync / path_dirname / _statPath
rpc.send(fn, ...args)        push to script-loaded HTML (fire and forget)
rpc.invoke(fn, ...args)      call into script-loaded HTML -> Promise
rpc.sendSync(fn, ...args)    same, blocking
Agent.detach() / .re_attach(script) / .loadHtml() / .loadHtmlFromFile(path)
Agent.getScripts() / .setTargetID(id) / .evalJs(src) / .fs / .path
Function.prototype.bind_(thisArg, ...appendedArgs)
```

`bind_` differs from `bind` in two ways that scripts rely on: extra arguments
are **appended** after the call-site arguments rather than prepended, and a
`null` `thisArg` preserves the call-site `this`. Hook tables use it to
parameterize one shared handler:

```js
0100A460141B8001: { [0x80013f20 - 0x80004000]: mainHandler.bind_(null, 0, "name") }
```

## Script contract

### Metadata header

A Greasemonkey-style block, present in 558 of the scripts:

```js
// ==UserScript==
// @name         [01001DC01486A000] 月姫 -A piece of blue glass moon-
// @version      1.0.1, 1.0.2
// @author       [DC]
// @description  Yuzu, Tsukihime
// * Aniplex (アニプレックス)
// KnowIssue: Prologue video (missed)
// ==/UserScript==
```

Only `@name`, `@version`, `@author`, `@description` are used with any
consistency. `@version` is the *game* version(s) supported, not the script's.
There is no `@match`, so nothing binds a script to a process — selection is
manual in the GUI. Free-form conventions carry the rest: publisher lines
prefixed `*`, and `KnowIssue:` for known gaps.

Filenames carry the routing information a `@match` would:

```text
NS_01001DC01486A000_Tsukihime.js        Switch, title ID
PSVita_PCSG00460_Norn9.js               Vita, title ID
PSP_ULJM05713_....js                    PSP
3DS_Japan_Exstetra.js                   3DS, region
PS2_/PS3_/PC98_                         other consoles
PC_Steam_Unity_AKAIITO.js               PC, storefront, engine
HCode/v19841_Nora_To_Oujo....js         H-code scripts, keyed by engine build
```

### Module system

The agent implements CommonJS itself, on top of host-RPC filesystem calls
(`libLoader.js`, entry module). Each module is wrapped and evaluated:

```js
Script.evaluate(path,
  `(()=>function (exports, require, module, __filename, __dirname) { ${source}\n })()`
    + `//@ sourceURL=file:///${path.replace(/\\/g,'/')}`
).call({}, m.exports, m.require, m, m.filename, m.path)
```

Consequences that scripts depend on:

- **`return` is legal at top level** — every script is a function body.
  `libTranslate.js` uses this to be dual-mode: `module.exports = {...}` when
  required, `return ['Google','DeepL',...]` when the host evaluates it just to
  enumerate available engines.
- **`module.parent === null` identifies the entry script**, since the mission
  is required with no parent. This is the standard guard, used two ways:

  ```js
  // libraries refuse to be the mission
  if (module.parent === null) { throw "I'm not a text hooker!"; }

  // PC_HCode.js: usable as a library *or* standalone, prompting for a code
  if (module.parent === null) {
      setImmediate(() => { const hcode = prompt('Enter hook code (H-Code)...'); ... });
  }
  ```
- `sourceURL` is emitted so stack traces and debuggers map to real paths.
- Resolution supports `.json`, directories with `package.json#main`, then
  `index.js`/`main.js`, and implicit `.js`. Modules are cached by realpath.
- `libUI.js:15` derives a settings key from `module.parent.filename` — a module
  can identify its requirer.

### Script-settable globals

Configuration is by global assignment before requiring a library. Ugly, but it
is the actual contract, so it needs documenting:

| Global | Read by | Meaning |
|---|---|---|
| `gameVer` | 543 scripts | Selects the hook table for a game build. |
| `ARM` | `libYuzu.js:41` | Guest is 32-bit ARM; changes the guest base address and register width. |
| `useBreakPoint` | `libLoader.js` | `false` forces the `Interceptor` fallback. |
| `HCODE_DELAY` | `PC_HCode.js:45` | Line-assembly idle window, default 100 ms. |
| `Is4BytesEncoding` | `libPCMAGES.js:17` | MAGES 4-byte character encoding variant. |
| `__EXTERNAL__` | `libOverlay.js` | Overlay is in a browser, not injected in-app. |
| `__mission`, `__pid`, `__srcLang`, `__dstLang` | mobile loader | Injected session parameters. |

### Version and build handling

There is no hash pinning, so scripts do it by hand. The common idiom is a
version-keyed hook table:

```js
const gameVer = '1.0.2';
const udp101 = { [0x800ac290 - 0x80004000]: mainHandler };
setHook({
    '1.0.0': { /* TODO */ },
    '1.0.1': udp101,
    '1.0.2': udp101            // same executable
}[globalThis.gameVer = globalThis.gameVer ?? gameVer]);
```

Some backends verify. `libYuzu.js:215` hooks `FileSys::NACP::GetVersionString`,
compares against `globalThis.gameVer`, and warns — it does not refuse:

```text
Script version '1.0.1' does not match game version '1.0.2'.
The game may crash, or the script may not work as intended!
```

**Recommendation for a new implementation:** make this a first-class, enforced
concept — hash or version gate, and fail closed. Writing wrong addresses into a
JIT or NCE hook table crashes the target; writing wrong *read* addresses
produces plausible garbage text, which is worse because it looks like it works.

## Hooking techniques by target class

This is the part with the most transferable content: seven materially different
strategies, each matched to what the target actually is.

### 1. Emulator JIT caches — hook the compiler, not the code

Used by `libYuzu.js` (Dynarmic/Switch), `libVita3k.js`, `libCitra.js`,
`libPPSSPP.js`, `libPCSX2.js`, `libRPCS3.js`, `libDOSBoxX.js`. All share one
shape:

```text
1. Locate the JIT's block-registration function.
2. Interceptor.attach it. Each call reveals (guest address -> host entrypoint).
3. If the guest address is in the script's hook table, Breakpoint.add the
   host entrypoint.
4. Persist the pair in sessionStorage so re-attach can replay it.
5. In the callback, reconstruct guest registers from the emulator's JIT state.
```

The target function per emulator:

| Emulator | Hooked function |
|---|---|
| Yuzu/Eden (Dynarmic x64) | `Dynarmic::Backend::X64::EmitX64::RegisterBlock`, falling back to `::Patch` |
| Yuzu (Dynarmic ARM64 host) | `Dynarmic::Backend::Arm64::AddressSpace::RelinkForDescriptor` |
| Vita3k, Citra/Azahar | `EmitX64::RegisterBlock` (older signature, one fewer entrypoint arg) |
| PPSSPP | `Jit::DoJit(u32 em_address, JitBlock*)` — guest address on entry, host entrypoint as return value |
| DOSBox-X | `CreateCacheBlock`, plus `args[2] = 1` to force one opcode per block |
| RPCS3 | pattern-located PPU JIT install path |

Locating them, in `libYuzu.js:429` order of preference: mangled-symbol lookup
via `DebugSymbol.findFunctionsNamed` on Unix and exported names on Android;
byte-pattern scan on Windows where there are no symbols. Windows needs a
separate signature per toolchain (MSVC 2019, MSVC 2022, MinGW GCC, MinGW Clang)
and per emulator fork (yuzu, Eden, Azahar), with the raw bytes of every
historical build retained in comments above each generalized wildcard pattern.
`libYuzu.js:86` is the exemplar. Patterns match somewhere inside the function;
the code then scans *backwards* for the alignment padding (`CC CC CC`) or the
register-save prologue (`41 5? 41 5? 5?`) to find the true entry.

That maintenance burden is the honest cost of this approach. Roughly 380 lines
of `libYuzu.js`'s 918 are address discovery.

The reconstruction step is the clever part. A guest hook callback wants
`regs[0]`…`regs[32]` as if it had hooked guest code, but execution is really in
host JIT code. `libYuzu.js:573` *generates* that accessor with `new Function`,
specialized at load time to arch and memory mode:

```js
// x64 host, AArch64 guest (Dynarmic register allocation)
const regs = context.r15;     // guest register array
const base = context.r13;     // fastmem host base
const args = [ /* 33 entries */ {
    _vm: regs.add(offset).readU64().toNumber(),   // guest value
    get value() { return base.add(this._vm) },     // host pointer for that guest value
    get vm()    { return this._vm },
    set vm(val) { this._vm = val },
    save()      { regs.add(offset).writeU64(this._vm); return this }
}, ... ];
thiz.returnAddress = regs.add(240).readU64().toNumber();  // x30/LR
thiz.context.lr = args[30]; thiz.context.fp = args[29]; thiz.context.sp = args[31];
```

So a script does `regs[2].value` and gets a host pointer it can `readU8()` —
the guest/host translation is invisible. Two translation modes exist:

- **fastmem** (host MMU maps the whole guest address space): `host = base + guest`.
- **page table**: `page = [table + (guest >> 12) * 8]; host = (page + guest) & ~3`,
  with `0xFFFFFFFFF8000000` meaning invalid. `libYuzu.js:598` keeps this path
  for reference but ships fastmem; `libCitra.js:16` ships `isFastMem = false`.

Register-array offsets come from Dynarmic's `a64_jitstate.h` / `a32_jitstate.h`,
cited by URL in the comments. Guest hook addresses in scripts are written as
`0x800ac290 - 0x80004000` — an offset from the Switch code base — and
`setHook` re-adds the base (`0x80004000` for AArch64, `0x204000` for AArch32).

ASLR is handled separately: `libYuzu.js:256` hooks `Kernel::KProcess::Initialize`,
scans the `CreateProcessParameter` struct for the literal `"Application"` to
find the real struct start (a workaround for layout drift), then reads
`program_id` at `+0x10` and `code_address` at `+0x18` to compute
`aslrOffset = code_address - guestBase`. The title ID recovered here is what
lets one script carry hook tables for several title IDs.

### 2. Native guest execution (NCE) — different mechanism, same API

When `code_address` is above `0x80000000`, the emulator is running guest code
natively rather than through the JIT, and there is no compile event to hook.
`libYuzu.js:779` handles this by calling into emulator-provided exports —
`NceInstallExternalHook`, `NceClearAllHooks`, `NceTrampoline`,
`NceRegisterLogCallback` — and then hooking the trampoline, reading guest
registers from the context pointer it is handed.

Those exports do not exist in stock builds; the comment says "Requires a custom
build of Eden to better expose the emulator to Agent." Host addresses are
derived by scanning for the NSO `MOD0` magic (`00 00 00 00 08 00 00 00 4d 4f 44 30`)
to find the module base, then `host = base + (guest - 0x80004000)`.

Worth noting as a pattern: where an upstream project can be persuaded to expose
a hook API, doing so is dramatically cheaper to maintain than signature-scanning
its internals.

### 3. Managed runtimes — resolve through the runtime's own reflection API

`libMono.js` (3157 lines) covers Unity, both Mono JIT and IL2CPP AOT. It does
not scan for anything; it calls the runtime's exported metadata API
(`mono_class_get_field_from_name`, `mono_array_class_get`, …) or the IL2CPP
equivalents (`il2cpp_thread_attach`, `il2cpp_runtime_class_init`,
`il2cpp_method_get_return_type`, …), selected by which exports are present.

The script-facing API is Frida-Java-shaped:

```js
const Mono = require('./libMono.js');
Mono.setHook('' /* image */, 'messageController', 'showMessageCor', 2 /* argc */, {
    onEnter(args) {
        let text = args[1].readMonoString();
        trans.send(cleanText(text));
    }
});
Mono.setHook('', 'KeywordData', 'getKeywordDataOne', 2, {
    onLeave(retVal) {
        const w = retVal.wrap();
        trans.send([w.showName.value, w.readName.value, w.contentText.value].join('\r\n'));
    }
});
```

`setHook` resolves the method, takes its native code address, and uses a plain
`Interceptor.attach` — managed method bodies, once JITted or AOT-compiled, are
stable, so trampolines are safe here. `wrap()` gives typed field access with
marshalling for all the primitive `System.*` types, arrays, and strings;
`unbox()` skips the `MonoObject` header. `Mono.schedule()` marshals a callback
onto Unity's `UnitySynchronizationContext` so script code can touch engine
objects on the right thread. Also exported: `perform`, `findClass`/`use`,
`findMethod`, `findField`, `unityVersion`.

48 scripts use this. It is by far the most productive backend, because method
names are stable across builds where addresses are not — a Unity script keeps
working through patches.

`libUnrealEngine.js` is the UE4 analogue: it locates `GUObjectArray` and
`FNamePool`, walks them to build a full `fullName -> address` function table at
load, and offers `setHookSetText(fullName, cb)` plus an added
`NativePointer.prototype.readFTextString`.

### 4. H-code compatibility — reuse two decades of community hook codes

`PC_HCode.js` (814 lines) parses ITH/AGTH/Textractor hook codes and executes
them on Frida. This is a very high-leverage move: thousands of published codes
for Windows visual novels become usable without reverse-engineering anything.

```js
const { setHook } = require('./PC_HCode.js');
setHook('/HS8@6E300:PJADVJP.bin', {
    blacklist: false,
    threads: { ':$0x15618': true, ':$0x15667': true },
    join: '500+'
});
```

Implementation:

- The full Textractor `HookParamType` flag set is reproduced verbatim
  (`USING_STRING`, `USING_UNICODE`, `BIG_ENDIAN`, `DATA_INDIRECT`,
  `USING_SPLIT`, `SPLIT_INDIRECT`, `MODULE_OFFSET`, `FUNCTION_OFFSET`,
  `USING_UTF8`, `NO_CONTEXT`, `DIRECT_READ`, `FULL_STRING`, `HEX_DUMP`, …),
  with links to the exact Textractor source lines.
- `parseHCode` decodes the `{A|B|W|H|S|Q|V|M}` type letter, address,
  data offset, deref offsets, split offset, module and function names.
- Negative data offsets are register references in AGTH's stack-frame
  convention. `getRegName` inverts it: on 32-bit, `index = (-(offset+4)/4)-1`
  into `[eax,ecx,edx,ebx,esp,ebp,esi,edi]`; on 64-bit, `(-(offset+8)/8)-1` into
  the 16 `r*` registers. Non-negative offsets are `[esp+n]`.
- `genGetTextAddress` and `genReadString` **compile** the resolved access path
  into a `new Function` body, and log it for the user:

  ```text
  Context:     true
  HookAddress: 0x6e300
  DataAddress: [esp+8]
  DataType:    char*
  ```
- Encoding maps to the readers: `S`/CP932 → `readShiftJisString`, `V`/UTF-8 →
  `readUtf8String2`, `Q`/`W` → `readUtf16StringLE`, single-char variants read a
  fixed width and take `[0]`. `A` (big-endian single char) byte-swaps in JS
  before decoding. `M`/`H` (`HEX_DUMP`) and `FULL_STRING` are explicit
  `TODO`/`throw`.
- The hook itself is `Breakpoint.add`, and it reconstructs ITH's *thread*
  concept: `this.returnAddress = this.context.sp.readPointer()` (the return
  address at function entry), optionally combined with a user `split` function,
  then rendered ASLR-independently as `module:$rva`. That string is the thread
  ID users put in `threads` to whitelist or blacklist, matching how a human
  picks the dialogue stream out of an H-code's many streams.
- `filters` allows a per-thread final transform; `join` is the same mode-string
  grammar as `trans.send`.

### 5. Native engine libraries — hook semantic engine functions

For PC engines with a known text pipeline, the library targets meaningful
functions and decodes the engine's own text format:

| Library | Target |
|---|---|
| `libPCMAGES.js` | MAGES/SC3 (Science Adventure). `setHookDialog`, `setHookDialog64`, `setHookMail`, and a `readString` that walks SC3 control codes with a charset table. |
| `libPCKiriKiriZ.js` | KiriKiriZ, by pattern in `textrender.dll`, reading UTF-16 from `eax`; strips `[furigana]` and `%font;` codes. |
| `libPCAtlus.js` | Atlus P3P/P4G/P5R custom glyph encodings, built from bundled charsets. |
| `libFlash.js` | Flash Player's ActionScript JIT: fixed RVAs for `setJit`, `GetMethodName`, and an anti-debug patch site, per platform. |
| `libDOSBoxX.js` | PC-98 titles under DOSBox-X. |

`libPCMAGES.js` is the direct counterpart to the GameSentenceMiner work in the
companion document, and reaches roughly the same place from the opposite
direction — see [Design comparison](#design-comparison-agent-vs-gamesentenceminer).

### 6. .NET / Ryujinx — hook the CLR JIT, identify methods by hash

Only in the QuickJS bundle; not present in the V8 build. Extracted strings show
it hooks `CILJit::compileMethod` (the CoreCLR JIT entry point) and works with
Ryujinx internals — `LoadIntoMemory`, `nsoExecutable`, `nsoBase`,
`displayVersion`, `titleId`, the ARMeilleure `Decoder`/`Block` types — using a
`CModule` (`__cmryuj`), an IAT hook, and emitted `JMP` patches.

Targets are identified by **hash code** rather than address:

```js
// libRyujinx.cjs
module.exports = exports = ['H458d5136f', 'H45a45971f', 0];
```

`libYuzu.js:711` rejects those keys with `Skip: <key>, this hashCode is not
implemented, try Ryujinx.` and `libYuzu.js:15` transparently delegates the whole
module to the Ryujinx backend when it detects a `DotNetRuntimeInfo` export.

Because CLR methods must be intercepted before they are compiled, the workflow
is prescriptive: relaunch the emulator, attach, then boot the game.

*(Confidence: this section is from string extraction and call-site behaviour,
not from reading the module source. Treat mechanism details as indicative.)*

### 7. JavaScript-runtime games — patch the page, hook the clipboard

`PC_JavaScript_Tyrano+.js` handles TyranoScript, RPG Maker MV/MZ, and similar
NW.js/Electron titles, where the "engine" is a browser and there are no native
strings to read. It inverts the whole approach:

1. Hook `kernel32!GetFileAttributesExW` / the file write path to detect the
   game loading `index.html`.
2. Rewrite that HTML on disk, injecting a payload between
   `//_JS_PATCH_BEGIN_` and `//_JS_PATCH_END_` markers before `</body>`. The
   payload is produced by `Function.prototype.toString()` on two functions in
   the agent script — source is shipped by stringifying live code.
3. The injected page code monkey-patches the engine's text routines and sends
   text back out by calling `SetClipboardData(CF_UNICODETEXT, ...)`.
4. The agent hooks `user32!SetClipboardData`, reads the string, calls
   `trans.send(s)`, and sets `args[1] = NULL` to suppress the real clipboard
   write.

Using the clipboard as an in-process IPC channel between injected page JS and
the Frida agent is a genuinely nice trick when the two sides share no other
transport.

Documented limits: Electron's `app.asar` must be extracted to `resources/app`
first (patching inside the archive is called out as impractical across Electron
versions), and text speed must be maxed.

## Text decoding

Three mechanisms, in ascending order of engine weirdness.

**Standard encodings.** iconv-lite plus the pointer readers above.

**Table files (`.tbl`-style).** `charsets/*.txt` in the classic ROM-hacking
format, one mapping per line:

```text
0000=　
0001=■
0002=Ａ
```

`libHelperEncoding.js` loads these into an `encoding` object exposing
`readChar`, `readString`, `fromCharCode`, `isEnd`, `decode`, `encode`. It also
accepts a combined form, `'table.txt|shiftjis'`, where the table supplies
control codes and game-specific glyphs and a standard codec handles the rest;
unmapped bytes fall back to a configurable handler or render as `($xx)` so
missing entries are visible rather than silently dropped. Dynamic-length and
terminator-detection tables are supported.

**Hand-written engine decoders.** `NS_01001DC01486A000_Tsukihime.js:132` is the
representative example — a byte-at-a-time walk of an engine text buffer with
per-control-code handling:

```text
c >= 0x20   character (UTF-8, 1..4 bytes)
c == 0x01   ruby base text begins    (01 text 02 03 ruby 04)
c == 0x03   ruby reading begins      — logged, excluded from the dialogue string
c == 0x07   two-byte control, skip one
c == 0x0a   delay/animation marker: if the next byte is 0, the line is still
            animating — retry the whole parse in 500 ms
c == 0x0d   RLE: 0d <count> <char24>, e.g. '―'.repeat(count)
```

That script also demonstrates two problems every hooker eventually hits, and
one solution each:

- **Text still being typed out.** Detect the animation control code and defer,
  rather than emitting a truncated line.
- **Late-arriving characters.** After emitting, snapshot the buffer, re-read it
  2250 ms later, and re-parse if it changed:

  ```js
  const blockSize = align(address.sub(_address).add(1).toInt32(), 4);
  const oldBuf = _address.readByteArray(blockSize);
  timerPreCheck = setTimeout(function () {
      if (!equal32(oldBuf, _address.readByteArray(blockSize)))
          processBinaryString(_address, true);
  }, 2250);
  ```
- **Choice menus arriving as several fast events.** Join fragments that land
  within 300 ms with `\n`, and suppress an exact repeat of the previous line.

## Output contracts

### Egress from the agent

One command: `send({cmd:'copy', text})`. The host then, per its own settings
(GUI internals not public, so this is inferred from the consumers):

1. optionally writes the clipboard;
2. dispatches a `copyText` DOM event in the renderer;
3. runs machine translation and dispatches a `translate` event.

### WebSocket server — the public integration contract

`libWebSocket.js` runs host-side (`require('ws')`, `http`, `fs`) and is started
and stopped by renderer events carrying `{host, port}`:

```js
addEventListener('wssStart', function (e) { ... server.listen(e.detail.port, e.detail.host) });
addEventListener('wssStop',  function (e) { ... });
```

While running, it subscribes to `copyText` and `translate` and broadcasts each
to every connected client:

```json
{
  "process_path": "<target>",
  "id": "<target id, from Agent.setTargetID>",
  "sentence": "<text>",
  "type": "copyText" | "translate"
}
```

This is the contract external tools consume. GameSentenceMiner has an "Agent"
text-hook engine that takes an Agent script path (see the companion document),
and this socket is the only text egress Agent exposes to other processes — so it
is almost certainly the transport, though that was not verified against GSM's
source here. **If Barry wants his hooker to drop into the existing ecosystem,
this envelope is the thing to be compatible with.**

Inbound, clients may send `{"type":"translate","sentence":"..."}` and get the
same object back with `sentence` replaced. The translation path retries
sensibly: forward direction, then source/target swapped, then `auto` → target,
because these free endpoints return the input unchanged when they guess the
language wrong.

The same server doubles as an HTTP API:

| Route | Behaviour |
|---|---|
| `GET /` | Serves `libOverlay.html` — the overlay in browser mode. |
| `GET /libOverlay.js` | Serves the overlay script. |
| `GET\|POST /api/translate/<engine>?s=&sl=&tl=` | Proxies one named engine's raw response; `r` swaps source and target. |
| `GET\|POST /api/translate/?s=` | Uses the currently selected engine. |
| `GET /api/position` | Cursor position, via `ipc.invoke('getCursorScreenPoint')`. |
| `GET /api/ocr?x&y&w&h` | Screen-region OCR. |

The OCR path is worth understanding as prior art: `ipc.screenSnip(x,y,w,h)`
grabs a PNG, posts it as `encoded_image` multipart to Google Lens's upload
endpoint (URL and a `SOCS` consent cookie are base64-obfuscated in source),
then scrapes `AF_initDataCallback({key: 'ds:1' ...})` out of the HTML response
and reads `data[3][4][0]`. Robust it is not — the code has a literal
`'{"text": "Regex error!"}'` branch — but it needs no API key and no local
model. `JSON5` parsing is done via `vm.runInNewContext`, since the scraped
payload is JavaScript object literal syntax, not JSON.

### Machine translation engines

`libTranslate.js` registers Google, DeepL, Microsoft, VietPhrase, and Papago.
Each engine module is dual-mode:

```js
if (typeof module !== 'undefined')
    module.exports = { init, translate, setSrc, setDst, createRequest };
else { init(); globalThis._init = init; globalThis._trans = translate; }
```

`createRequest` returning the raw `fetch` promise (rather than parsed text) is
what lets `/api/translate/<engine>` stream a provider response through
unmodified. These are unofficial web endpoints — `libTranslateGoogle.js`
reimplements Google's `tk` token derivation — so expect breakage as the
provider tier of any such tool.

### Overlay

`libOverlay.js` (1330 lines) is browser-side and dual-mode via `__EXTERNAL__`:
injected into the app's renderer, or served over HTTP and opened in a browser
or on another device. It renders original and translated text, a canvas layer,
a backlog, an OCR selection rectangle, click-through locking
(`ipc.sendSync('setLockClickThrough')`), input-focus handoff
(`ipc.sendSync('enableInput', true)`), and a `MutationObserver` for injected
mode. Options persist to `localStorage`. It consumes exactly the WebSocket
envelope above (`data.type === 'copyText'`).

## Script-defined UI

A target-side script can present a settings panel without the GUI knowing
anything about it. `libUI.js` builds an HTML page as a string, ships it with
`loadHtml()`, and the page talks back over the `rpc` bridge:

```js
const ui = require('./libUI.js');
ui.title = 'My hook';
ui.options = [
  { id: 'showRuby', type: 'checkbox', label: 'Show ruby', defaultValue: false },
  { id: 'mode', type: 'select', options: [{ value: 'a' }, { value: 'b' }] },
  { id: 'delay', type: 'number', defaultValue: 100 },
  { id: 'reset', type: 'button', label: 'Reset' },
];
ui.onchange = (key, value) => { /* ... */ };
if (ui.config.showRuby) { /* ... */ }
```

Mechanically: the script registers `rpc.exports.title/description/options/storage/changed`;
the page calls `rpc.exports.options().then(...)` to render itself; user edits
call `rpc.exports.changed(id, value)`; script-side writes to `ui.config` go
through a `Proxy` whose setter fires `rpc.send('changed', ...)` to update the
page, with a type check that rejects assigning a string to a number field.
Settings persist under `config-<script filename>` in Web Storage.

So `loadHtml` + bidirectional `rpc` gives you arbitrary script-defined UI with
no host-side schema. Cheap to implement, and it removes a whole class of "the
GUI needs a new checkbox for this game" requests.

## Mobile architecture

Different enough to note. `libLoaderSelf.js` is a Frida script that runs in an
Android app and injects Agent *into* it:

1. `Java.perform`, and bail out if `com.myapp.Agent` already exists.
2. Read `classes.dex` through the host (`fs_readFileSync('/apk:/classes.dex')`)
   — the DEX is fetched as a binary `recv` payload.
3. `Java.array('byte', ...)` → `ByteBuffer.wrap` → `InMemoryDexClassLoader`
   (Android 8.0+), temporarily swapping `Java.classFactory.loader`.
4. Bypass the app's Network Security Config by replacing
   `ManifestConfigSource.getConfigSource` with a `DefaultConfigSource` built
   with `usesCleartextTraffic = true` — with the three API-level constructor
   shapes (≤25, 26–27, ≥28) handled separately. This is needed so the in-app
   Agent can talk to plain-HTTP local endpoints.
5. Instantiate `com.myapp.Agent(__mission, __pid, __srcLang, __dstLang)`,
   restore the loader, and detach.

The in-app Agent then hosts a WebView, and `libLoaderAgent.js` shims Node and
Electron onto it — `__mod__` supplies `path`, `os`, `util`, `stream`, `buffer`,
`process`, `events`, `timers`, a synthetic `fs`, and an `electron.ipcRenderer`
that maps `minimize`/`maximize`/`close` onto `Android.*` calls. Unknown modules
resolve to logging `Proxy` objects rather than throwing.

Net effect: the same host-side scripts run unchanged on desktop Electron and on
Android WebView.

## Design comparison: Agent vs GameSentenceMiner

Both tools hook MAGES titles with Frida. The companion document analyses GSM's
implementation; the contrast is instructive when choosing a model.

| Dimension | Agent | GSM engine-hook |
|---|---|---|
| Target identification | User picks a script; filename/`@name` are advisory | Exact executable SHA-256; refuses to attach otherwise |
| Function location | Signature scan / symbols / hardcoded RVAs, per script | Signature scan requiring exactly one match |
| Data location | Per-script constants, keyed by `gameVer` | Build-specific RVAs in a manifest, protected by the hash |
| Hook count | Whatever the script wants | Two semantic functions (text build + line layout) |
| Output | Text only | Text plus per-glyph rectangles for overlay alignment |
| Validation | None; the agent is trusted | Injected messages re-validated and bounded host-side |
| Coverage | ~550 titles, 7 platform families, community-extensible | One executable |
| Failure mode | Wrong build → garbage text or a crash | Wrong build → refuses to start |

Neither is strictly better. Agent optimizes for breadth and contributor
velocity: a script is one file, needs no release, and can be wrong without
anyone's permission. GSM optimizes for correctness on a single target and pays
for it in coverage.

If Barry wants both properties, they are not actually in tension:

- keep Agent's script model and hot-loaded script repository,
- add GSM's manifest layer — declared target identity, declared data offsets,
  declared capability — and enforce it,
- treat script-supplied data as untrusted at the host boundary and bound it
  (entry counts, coordinate ranges, code ranges), which Agent does not do at
  all,
- and let the script *declare* whether it produces geometry, so consumers can
  bypass OCR when it does.

## Build order for a new implementation

A dependency-ordered plan, with the payoff of each stage.

1. **Host shell + Frida attach.** Process picker, spawn and attach, script
   picker, log view. Frida gives you injection, code-loading, and the message
   channel; do not write your own injector.
2. **Message protocol and the blocking-RPC pattern.** `send`/`recv` with
   correlation keys, plus the synchronous wrapper. Everything else depends on
   this. Use a counter, not `Date.now()`, for keys.
3. **`fs` over RPC + a CommonJS loader in the agent.** This is what makes a
   *script repository* possible instead of one monolithic agent. Cache
   resolutions; each miss is several IPC round trips.
4. **A single text-egress call and one delivery path.** `trans.send(text)` →
   clipboard. Now the tool is minimally useful and you can test end to end.
5. **Encoding layer.** Vendor iconv (or equivalent) and add pointer readers for
   Shift-JIS, UTF-16 LE/BE, UTF-32 LE/BE. Japanese targets make this
   non-optional, and the platform-standard `TextDecoder` will not cover CP932.
6. **Line assembly as a framework feature.** Implement the debounce /
   throttle / accumulate modes before writing many scripts, or every script
   will grow its own timer. Give the accumulator a separator and
   consecutive-duplicate suppression.
7. **H-code support.** The single highest-leverage feature per line of code:
   thousands of existing community codes become usable immediately. Port the
   flag semantics from Textractor's `types.h` and `hookcode.cpp` and be honest
   in logs about which flags you have not implemented.
8. **Trap-based breakpoints, with an `Interceptor` fallback.** Needed only when
   you target JIT caches. Do the relocation variant, not just single-step, and
   serialize the handler with a real mutex.
9. **One emulator backend.** Pick the one whose JIT you understand. The shape
   is fixed: hook block registration, record guest→host, trap the entrypoint,
   synthesize guest registers from JIT state, persist the mapping for
   re-attach.
10. **One managed-runtime backend.** Mono/IL2CPP or CLR. Highest ratio of
    titles supported to maintenance, because you resolve by name.
11. **WebSocket egress using the existing envelope.** Interoperability with
    tools people already run beats any better protocol you might design.
12. **Overlay and translation.** Last, and firmly host-side.

## Pitfalls, with the mitigation each project chose

| Pitfall | Mitigation observed |
|---|---|
| `Interceptor` trampolines freeze or corrupt regenerated JIT code | Single-byte INT3 + exception handler (`libLoader.js`); `libPPSSPP.js:22`, `libYuzu.js:414` |
| Disarm window during single-step lets another thread run past the trap | Relocate the first instruction and jump back; never disarm |
| Concurrent breakpoint handling races | `GMutex` via inline `CModule` around the whole handler |
| Re-attach loses JIT mappings learned earlier | Persist guest→host pairs in host `sessionStorage`, replay on load |
| ASLR invalidates hardcoded addresses | Hook the process-creation path to compute the load offset; store RVAs, not absolutes |
| One signature per emulator does not survive forks and toolchains | Keep every historical byte string in comments; ship one generalized wildcard pattern; scan backwards to the prologue |
| Signature matches inside a function, not at entry | Scan back for `CC CC CC` padding or the register-save prologue |
| Struct layout drift between builds | Scan for a known literal inside the struct (`"Application"` in `CreateProcessParameter`) instead of trusting the offset |
| Text captured mid-typewriter-animation | Detect the engine's delay control code and re-parse later |
| Characters appended after the hook fires | Snapshot the buffer, compare after ~2 s, re-parse on change |
| Engine emits a measurement pass before the visible pass | Filter on the engine's own mode field (GSM); or dedupe |
| Repeated identical lines are legitimate | Compare only *consecutive* fragments, inside a bounded window — never keep a global "seen" set |
| Per-glyph hooks flood the consumer | Accumulate with an empty separator (`'200++'`) |
| Bottom-up line emission | `unshift` mode (`'200-<sep>-'`) |
| One H-code yields several unrelated text streams | Derive a stable per-stream identity from the return address as `module:$rva`; expose whitelist/blacklist |
| Managed-runtime callbacks on the wrong thread | Marshal via the runtime's synchronization context (`Mono.schedule`) |
| Browser-engine games expose no native strings | Patch the HTML on disk; exfiltrate via `SetClipboardData` and suppress the real write |
| Free translation endpoints echo input when language detection fails | Retry swapped, then `auto` → target |
| Attach latency from parsing a large agent bundle | Ship precompiled QuickJS bytecode |
| Wrong script for a build silently produces plausible garbage | Verify the version where the target exposes it (`GetVersionString`) — and prefer failing closed, which Agent does not do |

## Legal and operational notes

- The scripts repository is GPL-licensed. The `agent` repository has no license
  file; the GUI is distributed as a binary only. Reusing script-library code in
  a new tool carries GPL obligations.
- Several components depend on unofficial endpoints (translation providers,
  Google Lens OCR) with obfuscated URLs and a hardcoded consent cookie. These
  are the most likely parts to break and the most likely to raise
  terms-of-service questions.
- `libPCAtlus.js`, `libPCMAGES.js`, and the charset tables derive from
  community reverse-engineering projects (PersonaEditor, sc3tools, impacto),
  credited by URL in source. Attribution obligations travel with the tables.
- Hooking a game process means writing to another program's memory. Anti-cheat
  and anti-tamper systems treat trap-based hooking as hostile; `libFlash.js`
  patching an anti-debug site shows the line this class of tool sits on.

## Open questions (not answerable from public sources)

Because the GUI is closed:

- How scripts are matched to processes, if at all beyond manual selection, and
  what `getScripts` returns.
- The CLI's actual flags and semantics (the README states only "Command-line
  support").
- Whether concurrent sessions against multiple targets are supported.
- Whether the host validates `cmd` payloads at all before acting on them.
  Nothing in the agent-side code suggests it does, and the agent runs inside a
  process the user chose to trust, so the practical exposure is limited — but a
  new implementation should not repeat this.
- How `libInit_global.js` is resolved (it is read host-side via a relative
  path, so it depends on the host's working directory).
- How host-side scripts (`libWebSocket.js`, translators, overlay) are
  discovered and loaded into the renderer.

Answering these requires unpacking a release build's `resources/app`, which was
not done for this analysis.
