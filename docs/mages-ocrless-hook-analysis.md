# GameSentenceMiner MAGES OCRless Hook — Complete Reference

**Purpose of this document:** capture everything from the commit set below so the
built-in engine-hook can later be grown into a full standalone agent /
text-hooker program. It is written to be sufficient on its own — the
reverse-engineering findings, the exact data contracts, the runtime mechanism,
the tooling, and the known gaps are all here, so none of it has to be
rediscovered from a live game or from the diff.

Analyzed: 2026-08-14. All file/line references are relative to the
GameSentenceMiner repository root at commit `3a1cf3d6` unless stated otherwise.

## Commit set

| Commit | Title | Relevance |
| --- | --- | --- |
| [`3a1cf3d6`](https://github.com/bpwhelan/GameSentenceMiner/commit/3a1cf3d6d1157c907e26a4ff5c07c86a0619a4c8) | Steins/Mages OCRless Overlay hook? Google Lens Crop fix | The whole engine-hook framework + STEINS;GATE package (52 files, +4047/−84) |
| `a83893e3` | fallback incase lens returns FORMULA | Fixes the failing crop test, sets Lens pad to `0`, adds OCR1 fallback, deletes `_native.pyd~` |
| `d68cc9d4` | add back padding whoops | Sets `GOOGLE_LENS_OCR2_CONTEXT_PADDING = 10` |

At analysis time `3a1cf3d6` was not on `main` — 35 commits ahead of it, an
ancestor of `origin/develop` and beta tags `v2026.7.5-beta.14` /
`v2026.7.5-beta.15`.

## Contents

- Part 0 — [File inventory](#part-0--file-inventory)
- Part 1 — [Reverse-engineering knowledge](#part-1--reverse-engineering-knowledge) (the part that is expensive to rediscover)
- Part 2 — [Runtime mechanism, stage by stage](#part-2--runtime-mechanism-stage-by-stage)
- Part 3 — [Data contracts](#part-3--data-contracts)
- Part 4 — [RE and validation toolkit](#part-4--re-and-validation-toolkit)
- Part 5 — [Adding a game, and growing this into a full hooker](#part-5--adding-a-game-and-growing-this-into-a-full-hooker)
- Part 6 — [UI, i18n, profiles, packaging](#part-6--ui-i18n-profiles-packaging)
- Part 7 — [Tests and verification status](#part-7--tests-and-verification-status)
- Part 8 — [Known gaps, limitations, roadmap](#part-8--known-gaps-limitations-roadmap)
- Part 9 — [Unrelated changes in the same commits](#part-9--unrelated-changes-in-the-same-commits)
- Appendix — [Attribution](#appendix--attribution)

## Executive summary

This is an experimental, OCRless STEINS;GATE text hook. It is not generic MAGES
support: the checked-in package supports one exact 32-bit Steam `Game.exe`
build, selected by SHA-256.

GSM attaches Frida directly to the game, hooks two MAGES engine functions, reads
the engine's *already-laid-out* glyph arrays out of process memory, decodes the
engine's private character codes into Unicode, and feeds exact text plus
per-glyph rectangles through GSM's existing text-ingress and precomputed-overlay
pipelines. No screenshot is taken, no OCR engine is loaded, and no Direct3D
drawing call is intercepted.

```text
Text Hook UI (engine = "mages")
  -> exact support-package selection (name + arch + SHA-256)
  -> Frida attach to Game.exe, inject payload.js with manifest prepended
  -> signature-scan two MAGES functions
  -> text-builder hook: filter to displayed pass, open a "build"
  -> line-layout hook: wait for layout completion, snapshot glyph arrays
  -> gsm_engine_hook_message_v1 "text-layout" over Frida send()
  -> Electron re-validates, derives logical coordinate space
  -> MAGES decode: codes -> Unicode, controls, ruby, compounds
  -> gsm_text_geometry_v1 (logical coords) -> gsm_overlay_coords_v1
  -> text.ingress.v2 (authenticated local bus, retried until acked)
  -> Python authoritative text pipeline
  -> OverlayProcessor: forced OCR bypass, scale logical -> client -> monitor %
  -> overlay draws per-glyph boxes
```

Two design decisions carry most of the value and should survive any rewrite:

1. **Hook after layout, not at the string parse.** The text parser fires before
   final positions exist; the layout callback sees completed glyph rectangles.
2. **Keep geometry in the engine's logical space end-to-end.** Nothing bakes in
   a screen position, so the window can move or resize between capture and draw.

---

# Part 0 — File inventory

Everything `3a1cf3d6` added or changed, grouped by purpose. Engine-hook files
are marked ★.

### Support package (★, all new)

```text
electron-src/assets/engine_hooks/mages-steins-gate-steam/
  manifest.json            48 lines   target identity, signatures, RVAs, capture filter, advance
  payload.js              376 lines   the injected Frida script
  charset.utf8              1 line    2895-character MAGES table
  charset_overrides.json   36 lines   34 game-specific character corrections
  compound_chars.map       22 lines   one-glyph → multi-character mappings
  NOTICE.md                35 lines   sc3tools MIT attribution
```

### Electron main (★)

```text
electron-src/main/engine_hooks/support.ts          296  manifest validation, catalog, target selection
electron-src/main/engine_hooks/support.test.ts     113
electron-src/main/engine_hooks/protocol.ts         164  message bounds, logical-space derivation
electron-src/main/engine_hooks/protocol.test.ts    131
electron-src/main/engine_hooks/session.ts          365  Frida lifecycle, text forwarding, advance RPC
electron-src/main/engine_hooks/mages_decoder.ts    170  codes → Unicode, controls, ruby, line grouping
electron-src/main/engine_hooks/mages_decoder.test.ts 100
electron-src/main/ui/text_geometry.ts              242  geometry → precomputed overlay payload
electron-src/main/ui/text_geometry.test.ts          47
electron-src/main/ui/texthook.ts                   +86  'mages' engine routing, IPC, status precedence
electron-src/main/main.ts                          +12  textGeometry on TextHookLinePayload, dict_from_ocr
electron-src/main/auto_launcher.ts                  +6  'mages' as an integrated engine
```

### Renderer (★)

```text
electron-src/renderer/src/components/tabs/TextHookTab.tsx      +100
electron-src/renderer/src/components/tabs/TextHookTab.test.tsx  +34
electron-src/renderer/src/i18n/{en,ja,ukr}.json                 +18 each
electron-src/renderer/src/styles.css                            +67
```

### Python (★ overlay bypass, rest incidental)

```text
GameSentenceMiner/gametext.py                              +12  MAGES ingest logging
GameSentenceMiner/util/overlay/get_overlay_coords.py       +40  forced OCR bypass ★
GameSentenceMiner/web/texthooking_page.py                  +13  /set_stats_gathering_enabled
GameSentenceMiner/ocr/gsm_ocr.py                           +37  Lens crop padding (unrelated)
GameSentenceMiner/owocr/owocr/ocr.py                        +6  Lens headers (unrelated)
GSM_Overlay/index.html                                      +8  indicator compat (unrelated)
```

### Docs and scripts (★)

```text
docs/ENGINE_HOOKS.md                              61  framework contract
docs/STEINS_GATE_ENGINE_HOOK.md                   66  this package's validated numbers
docs/MAGES_TEXT_POSITION_HOOK_IMPLEMENTATION.md  443  the RE handoff — the goldmine
docs/prompts/BUILD_GAME_ENGINE_HOOK_SUPPORT.md    66  reusable agent prompt for a new game
docs/AI_AGENT_MAP.md                               +3  pointer to the above
scripts/engine-hooks/run-support.mjs             154  packaged-artifact validation runner
scripts/engine-hooks/scan-memory.mjs              94  chunked signature scan
scripts/engine-hooks/disassemble.mjs              52  live disassembly at main+offset
scripts/engine-hooks/find-callers.mjs             54  E8 call-site scan
scripts/engine-hooks/probe-runtime.mjs            67  modules/imports/ranges inventory
scripts/engine-hooks/trace-text-conversion.mjs   137  MultiByteToWideChar tracer
scripts/engine-hooks/probe-d3d9-device.mjs       108  D3D9 device hunt (dead end, kept)
```

### Tests added

```text
tests/ocr/test_ocr_performance_regressions.py                   87
tests/test_overlay_text_indicators.py                          +16
tests/util/overlay/test_get_overlay_coords_precomputed_magpie.py +23  ★ bypass trust
tests/web/test_texthooker_text_intake_api.py                    +35
```

### Repository artifacts that should not have shipped

```text
GameSentenceMiner/_native.pyd~   1.1 MB changed backup binary, unreferenced (deleted in a83893e3)
temp/steins-window.png           4.7 MB
temp/steins-after-enter.png      1.7 MB
temp/steins-window-restarted.png  34 KB
compound_chars.map               trailing blank line flagged by `git diff --check`
```

---

# Part 1 — Reverse-engineering knowledge

This is the part that cost live sessions to obtain. Sources:
`docs/MAGES_TEXT_POSITION_HOOK_IMPLEMENTATION.md` (the handoff, verified
2026-08-13) and `docs/STEINS_GATE_ENGINE_HOOK.md` (validated 2026-08-13).

## The target

| Property | Value |
| --- | --- |
| Game | STEINS;GATE, Steam for Windows, app `412830` |
| Executable | `Game.exe` |
| Architecture | x86 / Frida `ia32` |
| File version | `1.0.0.1` |
| SHA-256 | `cbbc5dab18edc344d05c01d4d08819fbc0a68a78741956831752986009b69e16` |
| Steam launch argument observed | `mages_sgate` |
| Engine | 32-bit MAGES (SC3 script format) |
| Package ID | `mages-steins-gate-steam` |

## Engine model

MAGES stores dialogue as SC3 strings: a private character encoding with
interleaved control codes. Text goes through a parse/build step that produces a
glyph array, then a wrapping/layout step that assigns each glyph an `(x, y)` and
metrics. Rendering happens later still, applying message-window offsets.

The key consequence: **there is a moment in the engine where exact per-glyph
rectangles exist in plain memory, before anything is drawn.** That is what this
hook targets. CommitteeOfZero's `impacto` reimplementation corroborates the
architecture — text processing produces per-glyph destination rectangles;
dialogue rendering applies window offsets afterwards.

## Verified runtime landmarks

From two live sessions where the module base was `0x008F0000`. These are
landmarks for reproducing the investigation, **not** production constants.

| Item | Tested value | RVA |
| --- | --- | --- |
| Process architecture | x86 | — |
| Runtime module base | `0x008F0000` | — |
| Dialogue parser / text-builder start | `0x009396A0` | `0x496A0` |
| Existing Luna/Agent MAGES text hook point | `0x0093970D` | `0x4970D` |
| Outer dialogue layout function | `0x00937D80` | `0x47D80` |
| Per-line / per-glyph layout function | `0x00938AE0` | `0x48AE0` |
| Internal coordinate space | `1280 x 720` | — |
| Tested client size | `1920 x 1080` | — |

The shipped payload resolves the **text-builder** (`0x496A0`) and the
**per-line/per-glyph layout** function (`0x48AE0`) by signature. The *outer*
layout function (`0x47D80`) that the handoff originally recommended is **not**
hooked in the final implementation — see "Which layout function to hook" below.

## Engine state arrays

All five arrays were observed. The manifest ships four; the fifth is documented
here because a future generalization may want it.

| State | Tested absolute | RVA | Layout |
| --- | --- | --- | --- |
| Glyph count | `0x01BE51B4` | `0x12F51B4` | `uint32` |
| Character / control codes | `0x01BE51B8` | `0x12F51B8` | `uint16` at `+2*i` |
| Glyph metrics | `0x01BE8098` | `0x12F8098` | 16-byte stride, four `int32` |
| Glyph coordinates | `0x01BEFD98` | `0x12FFD98` | 8-byte stride, `int32 x` then `int32 y` |
| Glyph flags **(observed, unused)** | `0x01BF4BB8` | `0x1304BB8` | `uint8` at `+i`; line/control state used by wrapping |

Engine capacity appears to be **2,000 glyphs**; observed counts were far smaller.
Clamp every read.

### Metric record semantics

| Offset | Meaning | Evidence |
| --- | --- | --- |
| `+0x00` | Base glyph width | Loaded from the character-width table during parsing |
| `+0x04` | Font size | Initialized to `0x20` for normal dialogue, changed by font controls |
| `+0x08` | Effective horizontal advance | Used by wrapping and coordinate generation |
| `+0x0C` | Glyph height | Normal dialogue glyphs were `32` |

The shipped payload reads **`+8` as width and `+0x0C` as height** — i.e.
effective advance, not base width. For normal glyphs all four fields were
frequently `32`; narrow punctuation had `20`, `24`, or `27`. If you ever need
tight ink boxes rather than advance boxes, `+0x00` is the field to switch to.

### Code semantics

At runtime there are two disjoint kinds of entry in the codes array:

| Code | Meaning |
| --- | --- |
| `code & 0x8000 == 0` | a glyph; the value is an index into the charset table |
| `code & 0x8000 != 0` | a control; the control ID is `code & 0xff` |

A trailing `0x8003` was observed at the end of captured lines. Controls the
decoder acts on:

| Control | Name | Effect on authoritative text |
| --- | --- | --- |
| `0x00` | space | emit `' '` (suppressed inside a ruby reading) |
| `0x01` | speaker start | emit `【`, set `inSpeaker` |
| `0x02` | speaker end | emit `】` if `inSpeaker` |
| `0x09` | ruby start | clear `inRubyReading` — base text follows |
| `0x0a` | ruby text start | set `inRubyReading` — reading follows, suppress it |
| `0x0b` | ruby end | clear `inRubyReading` |

Known-but-unhandled controls from the Agent-era helper `libPCMAGES.js`:
`SetFontSize` (`0x0C`), `SetTopMargin` (`0x11`), `SetLeftMargin` (`0x12`) — each
takes a two-byte argument that the old helper skipped. Any control not listed
above is consumed and ignored by the shipped decoder.

### Function argument meanings

Derived from the shipped payload's use of them.

**Text builder** (signature `55 8b ec 81 ec 94 01 00 00 a1 ?? ?? ?? ?? 33 c5 89
45 fc 8b 45 18 8b 55 0c 53 56 8b 75 08`, observed at `+0x496a0`):

| Arg | Use |
| --- | --- |
| `args[0]` | source pointer (recorded as a diagnostic string) |
| `args[1]` | **capture mode** — the displayed/measurement discriminator |
| `args[2]` | style |

**Line layout** (signature `55 8b ec 81 ec f0 01 00 00 a1 ?? ?? ?? ?? 33 c5 89
45 fc 8b 45 08 8b 4d 20 53 8d 1c 40 c1 e3 04`, observed at `+0x48ae0`):

| Arg | Use |
| --- | --- |
| `args[0]` | style |
| `args[3]` | glyph start index for this line |
| `args[4]` | glyph end index for this line |

### The measurement-vs-displayed discriminator

Two independent observations exist, on two different functions. Keep them
distinct:

- **Text builder, `args[1]` (shipped filter).** Mode `1` is a measurement pass,
  frequently with working coordinates near `(0, 0)`; mode `0` is the displayed
  dialogue pass. The manifest sets `capture.acceptedModes: [0]`.
- **Outer layout function `0x47D80`, first argument (handoff observation).**
  Index `0` produced real dialogue coordinates such as `(161, 522)`; index `9`
  was also called during measurement/layout and frequently used `(0, 0)`.

Both are observations about this build. Any new game must re-derive its own
discriminator from live evidence and prove it across saves and UI modes.

### Which layout function to hook

The handoff recommended snapshotting at the **outer** function's `onLeave`
(`0x47D80`), because by then the coordinate array was fully populated. The
shipped payload instead hooks the **inner per-line** function (`0x48AE0`) and
detects completion itself:

```js
const count = rva(config.memory.codeCountRva).readU32();
if (count === 0 || this._gsmGlyphEnd + 1 < count) return;   // not the last line yet
```

That is, it emits on the line-layout return whose `glyphEnd` covers the final
glyph. Practical difference: the inner function's arguments give per-line glyph
ranges for free, and the completion gate does not depend on identifying the outer
caller. If you generalize, the inner-function-plus-completion-gate pattern is the
one that ported cleanly.

### Live proof (four consecutive Auto-mode events)

`text` and `layout` callbacks had identical millisecond timestamps and ran on the
same thread in every case — which is why thread-keyed correlation is safe and no
screenshot timing is needed.

| Event | Glyph count | Visible glyphs | Engine-space union rectangle |
| ---: | ---: | ---: | --- |
| 1 | 23 | 22 | `(x=161, y=522, w=652, h=32)` |
| 2 | 22 | 19 | `(x=161, y=522, w=521, h=164)` |
| 3 | 24 | 23 | `(x=161, y=522, w=712, h=32)` |
| 4 | 41 | 40 | `(x=161, y=522, w=928, h=82)` |

First glyph records of one captured line:

```text
index 0: x=161, y=522, width=32, height=32
index 1: x=193, y=522, width=32, height=32
index 2: x=225, y=522, width=32, height=32
```

Varying union heights (32 / 164 / 82) are the reason per-glyph or per-line
geometry must be preserved instead of assuming a fixed-height textbox.

Later single-line validation:

```text
とんでもない大物か、とんでもないバカかのどちらかだな。
27 glyphs, logical line rect (x=161, y=522, w=840, h=32)
first glyph (161, 522, 32, 32)   final punctuation (981, 522, 20, 32)
```

### The logical canvas — the biggest trap

Raw MAGES `x`/`y` are **not** client pixels. The engine authors UI on an internal
canvas and scales at render time. Observed:

```text
client 1920x1080, engine scale 1.5 x 1.5  ->  logical space 1280x720
raw glyph (161, 522)                      ->  client ≈ (242, 783)
client 1280x720,  engine scale 1.0 x 1.0  ->  logical == client, 1:1
```

Validating only at 1280x720 makes the bug invisible, because the scale happens
to be `1.0` there. `GetClientRect` alone does not prove the coordinate space —
the live render-scale floats at `0x121dc28` / `0x121dc2c` are what makes it
derivable. This is why the manifest schema **forbids** storing a coordinate
width/height and why `deriveEngineLogicalCoordinateSpace` rejects a bare
`window-client` claim.

For letterboxed/pillarboxed output the handoff suggests, if a future engine needs
it:

```text
scale = min(clientW / engineW, clientH / engineH)
viewportW = engineW * scale ; viewportH = engineH * scale
offsetX = (clientW - viewportW) / 2 ; offsetY = (clientH - viewportH) / 2
```

If an engine stretches non-uniformly, keep independent X/Y scales (which is what
this implementation does).

### The executable is packed

On-disk bytes around the live RVAs did not resemble the live instructions: the
game unpacks/decrypts its code before the hook is usable. Consequences:

- Static disassembly of `Game.exe` around a known RVA yields garbage.
- Signature discovery **must** scan the live module (`Memory.scanSync`).
- Data RVAs are still stable per build, which is why they are hash-pinned rather
  than signature-derived.

### Dead ends — do not repeat these

- **D3D9 interception.** A D3DX9 sprite-vtable candidate was located and hooked
  but received no draw calls during correlated text events. `probe-d3d9-device.mjs`
  is kept in-tree as the record of the attempt. The MAGES layout array is earlier,
  semantically meaningful, and already positional. Only consider D3D if a future
  game exposes no layout state after its text parser.
- **Broad writable-memory scans.** A full scan for a D3D9 device object timed out
  against the game's large writable address space. Scan the main module's `r-x`
  ranges, in bounded chunks, never the whole heap synchronously.
- **On-disk disassembly.** See "the executable is packed" above.
- **Extending Luna's protocol.** Luna's `MAGES_text` hook is text-only; making it
  position-aware means changing Luna's native output protocol *and* GSM's Luna
  parser. Explicitly out of scope, and much broader than the Frida route.
- **Agent route.** The handoff originally recommended implementing this through
  GSM's Agent/Frida path. That was deliberately rejected — the shipped design has
  no Agent dependency, no Agent message format, and does not load Agent scripts.

### External references

- `impacto`, open-source MAGES reimplementation —
  <https://github.com/CommitteeOfZero/impacto>
  - text layout: `src/text/text.cpp`
  - dialogue rendering: `src/text/dialoguepage.cpp`
- `sc3tools`, source of the charset and compound tables —
  <https://github.com/CommitteeOfZero/sc3tools>
- Earlier Steins;Gate string-lookup hook —
  <https://github.com/shiiion/steinsgate_textractor/blob/master/steinsgatetextractor/sg_text_extractor.cpp>
- Agent-era predecessors (installed at `%APPDATA%/GameSentenceMiner/agent-scripts`):
  `PC_Steam_MAGES_Steins;Gate.js` and `libPCMAGES.js` — the source of the
  character-variant choices now recorded in `charset_overrides.json`.

---

# Part 2 — Runtime mechanism, stage by stage

## Component map

| Layer | File | Responsibility |
| --- | --- | --- |
| Support package | `electron-src/assets/engine_hooks/mages-steins-gate-steam/` | Manifest, injected payload, charset resources, attribution |
| Package loading | `engine_hooks/support.ts` | Manifest schema validation, path containment, catalog, target selection |
| Wire protocol | `engine_hooks/protocol.ts` | Bounds-checks every message from injected code; derives logical coordinate space |
| Session | `engine_hooks/session.ts` | Frida attach/detach, readiness, diagnostics, text forwarding, advance RPC |
| Engine decoder | `engine_hooks/mages_decoder.ts` | MAGES codes → Unicode, controls, ruby, compounds, line grouping |
| Geometry adapter | `ui/text_geometry.ts` | `gsm_text_geometry_v1` → `gsm_overlay_coords_v1` |
| Hook routing | `ui/texthook.ts` | `engine === 'mages'` branch, single-session guard, IPC |
| Ingress | `main.ts:3078` (`sendTextHookLine`), `runtime/text_ingress.ts` | Attaches overlay payload as `dict_from_ocr`, retries delivery |
| Text pipeline | `GameSentenceMiner/gametext.py:873` (`ingest_text_v2_payload`) | Authoritative line handling |
| Overlay | `GameSentenceMiner/util/overlay/get_overlay_coords.py` | Forced OCR bypass, logical → monitor-percentage conversion |

## Stage 1 — Selecting the support package

The catalog is `<assets>/engine_hooks/` via `getAssetsDir()`
(`electron-src/main/util.ts:64`): `electron-src/assets/engine_hooks` in dev,
`resources/assets/engine_hooks` when packaged (shipped through the `extraFiles`
copy of `electron-src/assets` in `package.json`).

`startHookSession` (`ui/texthook.ts`) sees `engine: 'mages'`, resolves the
executable path with `getProcessExecutablePath(target.pid)` on Windows, and calls
`startEngineHookSession` (`session.ts:168`), which:

1. Rejects if any engine-hook session is running or starting, or if the platform
   is not `win32`.
2. SHA-256s the whole executable file (`session.ts:86`).
3. Calls `resolveEngineHookSupport` (`support.ts:268`).

`resolveEngineHookSupport` loads every catalog directory containing a
`manifest.json`, validates each, then filters:

- **architecture** — `x86 → ia32`, `x64 → x64`, must equal the manifest;
- **executable name** — case-insensitive match against `executableNames`;
- **build hash** — with a hash available, a package matches if it has no
  `knownExecutableSha256` **or** the list contains the hash; with no hash
  available, only packages *without* a hash list are eligible.

Exactly one package must survive; otherwise it throws with a specific reason
(`the executable hash could not be verified`, `the executable hash is not
supported`, or the surviving count). This gate must pass before any fixed data
RVA is dereferenced.

`loadEngineHookSupport` (`support.ts:224`) then reads `payload.js`,
`charset.utf8`, applies `charset_overrides.json`, and parses
`compound_chars.map`.

## Stage 2 — Frida session bring-up

1. `frida.attach(pid)`.
2. `createInjectedPayloadSource` (`support.ts:253`) prepends exactly one line:
   `globalThis.__GSM_ENGINE_HOOK_CONFIG__ = <validated manifest JSON>;`
   The payload therefore reads no files and parses no untrusted config.
3. `createScript(source, { name: manifest.id, runtime: ScriptRuntime.QJS })` —
   QuickJS, not V8.
4. Connect `script.message` and `fridaSession.detached` **before** load.
5. `script.load()`, then await a `ready` message with a 5000 ms timeout
   (`READY_TIMEOUT_MS`, `session.ts:77`). A Frida `MessageType.Error` also
   rejects readiness.
6. On success, publish status and the single hook entry to the renderer.

Failure paths unload the script and detach, swallowing errors (the target may
already be gone). Unexpected detach logs a warning unless GSM initiated it, and
clears the session. `stopHookSession` and `shutdownTextHook` both call
`stopEngineHookSession`. Only one CLI, Agent, or engine-hook session may run at
once (`session || isAgentHookRunning() || isEngineHookRunning()`).

## Stage 3 — Resolving the two functions

`findUniqueSignature` (`payload.js:32`) enumerates
`Process.enumerateRanges({ protection: 'r-x', coalesce: true })`, skips ranges
that do not intersect the target module, runs `Memory.scanSync`, deduplicates by
address, and **throws unless exactly one match remains**. ASLR-safe, and
necessary because the on-disk image is packed.

Data arrays are the opposite — addressed as `targetModule.base + rva` — which is
precisely why Stage 1's hash gate exists.

## Stage 4 — The two hooks

### Text builder (`payload.js:273`)

`onEnter`:
- `activeBuilds.delete(threadId)` — clear stale state;
- read mode from `args[1]`, **return immediately unless it is in
  `capture.acceptedModes`** (here: only `0`);
- allocate a monotonically increasing `sequence`;
- store `{ sequence, threadId, source: args[0], mode, style: args[2],
  callerOffset: moduleOffset(this.returnAddress) }` keyed by thread ID.

`onLeave` stores `build.codeCount`; nothing reads it (diagnostic residue).

### Line layout (`payload.js:297`)

`onEnter` correlates with the open build **on the same thread** and captures
`style = args[0]`, `glyphStart = args[3]`, `glyphEnd = args[4]`. No open build →
do nothing.

`onLeave` applies the completion gate shown in Part 1, then snapshots the whole
layout, fingerprints it, sends the event, and deletes the build so one build
yields at most one event.

## Stage 5 — Reading the glyph arrays

`readLayout` (`payload.js:47`) reads the count, rejects `0` or `> maximumCodes`
(2000), and walks three parallel arrays:

```text
glyph count       module + 0x12f51b4   u32
character codes   module + 0x12f51b8   u16                        (stride 2)
glyph metrics     module + 0x12f8098   width @ +8, height @ +12 u32 (stride 16)
glyph positions   module + 0x12ffd98   x @ +0, y @ +4  s32          (stride 8)
render scale X    module + 0x121dc28   f32
render scale Y    module + 0x121dc2c   f32
```

Emitted per entry: `{ engineIndex, code, x, y, width, height }`. X/Y are read
**signed** (glyphs legitimately sit at negative logical coordinates during
layout); width/height come from the metric record, not from font math.

## Stage 6 — Measuring the coordinate space, per event

`readCoordinateSpace` (`payload.js:102`), on **every** event:

1. `findMainWindow` (`payload.js:71`) — `EnumWindows`, keep the first window
   whose `GetWindowThreadProcessId` matches `Process.id` and which is
   `IsWindowVisible`.
2. `GetClientRect` → client width/height, rejecting ≤ 0.
3. Read the two live render-scale floats; reject non-finite, ≤ 0, or > 16.
4. Return `{ kind: 'scaled-window-client', clientWidth, clientHeight, scaleX, scaleY }`.

The payload never computes the logical size itself, and the manifest has no
width/height fields at all.

## Stage 7 — Wire message and host re-validation

| Type | When | Contents |
| --- | --- | --- |
| `ready` | once, after both signatures resolve | module base/size, resolved offsets, scale RVAs |
| `diagnostic` | on layout/read failure | `level` + message |
| `text-layout` | per completed displayed layout | sequence, `capturedAt`, callerOffset, mode, style, coordinateSpace, positionedCodes |

`sanitizeEngineHookMessage` (`protocol.ts:93`) revalidates everything, because
the data came out of another process's memory: schema and type; `integrationId`
non-empty ≤ 256 chars (and `session.ts:119` requires it to equal the active
package ID); `sequence`/`capturedAt` safe integers; `mode`/`style` in `0..255`;
`callerOffset` `null` or ≤ 32 chars; `positionedCodes` non-empty, ≤ 2000; per
entry `engineIndex` `0..1999`, `code` `0..0xffff`, `x`/`y` `±32768`,
`width`/`height` `0..4096`. Failure → `null`, logged as "Ignored malformed
message", dropped.

`deriveEngineLogicalCoordinateSpace` (`protocol.ts:63`) accepts only
`kind: 'scaled-window-client'` and computes, host-side:

```text
logical width  = round(client width  / scale X)
logical height = round(client height / scale Y)
```

bounded to `1..16384`. The sanitized message carries
`coordinateSpace = { kind: 'engine-logical', width, height }`, so a bare
window-client or fixed-resolution claim is structurally impossible.

## Stage 8 — MAGES decoding

`decodeMagesLayout` (`mages_decoder.ts:123`) walks entries in order with two
flags (`inSpeaker`, `inRubyReading`), applying the code and control semantics
from Part 1. `decodeCharacter` (`mages_decoder.ts:81`) indexes the charset by
`code & 0x7fff` and **throws** if out of range — fail loud, never emit mojibake.
Compound lookup is then applied by *character*, not by code.

### The two `0x8000` conventions (looks contradictory, is not)

`charset_overrides.json` is keyed `"0x8000"`…`"0x8afe"` and
`applyMagesCharsetOverrides` (`mages_decoder.ts:39`) converts with
`index = code - 0x8000`. That is the SC3 **file-format** convention (character
codes carry the high bit, controls are small values) — where these tables came
from.

The **runtime** arrays use the inverted convention: glyph codes are bare indices
and `0x8000` marks a control. The two never meet, because overrides are resolved
to plain charset indices at load time, before any runtime code is seen. Know this
before "fixing" either one.

### Resources

- `charset.utf8` — 2895 characters, one flat table (ASCII, full-width forms,
  kana, kanji, PUA slots).
- `charset_overrides.json` — 34 corrections, mostly kanji the shared table gets
  wrong (`巻`, `瞳`, `舐`, `噛`, `綯`, `祖`, `嬢`, `癪`, `麺`, `轢`, `醸`, `讐`,
  `儚`, `錆`, `溌`, `貞`, `囮`, `凪`, …) plus space/quote fixes (`0x8000` →
  ideographic space, `0x803f` → space, `0x8046` → `′`, `0x805e` → `＼`,
  `0x80e3` → `…`). Per `NOTICE.md`, these stay separate from the upstream charset
  because some source glyphs (`曰`, `棲`, `風`) are legitimate characters in other
  slots and cannot be replaced globally.
- `compound_chars.map` — 22 entries mapping one PUA glyph to multiple characters:
  `[E01C]=¹⁸`, `[E01D]=⁻¹⁹`, `[E01E]=⁻²⁴`, `[E01F]=キタ`, `[E020]=ー`,
  `[E068]=,_`, `[E094]=ｷﾞ`, `[E095]=ョエ`, `[E096]=カエ`, `[E097]=レ`,
  `[E098]=八八`, `[E099]=アッ`, `[E09B]=マダ`, `[E09D]=チン`, `[E09E]=オワ`,
  `[E09F]=タ`, plus ranges `[E000-E01A]=?`, `[E021-E067]=①`, `[E06D-E07F]=?`.
  Format `[XXXX]=text` or `[XXXX-YYYY]=text`; ranges expand to one entry per code
  point (`parseMagesCompoundMap`, `mages_decoder.ts:64`).

### Text vs. geometry split

- **`text`** — authoritative dialogue: includes speaker brackets and spaces,
  keeps ruby base text, drops ruby readings.
- **`glyphs`** — geometry only, and only where `width > 0 && height > 0`.
  Controls get no box; zero-sized glyphs are excluded.

So `【` and `】` exist in the text but never receive an invented rectangle.

### Line grouping

`groupLines` (`mages_decoder.ts:98`) walks visible glyphs sequentially, comparing
each glyph's vertical center against the current group's:

```text
tolerance = max(4, min(group height, glyph height) * 0.4)
```

Within tolerance → same line; otherwise start a new one. Each line records a
union `bounds` plus `glyphStart`/`glyphEnd` into the visible-glyph array. This is
what preserves engine word-wrap without guessing.

## Stage 9 — Building the geometry object

`handleTextLayout` (`session.ts:115`) drops the event if decoded text is blank or
there are no lines/glyphs, then assembles `gsm_text_geometry_v1` (Part 3) and
calls `onText` with `{ text, hookId, hookFunction, engine: 'mages', exeName,
copyToClipboard, capturedAt, sourceSequence, revisionWindowMs: flushDelayMs,
mergeFragments: false, textGeometry }`.

`mergeFragments: false` means each emitted layout is a complete dialogue event,
not a fragment to merge into a previous line.

`sanitizeTextGeometry` (`text_geometry.ts:96`) is a defense-in-depth validator
for the same shape, but on this path geometry is built in-process from
already-sanitized data, so it is currently exercised only by tests. It is the
hook to use if geometry ever arrives from a less trusted producer.

## Stage 10 — Adapting to the existing overlay contract

`textGeometryToOverlayPayload` (`text_geometry.ts:189`) converts geometry to
`gsm_overlay_coords_v1` — the same shape an OCR engine produces. Rectangles
become four explicit corners (`toBoundingRect`, `text_geometry.ts:174`).

Because the MAGES decoder always attaches `text` to every glyph,
`hasExactGlyphText` is true and the exact path is taken: **one overlay "word" per
glyph** with that glyph's own box, and line text built by concatenating the
line's glyph texts. The character-slicing fallback below it exists for producers
that supply boxes without text; it is dead for MAGES.

Emitted markers:

```text
coordinate_space.mode  = "source_content"
coordinate_space.source_width/height = logical space
producer.kind          = "engine-hook"
producer.version       = 1
producer.integrationId = "mages-steins-gate-steam"
bypass_ocr             = true
```

Empty words and lines are filtered; if nothing survives it returns `null` and no
geometry is attached. Note that overlay line text omits the speaker brackets and
spaces the authoritative `text` contains — deliberately not the same string.

## Stage 11 — Transport to Python

`sendTextHookLine` (`main.ts:3078`) runs geometry through
`textGeometryToOverlayPayload` and attaches the result as `dict_from_ocr`, then
calls `submitTextObservation` (`runtime/text_ingress.ts`): topic
`text.ingress.v2`, 350 ms request timeout, retry backoff `50/100/200/400 ms`
while the backend is disconnected or replies `backpressured`, cap of 256
unacknowledged observations. No separate MAGES channel — identical ingress to
Textractor/Luna/Agent plus one extra key.

## Stage 12 — Python text pipeline

`ingest_text_v2_payload` (`gametext.py:873`) pulls out `dict_from_ocr` and, for
`engine == "mages"`, logs either the forwarded line-box count or a warning that
MAGES text arrived without position data, then calls `_ingest_line_sync` exactly
as for any other hook.

Python remains authoritative for everything non-geometric: text processing,
text-log projection, statistics, clipboard, mining context, revision/freeze
behavior, overlay dispatch. `sourceSequence` is transported but not yet consumed
by the text coordinator.

## Stage 13 — Overlay: forced OCR bypass

`_is_forced_ocr_bypass_payload` (`get_overlay_coords.py:807`) requires all of:
`schema == "gsm_overlay_coords_v1"`, `bypass_ocr is True`,
`producer.kind == "engine-hook"`, `producer.version == 1`, non-empty string
`producer.integrationId`.

That flag changes three decisions:

1. `_should_use_precomputed_overlay_payload` (line 842) accepts the payload even
   when `_is_use_ocr_result_enabled()` is false. It still requires a
   `window_monitor` with a resolved `target_hwnd`, and still refuses the
   Magpie + `absolute_screen` combination (not applicable — MAGES uses
   `source_content`).
2. OCR engine loading is skipped: `if not has_precomputed_payload or
   (self._is_supplement_mode_enabled() and not force_ocr_bypass)` (line 1088).
   Supplement mode is also disabled for this event, so **no OCR engine is
   instantiated at all** when the payload is usable.
3. The bypass log line names the MAGES source rather than generic precomputed OCR.

## Stage 14 — Logical coordinates → screen percentages

`_try_send_precomputed_overlay_payload` (`get_overlay_coords.py:1929`):

1. Read `source_width`/`source_height` and `mode` (`source_content`).
2. Optionally correct lines against the backlog sentence
   (`_correct_ocr_with_backlog`) — note this runs even on exact engine text.
3. Drop boxes below the overlay minimum character size. Nothing left → `False`.
4. `_resolve_overlay_geometry` (line 1763) resolves the *current* window:
   `get_window_client_physical_geometry(hwnd)` gives client origin and size; the
   offset is made monitor-relative by subtracting the monitor origin.
5. `_convert_source_space_results_to_percentages` (line 1804) transforms every
   corner of every line and word box:

```text
scale_x = client_width / source_width
scale_y = client_height / source_height
screen_x  = raw_x * scale_x + offset_x + monitor_left
percent_x = (screen_x - monitor_left) / monitor_width        # same for y
```

6. Cache the raw payload under `last_raw_source = "precomputed"` and send with
   `is_final=True` — one authoritative send, because the text came from a stable
   hook rather than an evolving OCR scan.

Because the **raw logical** coordinates are cached rather than resolved screen
boxes, the reprocess path (line 2726) re-derives percentages against a new client
rect when the window moves or resizes — no re-hook, no re-OCR.

## Stage 15 — Advancing dialogue

`advance` (`payload.js:136`), exposed as a Frida RPC, invoked via
`advanceEngineHookSession` (`session.ts:310`) through the `texthook.advance` IPC
channel. Runs inside the game process:

1. `findMainWindow`.
2. `AttachThreadInput` to the current foreground thread and the target thread as
   needed, so foreground activation is permitted.
3. `ShowWindow(SW_RESTORE = 9)`, `BringWindowToTop`, `SetForegroundWindow`.
4. Wait 50 ms, then re-check whether the target is actually foreground.
5. `foreground-click`: compute `(0.5 * clientW, 0.8 * clientH)`,
   `ClientToScreen`, save cursor via `GetCursorPos`, `SetCursorPos`,
   `mouse_event(MOUSEEVENTF_LEFTDOWN = 0x0002)`.
6. Hold 60 ms → `MOUSEEVENTF_LEFTUP = 0x0004`, restore cursor, detach input queues.
7. Resolve `{ window, sequence, delivery, activated, foregroundAtDelivery }`.

The 60 ms hold is deliberate: a frame-polled engine can miss a down/up pair
delivered inside one frame. A `foreground-key` variant (`keybd_event`, with
`virtualKey`/`scanCode`) exists in the payload and manifest schema but is unused
by this package. `trace-text-conversion.mjs` uses the simpler VK_RETURN
(`0x0d`/`0x1c`) form.

## Worked example, end to end

```text
raw glyph            (161, 522, 32, 32) in logical space
client               1920 x 1080, engine scale 1.5 -> logical 1280 x 720
scale to client      161 * (1920/1280) = 241.5 ; 522 * (1080/720) = 783
+ window offset      client origin was screen (323, 196) in one probe
                     -> approx screen (564.5, 979)
- monitor origin
/ monitor size       -> monitor-relative percentages sent to the overlay
```

At a 1280x720 client the scale is `1.0` and logical maps 1:1 into client pixels.

---

# Part 3 — Data contracts

Everything needed to reimplement either side of a boundary.

## `gsm_engine_hook_manifest_v1`

Validated by `parseEngineHookManifest` (`support.ts:105`). Field-by-field:

| Field | Type / rule |
| --- | --- |
| `schema` | must be `"gsm_engine_hook_manifest_v1"` |
| `id`, `name`, `engine` | non-empty strings |
| `decoder` | must be `"mages-v1"` (the only registered decoder) |
| `target.platform` | must be `"windows"` |
| `target.architecture` | `"ia32"` or `"x64"` |
| `target.moduleName` | non-empty string |
| `target.executableNames` | non-empty array of non-empty strings |
| `target.knownExecutableSha256` | optional array of `/^[0-9a-f]{64}$/i`, lower-cased on load |
| `coordinateSpace.provider` | must be `"window-client-over-memory-scale"` |
| `coordinateSpace.scaleXRva`, `scaleYRva` | `/^0x[0-9a-f]+$/i` |
| `payload` | relative path, no `..`, no absolute |
| `resources.charset` | relative path |
| `resources.charsetOverrides` | optional relative path |
| `resources.compoundCharacters` | relative path |
| `signatures.textBuilder`, `signatures.lineLayout` | non-empty strings (Frida match patterns) |
| `memory.codeCountRva`, `codesRva`, `metricsRva`, `positionsRva` | hex RVAs |
| `memory.metricStride`, `positionStride` | positive integers ≤ 256 |
| `memory.maximumCodes` | positive integer ≤ 2000 |
| `capture.acceptedModes` | non-empty array of integers `0..255` |
| `advance.method` | `"foreground-key"` (+ `virtualKey`, `scanCode`, each `1..255`) or `"foreground-click"` (+ `clientXRatio`, `clientYRatio`, each strictly `0 < r < 1`) |

**There is deliberately no coordinate width or height field, and no
fixed-resolution provider.** `support.test.ts` asserts that a manifest trying to
configure a fixed coordinate space is rejected, and that both live engine-scale
addresses are required.

## `gsm_engine_hook_message_v1`

```ts
// payload -> host
type EngineHookMessage =
  | { schema: 'gsm_engine_hook_message_v1'; type: 'ready';
      integrationId: string; diagnostics: Record<string, unknown> }
  | { schema: 'gsm_engine_hook_message_v1'; type: 'diagnostic';
      level: 'info' | 'warn' | 'error'; message: string }        // message <= 2000 chars
  | { schema: 'gsm_engine_hook_message_v1'; type: 'text-layout';
      integrationId: string;
      sequence: number; capturedAt: number;
      callerOffset: string | null;                                // <= 32 chars
      mode: number; style: number;                                // 0..255
      coordinateSpace: { kind: 'engine-logical'; width: number; height: number };
      positionedCodes: Array<{ engineIndex: number; code: number;
                               x: number; y: number;
                               width: number; height: number }> };
```

On the wire the payload sends
`coordinateSpace: { kind: 'scaled-window-client', clientWidth, clientHeight, scaleX, scaleY }`;
the host converts it to `engine-logical`. Bounds:

```text
MAX_CODES               2000
MAX_COORDINATE_SPACE    16384
MAX_ABSOLUTE_COORDINATE 32768
MAX_GLYPH_DIMENSION     4096
MAX_RENDER_SCALE        16
```

The `ready` diagnostics payload contains `module`, `moduleBase`, `moduleSize`,
`textBuilderOffset`, `lineLayoutOffset`, `coordinateSpaceProvider`,
`scaleXOffset`, `scaleYOffset`. The `diagnostics` RPC additionally returns the
absolute `textBuilder` / `lineLayout` addresses and the integration ID.

## `gsm_text_geometry_v1`

```ts
interface TextGeometryV1 {
  schema: 'gsm_text_geometry_v1';
  coordinateSpace: { kind: 'engine-logical'; width: number; height: number };
  bounds: { x: number; y: number; width: number; height: number };
  lines: Array<{ bounds: Rect; glyphStart: number; glyphEnd: number }>;
  glyphs?: Array<{ engineIndex: number; text?: string;
                   x: number; y: number; width: number; height: number }>;
  producer: { kind: 'engine-hook'; version: 1; integrationId: string };
}
```

`sanitizeTextGeometry` limits: ≤ 2000 glyphs and ≤ 2000 lines, rect `width`/
`height` ≥ 1, glyph dimension ≤ 4096, glyph `text` 1..32 chars,
`integrationId` ≤ 128 chars, `glyphEnd > glyphStart`, and `glyphEnd` within the
glyph array when glyphs are present. `producer.kind` must be `engine-hook` and
`version` exactly `1` — `text_geometry.test.ts` asserts that legacy
Agent-owned provenance (`mages-agent`) is rejected.

**Historical note:** the handoff proposed `coordinateSpace.kind: 'engine'` with
literal `1280 x 720`, and `producer.kind: 'mages-agent'` with an optional
`dialogueWindow`. Both were changed: the space is now derived per event, and the
producer identifies the engine-hook framework rather than a game-specific Agent.

## `gsm_overlay_coords_v1` (pre-existing contract, reused)

```ts
interface PrecomputedOverlayCoordinatesV1 {
  schema: 'gsm_overlay_coords_v1';
  coordinate_space: { source_width: number; source_height: number;
                      mode: 'source_content' };   // also 'absolute_screen' elsewhere
  lines: Array<{ text: string; bounding_rect: Rect4;
                 words: Array<{ text: string; bounding_rect: Rect4 }> }>;
  producer: TextGeometryV1['producer'];
  bypass_ocr: true;
}
// Rect4 = { x1,y1, x2,y2, x3,y3, x4,y4 } clockwise from top-left
```

The `absolute_screen` mode (with `capture_origin`) belongs to the area-select OCR
path and is skipped while Magpie scaling is active; `source_content` is what the
engine hook uses.

## Text-hook / ingress payload

```ts
interface EngineHookTextPayload {           // session.ts -> sendTextHookLine
  text: string; hookId: string; hookFunction: string;
  engine: 'mages'; exeName: string;
  copyToClipboard: boolean;
  capturedAt: number; sourceSequence: number;
  revisionWindowMs: number; mergeFragments: false;
  textGeometry: TextGeometryV1;
}

interface TextHookLinePayload {             // main.ts:3065
  text: string; hookId?: string; hookFunction?: string;
  engine?: 'textractor' | 'luna' | 'agent' | 'mages';
  exeName?: string; copyToClipboard?: boolean;
  capturedAt?: number; sourceSequence?: number;
  revisionWindowMs?: number; mergeFragments?: boolean;
  textGeometry?: TextGeometryV1;
}
```

`sendTextHookLine` adds `source: 'texthook'`, `sourceInstance`,
`sourceDisplayName` (engine · exe · `#hookId`), and `dict_from_ocr` when a
precomputed payload was produced.

## Runtime status object

`getEngineHookRuntimeStatus` (`session.ts:332`) returns
`{ running: true, engine: 'mages', arch, pid, exeName, source, selectedHookId,
hookCount: 1, flushDelayMs, copyToClipboard }`. `getRuntimeStatus` in
`texthook.ts` checks the engine hook first, then Agent, then the CLI session.

## IPC surface touched

| Channel | Behavior with an engine hook active |
| --- | --- |
| `texthook.advance` | **new** — calls the payload's `advance` RPC |
| `texthook.listHooks` / `texthook.hooks` | returns the single engine-hook entry |
| `texthook.selectHook` | succeeds only for the active integration ID |
| `texthook.getStatus` | returns the engine-hook status object |
| `texthook.attachManualHookCode` | rejected: "Manual H/R-code hooks are not used by built-in engine hooks." |
| `texthook.setFlushDelayMs` / `setCopyToClipboard` | routed to the engine-hook session first |
| `texthook.text` | emitted per event with `{ hookId, text, ts: capturedAt }` |

## HTTP endpoint added

`POST /set_stats_gathering_enabled` with `{"enabled": <bool>}` sets the inverse
`advanced.dont_collect_stats`; a non-boolean returns 400. Used during
reverse-engineering so test dialogue is not recorded into stats. The reusable
prompt requires disabling stats before discovery and re-enabling afterwards.

---

# Part 4 — RE and validation toolkit

All seven scripts live in `scripts/engine-hooks/` and take a PID or process name.
`+offset` syntax means "main module base + offset".

### `run-support.mjs` — validate the packaged artifact

```powershell
npm run build:main
node scripts/engine-hooks/run-support.mjs --support=<package-id> --pid=<pid> --advance --timeout=12000
```

Loads the real manifest and payload from the catalog, injects them the same way
Electron does, and prints `ready` diagnostics, an `advance` result, then the
first decoded `text-layout`: integration ID, sequence, callerOffset, mode, style,
the raw coordinate measurement, the derived coordinate space, decoded text, line
bounds, glyph count, and first/last glyph boxes. It imports the compiled decoder
and protocol from `dist/main/...`, so `build:main` must run first. It resolves the
PID by executable name when `--pid` is omitted, and refuses ambiguity. It only
implements decoder `mages-v1`.

**This is the acceptance gate**, because it exercises the shipped package rather
than a throwaway probe.

### `probe-runtime.mjs` — inventory

```powershell
node scripts/engine-hooks/probe-runtime.mjs <pid-or-name> [--imports] [--ranges]
```

Arch, platform, pointer size, every module with base/size/path, optionally the
main module's imports and the `r--`/`rw-`/`r-x` ranges intersecting it. First
thing to run on a new target.

### `scan-memory.mjs` — find a signature

```powershell
node scripts/engine-hooks/scan-memory.mjs <pid-or-name> "<hex pattern>" [--scope=main|writable|all]
```

Asynchronous `Memory.scan` in 16 MB chunks over the selected scope, reporting
address, size, protection, owning module, and module offset. `--scope=main`
restricts to ranges intersecting the main module — use it. `writable` filters to
main-module-owned `rw-` ranges. Chunking plus async scanning is what keeps the
game alive; a blocking full-heap scan is what timed out during the D3D9 attempt.

### `disassemble.mjs` — read live instructions

```powershell
node scripts/engine-hooks/disassemble.mjs <pid-or-name> +0x496a0 [count=64]
```

Prints `address (moduleOffset)  bytes  mnemonic operands`. Essential because the
on-disk image is packed — this is the only way to see the real prologue you are
about to turn into a signature.

### `find-callers.mjs` — who calls this

```powershell
node scripts/engine-hooks/find-callers.mjs <pid-or-name> +0x48ae0
```

Scans `r-x` ranges inside the main module for `E8 rel32` call sites whose
computed destination equals the target, printing address and module offset. How
you walk from a known text hook up to the layout functions.

### `trace-text-conversion.mjs` — find where text becomes text

```powershell
node scripts/engine-hooks/trace-text-conversion.mjs <pid-or-name> [--duration=10000] [--advance=2]
```

Hooks `MultiByteToWideChar` and reports conversions whose output contains
CJK (`　-ヿ㐀-鿿`), with code page, text, input pointer, and the
caller's module+offset. It can drive the game itself with a VK_RETURN press.
Useful on an unknown engine to locate the text lifecycle before you know any
function.

### `probe-d3d9-device.mjs` — the recorded dead end

```powershell
node scripts/engine-hooks/probe-d3d9-device.mjs <pid-or-name>
```

Walks `data` sections of the main module and `d3d9.dll` looking for pointers
whose vtable slots 0/17/48 (`QueryInterface`/`Present`/`GetViewport`) all land
inside `d3d9.dll`. Kept as documentation that D3D interception was tried and
produced no draw calls during correlated text events. Do not start here.

---

# Part 5 — Adding a game, and growing this into a full hooker

## What is already generic vs. still MAGES-specific

| Concern | State |
| --- | --- |
| Catalog, manifest validation, hash pinning, path containment | **generic** |
| Message schema, bounds, logical-space derivation | **generic** (provider is one enum value) |
| Frida lifecycle, readiness, diagnostics, advance RPC, settings | **generic** |
| Geometry schema and overlay conversion | **generic**, source-agnostic |
| Python forced-bypass trust check | **generic** for any `engine-hook` producer |
| Decoder | `decoder: 'mages-v1'` is the only accepted value; `session.ts` calls `decodeMagesLayout` directly |
| Payload | per-package by design |
| `TextHookEngine` union | `'mages'` is a hard-coded engine name across texthook/main/auto_launcher/renderer |
| Validation runner | refuses any decoder but `mages-v1` |

So a **second MAGES game** is a data problem. A **non-MAGES engine** needs a
decoder registry (replace the direct `decodeMagesLayout` call and the
`decoder === 'mages-v1'` checks with a lookup), and a **second engine family**
probably wants the `'mages'` engine literal replaced by something like
`'builtin'` plus the integration ID.

## Checklist for a new package

1. `manifest.json` with its own ID, executable name(s), architecture, and
   `knownExecutableSha256`.
2. Byte signatures for the text-builder and layout equivalents, each verified to
   match **exactly once** in the live process (`disassemble.mjs` →
   `scan-memory.mjs --scope=main`).
3. Data RVAs for count/codes/metrics/positions plus the render-scale floats,
   valid for that exact hash.
4. Charset table, overrides, and compound map for its font; `NOTICE.md` for any
   copied resource.
5. `capture.acceptedModes` verified against live evidence to exclude measurement
   passes, backlog, menus, history, and duplicate passes.
6. `advance` strategy verified to cause **exactly one** progression per RPC.
7. Live validation with `run-support.mjs` against the packaged artifact, at **two
   different client sizes** — validating only where the render scale is `1.0` will
   not catch a logical-canvas mismatch.
8. `docs/<GAME>_ENGINE_HOOK.md` with hash, signatures, encoding/control behavior,
   geometry evidence, advance behavior, attribution, limitations, and the exact
   validation commands.

## Live acceptance matrix

From the handoff — verify at minimum:

- one-line dialogue; automatic wrapping; explicit line breaks;
- ruby/furigana; speaker/name tag; dialogue without a speaker;
- choices; backlog/history; phone mail/messages;
- windowed and fullscreen;
- at least two client resolutions / aspect ratios;
- game restart and scene/save change (resolver must not depend on a previously
  observed base address);
- unsupported signature → text-only capture (not yet implemented, see Part 8);
- detach/re-attach without leaving hooks behind.

During development, render debug rectangles over a captured frame and compare
several glyph origins visually. **Do not use OCR rectangles as the correctness
oracle** — they are a rough cross-check only.

## Memory-safety rules (carry these into any rewrite)

- Scan only the live main module and narrowly selected ranges; never a blocking
  full-heap scan.
- Require unique signature matches; validate surrounding instructions.
- Resolve pointers from instruction operands after relocation.
- Check `Process.findRangeByAddress` (or equivalent) before reading each resolved
  region — **the shipped payload does not do this yet**; it relies on the hash gate.
- Clamp all engine counts and outgoing array sizes.
- Use signed 32-bit reads for coordinates and metrics.
- Reject non-finite derived rectangles and unreasonable viewport sizes.
- Keep per-thread pending state bounded and expire it quickly; clear it on detach
  and when a new text event supersedes an old one.
- Never let geometry failure suppress decoded text.

## The reusable agent prompt

`docs/prompts/BUILD_GAME_ENGINE_HOOK_SUPPORT.md` is a fill-in-the-blanks prompt
for adding a new game. Its hard constraints, worth restating because they encode
the design intent:

- Implement through `electron-src/main/engine_hooks/` only. **No Agent** script,
  helper, import, invocation, or message format. (Existing Agent scripts at
  `%APPDATA%/GameSentenceMiner/agent-scripts` may be *read* for reference, with
  credit.)
- Disable stats gathering before discovery; re-enable when finished.
- Write failing tests for new manifest fields, decoder behavior, control codes,
  geometry conversion, or protocol variants **before** implementing them.
- Inventory the target without mutating it: process name, full path,
  architecture, file/product version, command line, module names/sizes, SHA-256.
- Discover the displayed-text lifecycle independently: source buffer/builder,
  encoding and control semantics, displayed-vs-other-pass discrimination, and the
  final layout point where coordinates are complete.
- Prove the coordinate transform. A `GetClientRect` result alone does not prove
  the raw coordinate space; trace viewport/render-scale state and verify with
  screenshots at two sizes. Never guess a fixed resolution or report destination
  dimensions as the source space.
- Never ship an absolute address or PID; hash-pin build-specific RVAs; fail closed
  with a useful diagnostic on unknown hash, missing signature, ambiguous match,
  invalid count, or corrupt coordinate.
- Only trusted `producer.kind = "engine-hook"` versioned payloads may force OCR
  bypass.
- Every renderer string via `t("key")`, with English, Japanese, and Ukrainian
  entries.
- Validate the **packaged artifact**, not a throwaway probe, and capture evidence:
  package/build identity, unique signature offsets, an advance result, exact
  decoded text, current coordinate-space dimensions, line bounds, glyph count,
  first/last glyph boxes.
- Then: focused Vitest, relevant Electron builds, `.venv` pytest for changed
  Python paths, `uv run ruff format GameSentenceMiner tests scripts`, and re-run
  tests after formatting.

Acceptance criteria from the same prompt: catalog selection starts the hook for
the exact supported build; no Agent dependency or fallback; one advance RPC
advances exactly once; displayed dialogue decodes correctly with measurement and
duplicate passes excluded; glyph and line coordinates align after the declared
dynamic transform with no hard-coded width/height; unknown builds and ambiguous
signatures fail safely; tests and builds pass; licensing recorded; final report
contains concrete live evidence.

---

# Part 6 — UI, i18n, profiles, packaging

## Renderer

`TextHookTab.tsx` adds `mages` to the `TextHookEngine` union and:

- an engine `<option value="mages">` labelled from `texthook.engine.mages`;
- a notice block (`role="note"`, `aria-labelledby="texthook-mages-title"`) with a
  title, an experimental badge, an availability paragraph, a
  `BUILT_IN_HOOK_SUPPORTED_GAMES` list, and a description;
- an **Advance text** button in `.ocr-sticky-footer-actions`, rendered only when
  `status.running && status.engine === "mages"`, calling `texthook.advance` and
  surfacing `texthook.mages.advanceFailed` on failure;
- manual H/R-code UI restricted to `engine === "luna" || engine === "textractor"`;
  Agent script path restricted to `engine === "agent"`;
- profile save now sends `manualHookCode` only for Luna/Textractor and
  `agentScriptPath` only for Agent (previously both were always sent);
- `visibleHooks` shows all hooks for `agent` and `mages` rather than filtering to
  hooks that have produced text.

New i18n keys (English shown; `ja.json` and `ukr.json` mirror them):

```text
texthook.engine.mages              "Built-in Game Hook (Experimental)"
texthook.mages.title               "Built-in Game Hook"
texthook.mages.experimentalBadge   "Experimental"
texthook.mages.availability        only the exact STEINS;GATE Steam build is supported
texthook.mages.support.title       "Currently supported"
texthook.mages.support.steinsGate.name     "STEINS;GATE"
texthook.mages.support.steinsGate.details  "Steam for Windows — supported 32-bit (x86) executable build"
texthook.mages.description         attaches directly, no OCR or external Agent script
texthook.mages.advance             "Advance text"
texthook.mages.advanceFailed       "Could not advance the game text."
```

New CSS classes in `styles.css`: `.texthook-mages-notice`,
`.texthook-mages-heading`, `.texthook-mages-badge`,
`.texthook-mages-availability`, `.texthook-supported-games`,
`.texthook-supported-games__label`, `.texthook-supported-games ul`,
`.texthook-supported-games li`, `.texthook-supported-games li span`.

## Profiles and auto-launch

`normalizeProfile` and `startHookSession` accept `engine: "mages"`.
`AutoLauncher.resolveIntegratedEngine` returns `"mages"` immediately for such a
profile — the only engine that needs no hook ID, hook function, manual code, or
Agent script path. `IntegratedTextHookEngine` gains `"mages"`.

## Packaging

The package ships via `package.json` `extraFiles`: `electron-src/assets` →
`resources/assets`, excluding `texthook/**`. At runtime `getAssetsDir()` resolves
`process.resourcesPath/assets`, so the catalog is ASAR-safe.

---

# Part 7 — Tests and verification status

## Test inventory

`electron-src/main/engine_hooks/support.test.ts`
- loads and validates the checked-in STEINS;GATE package
- uses the STEINS;GATE script character variants without changing legitimate kanji
- resolves a support package by executable, architecture, and build hash
- rejects a manifest that attempts to configure a fixed coordinate space
- requires both live engine-scale addresses

`electron-src/main/engine_hooks/protocol.test.ts`
- accepts a bounded text-layout message
- derives logical dimensions from each live window and engine-scale measurement
- normalizes scaled client measurements and rejects fixed coordinate claims
- rejects malformed or oversized target data

`electron-src/main/engine_hooks/mages_decoder.test.ts`
- decodes engine codes and groups wrapped glyphs into positioned lines
- keeps base text and suppresses ruby readings
- marks a leading speaker segment without inventing glyph boxes for brackets
- expands compound-character mappings from the game profile
- rejects unknown character codes instead of emitting corrupt text

`electron-src/main/ui/text_geometry.test.ts`
- sanitizes standalone engine-hook geometry
- uses exact engine glyph text instead of proportionally guessing text positions
- rejects legacy Agent-owned coordinate provenance

`electron-src/renderer/src/components/tabs/TextHookTab.test.tsx` — jsdom render
of the tab with mocked IPC.

`tests/util/overlay/test_get_overlay_coords_precomputed_magpie.py`
- engine-hook payload can explicitly bypass overlay OCR
- untrusted precomputed payload (`producer.kind = "mages-agent"`) cannot force bypass

`tests/web/test_texthooker_text_intake_api.py` — `/set_stats_gathering_enabled`
requires an explicit boolean; rejects implicit or missing state.

The decoder tests use a synthetic 7-entry charset — `' ABCDE'` plus one
private-use slot at `U+E000` for the compound case — so they stay readable
without the real 2895-character table. Worth keeping as a pattern.

## Not covered by any test

Frida attach/readiness lifecycle; detach races; actual payload execution;
Electron→Python transport end to end; final overlay rendering; MAGES auto-launch;
repeated identical dialogue; window resize with unchanged dialogue;
geometry-failure fallback.

## Verification performed at `3a1cf3d6`

In a detached worktree at the exact commit.

**Passed:** focused Vitest (5 files, 24 tests); Electron main TypeScript build;
Electron renderer Vite build; JSON parse of all modified locale files.

**Failed:** focused Python tests — 21 passed, 1 failed:

```text
test_google_lens_ocr2_crop_keeps_minimum_context
expected (12, 12)
actual   (14, 14)
```

A 4x4 crop with 5 px per side is 14x14; the implementation and the constant
agreed, the assertion did not. `a83893e3` rewrote the assertion to derive from
the constant (`4 + 2 * padding`) and set the pad to `0`; `d68cc9d4` then set it
to `10`.

**Hosted checks:** the exact SHA had successful Windows, Linux, and macOS
packaging jobs and successful CodeQL analysis. Its Python matrix jobs were
cancelled, so no green Python result was established for this commit.

**Not reproducible on the analysis host:** the live Frida integration needs
Windows, the exact supported executable, and a running STEINS;GATE process. The
runtime claims (signature offsets, observed render scales, the 27-glyph line) are
read from the checked-in documentation rather than independently reproduced on
Linux. The committed screenshots show the game at different sizes but do not
display debug rectangles proving overlay alignment.

---

# Part 8 — Known gaps, limitations, roadmap

## Behavior details worth knowing before changing anything

- **Deduplication is one global fingerprint** built from `code:x:y` per glyph
  joined by `|` (`payload.js:313`). Width, height, client size, render scale, and
  the build sequence are absent from it.
- **A build emits at most once** — the build is deleted after a successful send,
  and the text-builder `onEnter` clears stale builds for the thread.
- **Failure emits a diagnostic, not text.** If `readLayout` or
  `readCoordinateSpace` throws, a `diagnostic` message is sent and no
  `text-layout`.
- **`build.codeCount`** is recorded and never read.
- **`sanitizeTextGeometry`** is only called from tests on this path.
- **Overlay line text ≠ authoritative text** (brackets and spaces omitted).
- **The overlay requires a resolved target window** — without
  `window_monitor.target_hwnd`, `_should_use_precomputed_overlay_payload` is
  `False` regardless of the bypass flag.
- **`_correct_ocr_with_backlog` runs on exact engine text**, which is at best a
  no-op and at worst a corruption path.

## Limitations

### No text-only fallback

The handoff is emphatic that geometry failure must still emit decoded text
("Geometry support should be additive, never a new failure mode"). The shipped
payload does not do this. Text reaches GSM only if both signatures resolve,
layout memory reads cleanly, coordinate-space measurement succeeds, the host
decoder succeeds, and at least one visible line and glyph survives. Python's
"MAGES text arrived without position data" warning therefore has no normal path
that can trigger it. **This is the single biggest gap for a general-purpose
hooker.**

### Duplicate fingerprint is too weak

Because the fingerprint is `code:x:y` only, and global:

- two consecutive identical dialogue lines at the same position collapse into one
  event;
- a resize-only layout update can be suppressed, since width, height, client
  dimensions, and render scale are not in the fingerprint;
- the fingerprint is not associated with a build sequence.

### Fragment merging is unresolved

`mergeFragments: false` and an unconsumed `sourceSequence` mean each layout is
assumed to be a complete dialogue event. A game that lays out text progressively
would produce N separate records instead of N revisions of one line. The
coordinator replaces a same-source revision's metadata with the newest
observation's, which is usually right for a progressively updating line but is
untested here.

### Geometry trust is shallow in Python

The forced-bypass check tests only schema, `bypass_ocr`, `producer.kind`,
`producer.version`, and a non-empty integration ID. That is a local trust marker,
not cryptographic provenance or catalog revalidation; a sufficiently trusted
local bus producer could forge it.

### Forced bypass can produce a blank result

If a payload is recognized but its words are filtered out later — e.g. by an
aggressive minimum-character-size setting — OCR engines were never loaded because
forced bypass disabled them, leaving the event with neither precomputed boxes nor
an immediate OCR fallback.

### Window selection is first-visible-wins

`findMainWindow` takes the first visible top-level window owned by the process. A
splash, launcher, or auxiliary window could yield the wrong client measurement or
receive the synthetic advance click.

### Memory safety is hash-dependent

The payload clamps the glyph count but does not verify each fixed RVA with
`Process.findRangeByAddress` before reading. The exact-hash gate reduces the risk
substantially, but this is less defensive than the design document requires.

### Platform and scope

Windows-only (`session.ts` returns early on non-`win32`), x86-only in practice
(the schema allows `x64`), one package, one decoder, one game, one build.

### Geometry does not reach Python's metadata

The handoff's Phase 3 (copy `textGeometry` into `metadata_extra`, decide
transient-vs-persistent, extend `TextRecordSnapshot.to_serializable()`) was never
done. Geometry reaches the overlay as `dict_from_ocr` and stops there. Anything
wanting per-glyph data downstream — per-glyph dictionary interaction, crop
selection, engine-layout debugging — needs that work. Note the handoff's warning:
**do not assume JavaScript string indexes equal engine glyph indexes**; compounds
and ruby break that mapping.

### Mixed commit scope

`3a1cf3d6` mixes the engine hook with Google Lens OCR2 changes, overlay settings
compatibility, a development endpoint, RE scripts, ~6 MB of temporary
screenshots, and a changed backup binary. That makes review, regression
attribution, and selective backporting harder.

## Roadmap toward a full hooker

Ordered by value, combining the review findings with the handoff's unfinished
phases:

1. **Text-only fallback.** Emit decoded text when geometry extraction or
   conversion fails, with a short deadline per pending build. Restores the
   "additive, never a new failure mode" property.
2. **Sequence-aware dedup.** Key the fingerprint by build sequence and include
   geometry and coordinate-space in it, so repeated identical lines and
   resize-only updates both survive.
3. **Decoder registry.** Replace the direct `decodeMagesLayout` call and the
   `decoder === 'mages-v1'` checks with a named registry so a second engine
   family is a package plus a decoder module. Generalize `run-support.mjs` at the
   same time.
4. **Rename the engine axis.** `'mages'` as a `TextHookEngine` value does not
   scale; `'builtin'` plus `integrationId` does. Touches texthook, main,
   auto_launcher, renderer, i18n, profiles.
5. **Per-read range validation** in the payload (`Process.findRangeByAddress`),
   so a mismatched build degrades instead of reading arbitrary memory.
6. **Harden the Python trust boundary**, or move bypass authorization into an
   authenticated internal command path rather than a payload field.
7. **Geometry into `metadata_extra`** with an explicit decision on persistence
   and serialization, then a real consumer (per-glyph lookup, OCR-free crop
   selection).
8. **Tests** for repeated identical lines, resizing, malformed geometry, filtered
   geometry, detach/start races, and the fallback path.
9. **Better window selection** than first-visible-wins.
10. **Split commits** — feature, unrelated OCR work, and repository artifacts.

---

# Part 9 — Unrelated changes in the same commits

### Google Lens OCR2 crop

`3a1cf3d6` adds `GOOGLE_LENS_OCR2_CONTEXT_PADDING = 5` as a minimum pad applied
when the OCR2 engine key normalizes to `glens`/`googlelens`/`lens`, saves
before/after crops to `last_ocr2_optimization_precrop.png` /
`last_ocr2_optimization_crop.png` when advanced OCR debugging or
`GSM_SAVE_OCR_DEBUG_IMAGES` is on, records `requested_padding` and
`debug_images` in the `ocr2.crop` diagnostic, drops hard-coded browser headers in
favor of `curl_cffi` Chrome impersonation, and replaces `fpng` with
`fpng-py-fix`. Intent: stop tight dialogue crops from resembling mathematical
expressions and being routed to Lens's formula recognizer.

`a83893e3` sets the pad to `0`, rewrites the crop test to derive its expectation
from the constant, and adds a real fix for the underlying problem: detect a
Lens response whose every word is typed `FORMULA`
(`_google_lens_payload_is_formula_only`, `google_lens_response_is_formula_only`),
surface `google_lens_formula_only` in the pipeline payload, and fall back to the
OCR1 result (`_fallback_formula_only_google_lens_result_to_ocr1`) with an
`ocr2.formula_fallback` diagnostic. It also deletes the stray `_native.pyd~` and
adds `tests/ocr/test_ocr_runtime_regressions.py` and further
`tests/ocr/test_two_pass_ocr.py` coverage.

`d68cc9d4` sets `GOOGLE_LENS_OCR2_CONTEXT_PADDING = 10`.

### Overlay indicator compatibility

A full settings snapshot contains both modern `showTextIndicators` and retired
`showTextBackground`. The legacy key previously overwrote the modern one; now the
legacy path runs only when the modern key is absent
(`GSM_Overlay/index.html`, covered by `tests/test_overlay_text_indicators.py`).

### Stats development endpoint

`POST /set_stats_gathering_enabled` — see Part 3.

---

# Appendix — Attribution

`charset.utf8` and `compound_chars.map` come from Committee of Zero's
[`sc3tools`](https://github.com/CommitteeOfZero/sc3tools) under the MIT License;
the full notice is in the package's `NOTICE.md` and must travel with any copy.

`charset_overrides.json` records the slot-specific display-character choices used
by the installed `PC_Steam_MAGES_Steins;Gate.js` Agent script. They are kept
separate from the upstream charset because some source glyphs — `曰`, `棲`, `風`
— are legitimate characters in other slots and cannot be replaced globally.

The Frida payload, protocol, session service, decoder, and GSM integration were
implemented independently. They do not load, modify, or invoke Agent scripts.
External MAGES implementations (`impacto`, `steinsgate_textractor`) were consulted
as engine-format references only.

## Overall assessment

The core idea is sound: hook semantic engine state *after* layout, decode the
game's own glyph records, keep coordinates logical, and adapt them to an existing
precomputed overlay contract. That is more accurate and far cheaper than OCR or
draw-call interception, and the boundaries (support / protocol / session /
decoder / geometry) are clean enough that a second MAGES game is a data problem
rather than a code rewrite.

It should still be treated as experimental: no text-only failure path, valid
repeated dialogue can be suppressed, no automated end-to-end coverage, and at
`3a1cf3d6` an objectively failing test (fixed in `a83893e3`).
