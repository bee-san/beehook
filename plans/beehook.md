# beehook — design and build plan

## Context

`docs/` holds four analyses of existing text hookers — Textractor, 0xDC00/agent,
GameSentenceMiner's OCRless MAGES hook, and a "how to build your own" guide distilled from
Textractor. They were written to make building a fourth tool cheap rather than exploratory, and
beehook is that fourth tool. This document is its design and build plan.

**beehook** is an OCRless text hooker for Windows PC visual novels. "OCRless" means every
character comes from a real value in the game's own address space, never from a screenshot — so
the text is exact rather than recognised, arrives before the frame is drawn, and costs no OCR
engine, no API key, and no GPU. Where the engine keeps its own post-layout glyph rectangles,
beehook emits those too, so a consumer can position words exactly over the game's text with no
OCR anywhere in the path. Each committed line optionally carries a captured voice clip, which is
the piece none of the four prior tools does without an external recorder.

The governing constraint is **as simple as possible, but complete**. The four analyses describe
roughly 50,000 lines of prior art, most of which is scope beehook does not want. The design work
is therefore mostly subtraction — deciding which of the prior tools' hard-won mechanisms are
load-bearing and which are consequences of scope beehook has dropped.

### Decisions that changed after the first draft

Recorded rather than quietly folded in, because each contradicts something an earlier section of
this document once asserted, and the reasoning is the useful part.

| Was | Now | Why |
|---|---|---|
| A resolve cache of signature offsets ships in v1 (old D17) | **Deferred.** The rule that a cache stores RVAs and never absolute addresses survives as a constraint on the future feature. | It buys skipping one bounded signature scan, once, at the start of a session lasting hours — and every line of its design is about not trusting the cache. A performance optimisation carrying correctness risk is the wrong thing to build first. |
| Geometry is optional and additive, with no consumer (old D13) | **Coordinates are a first-class output** with three availability tiers, emitted natively and in a `gsm_overlay_coords_v1`-compatible shape | Coordinates were asked for explicitly. That gives geometry a real consumer, which in turn justifies keeping the per-line grouping an early review had proposed cutting. |
| A per-game `hook.js` runs imperative logic inside the target, gated by a trust tier | **No per-game code runs in the target at all** (D19). The only escape hatch is a host-side `decoder.py` (D20). | Under D4 the imperative work engines need — SC3 controls, ruby, RLE, compound glyphs — is a walk over bytes the host already has. Moving it to Python removes the only thing that could write target memory, which removes the reason trust tiering existed. |
| Profiles live in a shared repository, synced on its own cadence, validated in CI (old D18) | **Local profiles in a two-rank search path**, in a directory format that is repo-shaped on purpose | Sync channels, pinning, precedence, repo CI and a deprecation ladder are machinery for a contributor ecosystem. At one user and one game they are cost without benefit. Deferred, not rejected. |
| One acquisition path: Frida hooks | **Two paths** (D21). An external `ReadProcessMemory` reader for known arrays, which needs no injection, plus Frida hooks for function-argument capture. Polling ships first. | For the first target the arrays *are* the feature, and reading them needs no injected agent, one language, and cannot crash the game. This reverses an earlier cut of polling — correct when polling had no consumer, wrong once it has one. |

One review finding was **rejected**: the proposal to drop `bounds` and `lines[]` from the geometry
object as "consumer work". The `gsm_overlay_coords_v1` adapter requires lines each containing
words, so grouping has a consumer and stays in.

### Confidence note

Three critique passes were planned over the drafts; the completeness and correctness passes both
stalled on oversized input and only the simplicity pass returned. Its twenty findings were
applied (or, in one case, rejected above), and the parts were then checked mechanically for the
cut items and for stale cross-references. The document has **not** had an independent
factual-accuracy pass.

Claims flagged in-text as needing verification, and the right places to distrust first: the
`Interceptor` frame and register-offset convention per architecture; the AGTH register-skew
constant for this frame layout; the process-loopback API names and the Windows build floor they
imply; the host and port a real GameSentenceMiner Agent client expects; the
`gsm_overlay_coords_v1` field spellings against that consumer's current source; whether MAGES
writes its glyph count after the array contents, which is what decides whether a seqlock is
sufficient for the polling path; and which of the GameSentenceMiner analysis's per-build
signatures, RVAs and strides still hold on the build actually installed — every one of those
numbers came from a single session against one executable version.

## Requirements

| Question | Answer | Consequence |
|---|---|---|
| v1 targets | Windows PC visual novels only | No emulators ⇒ **no INT3 traps, no exception handler, no JIT block hooking**. `Interceptor.attach` suffices. Largest single simplification in the design. |
| Audio | Capture a voice clip per line | Per-process WASAPI loopback into a ring buffer, cut and trimmed per line. No OBS, no per-game voice hooks, no TTS. |
| Host language | Python | `frida-python`, `tomllib` in the stdlib, every codec built in. One small native helper for per-process audio. |
| Output | Agent-compatible WebSocket envelope + clipboard | No overlay renderer, no texthooker page of its own, no machine translation. Existing consumers (GameSentenceMiner et al.) work unchanged. |
| Game support | Local declarative profiles in a two-rank search path, in a directory format that is repo-shaped on purpose | The shared repository, its CI validation, and the trust tiering that gated in-target scripts are all **deferred, not rejected** — they are scale machinery for a contributor ecosystem that does not exist at one user and one game. See Part 3. |
| Text coordinates | Yes — emitted alongside the text, in OCR-shaped output | Possible and already proven by GameSentenceMiner's MAGES hook, but **not free the way text is**. Three availability tiers; see Part 6. |

### On coordinates specifically

Short answer: **yes, this is possible, and it is the whole point of "OCRless."** GSM already
ships it for one game — exact text plus per-glyph rectangles read out of the engine's own
post-layout glyph arrays, emitted in the same shape an OCR engine produces so the overlay
skips loading OCR entirely.

The honest caveat, which shapes the plan: text can be generic — one community H-code works on
a game nobody has ever reverse-engineered — but coordinates cannot. They require either the
engine to keep a per-glyph layout array in memory that someone located for that exact build
(Tier 2, high per-game cost, best quality), or the game to draw text through an OS API whose
arguments carry a position (Tier 1, cheap and broad, but many modern VNs draw text as sprites
through Direct3D and expose nothing). Games with neither get Tier 0: exact text, no
coordinates, and beehook emits none rather than guessing. Part 6 specifies all three tiers,
the transform chain, and the traps.

## Locked design decisions

These are settled; the parts below elaborate them rather than revisiting them.

| # | Decision | Why |
|---|---|---|
| D1 | Windows PC visual novels only | Drops the entire trap-breakpoint and emulator-JIT subsystem |
| D2 | Frida for injection, QuickJS runtime, `frida-python` driving it | Never write an injector; both source docs say so outright |
| D3 | Two sides: agent = one plain `.js` file, host = Python | No bundler, no CommonJS loader, no `fs`-over-RPC |
| D4 | **The agent never decodes text** — it ships raw bytes + an encoding label | Deletes iconv-lite, `TextDecoder` shims and per-encoding pointer readers; Python has the codecs already |
| D5 | Profiles are data: `profile.toml` per game, with an optional **host-side** `decoder.py` as the only escape hatch | Textractor's "hook descriptor is data, not code", applied to whole profiles. No per-game code runs inside the game — see D20. |
| D6 | Fail closed on identity: hash-pin the executable, require exactly one profile and exactly one signature match | Agent's lack of this is documented as producing "plausible garbage" |
| D7 | `Interceptor.attach` only | Follows from D1 |
| D8 | H-code compatibility, parsed **host-side** into the same internal descriptor | Highest leverage per line of code for Windows VNs; makes ad-hoc hooking profile-free |
| D9 | Stream identity = (hook id, call site as `module+0xRVA`) | Textractor's `ctx`; separates dialogue from name plates and backlog |
| D10 | Line assembly is a host feature, configured in readable TOML | Same semantics as Agent's `'200++'` mode strings, legible spelling |
| D11 | Suppress only **consecutive** duplicates in a bounded window; never a global seen-set | Repeated identical dialogue is legitimate — GSM's documented bug |
| D12 | **Text-only fallback is mandatory**: geometry, coordinate, and audio failures emit a diagnostic and never suppress the line | Named in the GSM doc as "the single biggest gap" in that implementation |
| D13 | Coordinates are a **first-class output** with three availability tiers, always in the engine's **logical** space with the scale derived live per event, and always additive to a line that ships regardless | The GSM doc calls the logical canvas "the biggest trap" — it is invisible at native resolution. Emitted in a `gsm_overlay_coords_v1`-compatible shape so GSM's overlay bypasses OCR with zero changes. |
| D14 | Agent-compatible four-field prefix + top-level `dict_from_ocr` compatibility metadata + one additive `beehook` object | GSM's generic WebSocket listener already consumes top-level `dict_from_ocr`; native details remain namespaced |
| D15 | Audio via per-process WASAPI loopback ring buffer + native helper | Generic across games, no OBS, no per-game work |
| D16 | Untrusted by default in both directions: validate ranges before reading, re-validate every field after receiving | The data came out of another process's memory |
| D17 | Persist resolved signature offsets as RVAs, keyed by (profile, exe hash, module size) | Agent's `sessionStorage` lesson, done properly |
| D18 | Profiles are **local**, in two ranks: your own (`%APPDATA%/beehook/profiles/`) beats the ones bundled with the tool. A shared repository with CI validation is deferred until a second contributor exists | Agent's separate-repo cadence is its best operational property, but sync channels, pinning, precedence, repo CI and a deprecation ladder are machinery you maintain instead of hooking games. The directory format is repo-shaped so this is a one-day change later. |
| D19 | **No per-game code runs in the target.** `agent/agent.js` is the only thing in the game process and it is driven entirely by declarative descriptors | Removes the one thing that could write target memory or call arbitrary native functions, which is what made trust tiering necessary in the first place. |
| D20 | The only per-game escape hatch is an optional **`decoder.py`** in the profile directory: host-side Python, for engines storing text as codes plus control codes rather than a codepage | Under D4 the imperative work engines need — SC3 controls, ruby, RLE, compound glyphs — is a walk over bytes the host already has. It belongs in Python, in your process, where a bug is a dropped line rather than a crashed game. Also means no profile author writes JavaScript. |
| D21 | **Two acquisition paths.** An external `ReadProcessMemory` reader for engines whose glyph state sits in hash-pinned arrays — no injection at all — and Frida `Interceptor.attach` hooks for capturing function arguments. The polling reader ships first; hooks arrive with H-code support, where they are load-bearing. | The two features have different requirements: coordinates from a known array need no agent, while H-codes are function hooks and cannot work without one. Splitting them means the first target produces real output with nothing injected, and a blocked or failed injection degrades the tool instead of breaking it. Cost: read consistency becomes a real problem — see the seqlock discussion in Part 9. |

## Document structure

`beehook.md` is written in parts, in this order:

| Part | Title |
|---|---|
| 0 | Scope, decisions, and invariants |
| 1 | Architecture and data flow |
| 2 | Profiles: target identity, hook descriptors, and H-codes |
| 3 | Profiles: where they live, and how one gets authored |
| 4 | The in-target agent (`agent/agent.js`) |
| 5 | Host: session, validation, decoding, and line assembly |
| 6 | Text coordinates: what is possible, and the three tiers |
| 7 | Audio: per-line voice capture |
| 8 | Egress contracts |
| 9 | Build order and milestones |
| 10 | Verification and tests |
| 11 | Pitfalls carried forward, and what is deliberately not built |

---

## Part 0 — Scope, decisions, and invariants

beehook is an OCRless text hooker for Windows PC visual novels. Every character it emits came from a real value in the game's own address space — a function argument, an engine string buffer, or an already-laid-out glyph array — never from a screenshot and never from a draw-call rasterization. Frida injects one plain-JavaScript agent — the only beehook code that ever runs inside the game, and driven entirely by declarative descriptors rather than per-game branches — which resolves addresses, installs `Interceptor.attach` hooks, and performs bounds-checked reads; a Python host owns target identity, decoding, line assembly, dedup, and egress. A committed line leaves as exactly one frame over an Agent-compatible WebSocket envelope — plus the clipboard when the host was started with `--clipboard` — carrying the status of its voice clip and, where the target's coordinate tier allows, per-glyph coordinates in the engine's logical space.

### What v1 does / does not do

| Area | v1 | What the omission buys |
| --- | --- | --- |
| Targets | Windows PC VNs, x86 and x64, attach or spawn | Emulators, Android, macOS, Linux out (D1): no INT3 traps, no `Process.setExceptionHandler`, no `GMutex`/`CModule`, no `X86Relocator` soft-step, no JIT block-registration hooks, no guest-register synthesis. The single largest simplification in the design — roughly the whole load-bearing half of Agent's `libLoader.js` and `libYuzu.js`. |
| Managed / browser runtimes | Out | Unity Mono+IL2CPP, Unreal, Ren'Py, RPG Maker MV/MZ, Electron out (D1): deletes a `libMono`-scale reflection layer (3,157 lines in Agent), the patch-`index.html`-on-disk plus `SetClipboardData` exfiltration trick, and PEP 393 string-layout archaeology. |
| Hooking primitive | `Interceptor.attach` only (D7) | Static native code is stable, so trampolines are safe. No hand-written stub, no flags/XMM save-restore bug class (the guide's #1 expensive mistake), no MinHook/Detours/PolyHook choice. Frida still hands us entry `sp` and named registers, so the H-code offset convention stays a documented host-side mapping rather than a frozen push order. |
| Injection and IPC | `frida-python`, attach or spawn (D2) | No DLL, no `CreateRemoteThread`/`LoadLibraryW`, no named pipes, no `PAGE_EXECUTE_READWRITE` shared section, no null DACLs, no 32-bit broker process and no "which build do I run" support question. One host binds both bitnesses. |
| Hook discovery | Profiles (D5) plus ad-hoc H-codes (D8) | No engine-fingerprint corpus (Textractor's `engine.cc` is 22,075 lines with installers commented out as crashing newer builds), no brute-force mass instrumentation, therefore no 100,000 live trampolines, no hand-rolled bad-pointer cache, no `PAGE_GUARD` re-arming. |
| Game support | Declarative TOML profiles as local data, resolved over a two-rank search path: `%APPDATA%/beehook/profiles/<id>/` wins, the profiles shipped inside the installed package are the fallback (D5). No repository, no sync, no release channel, no trust tier — with no per-game code running inside the game there is nothing left to gate (Part 3) | Agent carries 574 unvalidatable scripts inside the tool's own tree, each trusted unconditionally the moment it loads; beehook's coverage is data a human can read before running it, so installing a profile grants no code execution in the target. Deferring the separate repository — Agent's one genuine operational win, where game support ships on its own cadence and a new game is a pull request rather than a release — buys not building sync, release channels, pins, repo CI and a deprecation ladder before there is a second contributor to use any of it. It costs exactly two things, and both are real: no CI validation, so a malformed profile is caught at load time rather than in review; and no shared cadence, so today a new game is a directory under `%APPDATA%` rather than a pull request. The layout is repo-shaped on purpose so that trade is reversible without a format change. |
| Autodetection | None; a profile or an H-code names the hook | GDI/DirectWrite/Uniscribe export hooks remain expressible as ordinary descriptors, but there is no detection tier to rot. |
| Decoding | Host-side Python `codecs`, an optional profile charset table, and — where an engine stores codes rather than characters — an optional per-profile `decoder.py` running in the host process (D4) | Agent ships raw bytes plus an encoding label. Deletes iconv-lite, the `TextDecoder`/`TextEncoder` shim, six `NativePointer.prototype` readers, and charset-file loading from the in-target script. The imperative work real engines actually need — SC3-style control codes, ruby runs, RLE expansion, compound glyphs — is a walk over bytes the host already has, so it is Python beside the profile and never JavaScript inside the game. Simpler than either prior tool. |
| Line assembly | Host-side, three declarative TOML modes — `passthrough`, `debounce`, `accumulate` (D10) | Same semantics as Agent's mode strings without the `'200+ +'` grammar; no per-profile hand-rolled debouncer (`PC_HCode.js` grew one anyway); no throttle, no repetition collapse, and no re-read-and-compare revision path — `idle_ms` covers typewriter animation and late-arriving tails, and it is testable on a fake clock. |
| Coordinates | First-class output on three availability tiers — 0 none, 1 OS-text-API-derived, 2 engine post-layout glyph arrays (Part 6) — carried by the same `text` message, never a frame of its own, and emitted both in beehook's native shape and in a `gsm_overlay_coords_v1`-compatible shape (D13) | Coordinates have a real consumer in v1: GameSentenceMiner's overlay accepts the compatible shape and bypasses OCR entirely, so a supported game gets exact per-glyph boxes with no screen capture in the loop. What is still out is the overlay *renderer* and the logical→client→monitor-percentage draw pipeline — beehook produces the boxes, a consumer draws them. Priority follows from the first target: MAGES STEINS;GATE is a Tier 2 game, so coordinates are exercised by the first profile instead of waiting for the last milestone, and the tier that is hardest to get right is the one being built against from the start. |
| Audio | Per-process WASAPI loopback into an in-memory ring buffer, cut on commit, shipped inside the line's own frame as `{ url, status }` (D15) | No OBS dependency, no engine voice-asset extraction, no TTS, and no second frame when a clip lands late — a pending clip is resolved by polling `GET /clip/{seq}`. Five global knobs; a profile's `[audio]` block says `enabled` and nothing else, so gate thresholds and bitrates cannot drift per game. |
| Egress | One frame per committed line: Agent's WebSocket envelope, a two-route loopback HTTP server (`GET /status`, `GET /clip/{seq}`), and the clipboard behind `--clipboard` (D14) | No machine translation, no OCR endpoint, no extension-DLL ABI, no Qt/Electron UI, no `/lines` replay ring — the host scrollback is the only line history. GameSentenceMiner works unchanged; we do not inherit the unofficial-endpoint tier that is Agent's fastest-rotting component. |

### Design invariants

Rules that hold regardless of what code gets written. A change that breaks one of these is a redesign, not a patch.

1. **The agent never decodes text.** It sends raw bytes plus a declared encoding label through `send(json, arrayBuffer)`; Python decodes. No codec, charset table, or control-code walker lives in the target. (D4)
2. **Fail closed on identity.** The host hashes the executable and must resolve exactly one profile or refuse with a specific reason. Signatures must match exactly once in the live module. Fixed data RVAs are permitted only behind a hash pin. GSM's rule; Agent's absence of it is documented as producing "plausible garbage", which is worse than a crash because it looks like it works. (D6)
3. **Hook after layout, not at the string parse.** The parser fires before final positions exist; the layout stage sees completed glyph rectangles. Where geometry is declared, snapshot on the return of the layout call whose glyph range covers the final glyph.
4. **Coordinates stay in the engine's logical space end to end.** Scale is derived live per event; no stored coordinate width or height, and no provider field whose only legal value would be the one correct answer. A window move or resize with unchanged dialogue therefore emits nothing at all — the consumer re-derives screen positions from the current client rect, with no new event, no re-hook and no re-decode. Exactness is load-bearing downstream: the `gsm_overlay_coords_v1` bypass fires only when `schema`, `bypass_ocr`, `producer.kind`, `producer.version` and a non-empty `coordinate_space.source_width/height` all hold, so one wrong number silently demotes the consumer back to OCR. Acceptance requires two different client sizes, because at 1280x720 the scale is 1.0 and the bug is invisible. (D13)
5. **Never let geometry, audio, or encoding failure suppress text.** Each failure emits a diagnostic and the decoded line still commits. Named in the GSM doc as "the single biggest gap" in that implementation. (D12)
6. **Clamp everything that came out of the target.** Counts, byte lengths, glyph counts, coordinates, scales, string sizes — clamped in the agent before `send`, then re-validated field by field against explicit bounds host-side before use. Untrusted in both directions. (D16)
7. **Validate an address before reading it.** `Process.findRangeByAddress` on every resolved address, `try`/`catch` around every read. GSM's payload skips this and leans on the hash gate; that is the acknowledged gap.
8. **Suppress only consecutive duplicates, inside a bounded window.** No global seen-set — repeated identical dialogue is legitimate. The fingerprint is the decoded text of the stream and never its coordinates: two renders of the same line can carry different geometry, and geometry must not manufacture a second event. (D11)
9. **Store RVAs, never absolute addresses.** Stream identities, log lines, and serialized H-codes all render as `module+0xRVA`. Nothing survives a restart otherwise, and nothing that leaks a live address is portable. The same rule binds any future resolve cache — v1 has none, and re-running one bounded scan per hours-long session is cheaper than a cache that can be wrong (Part 11). (D9, D17)
10. **Stream identity is (hook id, call site)**, call site being the return address as `module+0xRVA` — never a bare return address, never masked low bits, and never a `split`/ctx2 value: `hcode.py` parses `:split[*deref]` because published codes carry it, then discards it with a log line and keeps the raw code so round-tripping stays a fixed point. Retrofitting stream identity later means changing the wire format and the UI at once.
11. **The base egress prefix never changes meaning.** `{process_path, id, sentence, type}` stays Agent-compatible. The only additional top-level compatibility key is `dict_from_ocr`, carrying `gsm_overlay_coords_v1` because GSM's existing generic WebSocket listener reads it there. Every non-compatibility beehook field stays in the additive `beehook` object. Consumers must ignore unknown keys. (D14)
12. **Profiles are data, and the agent is the only code in the target.** `agent/agent.js` is descriptor-driven — every address, offset, length mode and geometry entry arrives from the profile, and it carries no per-game branch — so no profile author writes JavaScript and nothing a profile supplies can write to target memory or call an arbitrary native function. A profile's single escape hatch is an optional `decoder.py`: Python in beehook's own process, called on bytes that have already arrived, which cannot bypass the D12 text-only fallback or the D16 re-validation because both sit outside it, and whose worst failure is a dropped line and a diagnostic rather than a dead game. Imperative work belongs where the bytes already are, not where the game is. (D4, D5)

### What each source document contributes, and what beehook refuses

| Source | Takes | Deliberately rejects |
| --- | --- | --- |
| `mages-ocrless-hook-analysis.md` (GSM) | Hash-pinned target selection; unique-match signature scan of the live module (the executable is packed, so on-disk disassembly yields garbage); hook-after-layout; per-event derivation of the logical coordinate space; the `gsm_overlay_coords_v1` adapter shape and its trust markers, so an existing overlay bypasses OCR with no changes on its side; host-side re-validation of every message field; a decoder that throws on an unknown code rather than emitting mojibake; the SC3 codes/controls/ruby walk itself, which becomes the first profile's `decoder.py`; `NOTICE.md` travelling with copied tables; the RE toolkit shape (probe / scan / disassemble / find-callers / trace-conversion) | No text-only fallback; the global `code:x:y` dedup fingerprint; reading fixed RVAs without range validation; a decoder and an engine literal hard-coded into the tool itself rather than living beside the one profile that needs them; first-visible-window-wins; geometry that stops at the overlay and never reaches line metadata; running backlog "correction" over exact engine text |
| `agent-text-hooker-architecture.md` | Frida attach + spawn with the QuickJS runtime; the strict host/agent split; one text-egress call; line assembly as a framework feature with separator and consecutive-dedup; H-code compatibility as a first-class feature; `module:$rva` stream identity with per-stream allow/block lists; persisting learned runtime facts outside the agent; the WebSocket envelope verbatim; and the operational argument for shipping game support on its own cadence — a new game as a pull request rather than a release — kept as the shape v1's local profile directory is built to grow into, deferred rather than rejected (Part 3) | `fs`-over-RPC plus a CommonJS loader in the agent (one `require` costs several blocking IPC round trips); blocking `recv(key).wait()` keyed on `Date.now()`; zero target validation; zero host-side validation of agent messages ("the agent is trusted"); the mode-string grammar; iconv-lite inside the agent; the entire INT3/`GMutex`/relocation stack (dead under D1); MT engines on unofficial endpoints; script-defined UI over `loadHtml`; and unconditional trust in per-game code — 574 scripts in the tool's own tree, each handed the game's address space the moment it loads. beehook rejects that by deleting the category rather than by gating it: no per-game script runs in the target at all, so there is nothing to tier, and the only per-game imperative code anywhere is a host-side `decoder.py` |
| `textractor-architecture.md` | The hook descriptor as data, not code; the AGTH `/H`…`/R` grammar including the register-offset skew and trailing-suffix stripping; module-relative address generation so saved hooks survive ASLR; call-site-derived stream identity; per-hook encoding; DBCS lead-byte pairing for per-glyph legacy-codepage hooks; a user-visible flush delay; bounded scrollback | `LoadLibrary`/`CreateRemoteThread` injection; hand-written trampoline byte arrays; executable shared memory (a W^X violation that trips mitigations and AV); null DACLs on every IPC object; untagged text frames identified by not matching enum values 0–3; the 200-installer engine corpus; brute-force hook search; the extension-DLL ABI; one host per bitness; repetition collapse (`max_chars` already bounds the runaway it targeted); and `/R` polling in v1 — `hcode.py` recognises `/R{S,Q,V,M}` and refuses it with `polling not implemented in v1` rather than mis-parsing it, and it returns alongside safe known-text search, the feature that needs it |
| `building-a-text-hooker.md` | Its "mistakes that are expensive to fix later" list, promoted verbatim into the invariants above (clamp target-supplied lengths, per-hook encoding, document the stack-base convention, bound the scrollback); the test plan (synthetic target, hook-code round-trip tests, encoding fixtures with DBCS pairs split across two pushes, a deliberately-wrong descriptor as a fault-injection case — specified in Part 10); safe-search-first ethos; tag every frame; restrict the IPC surface | "Runtime hooks first" — correct advice for a general tool, out of scope under D1; Tier-4 brute force; MinHook/Detours/PolyHook (Frida supersedes the whole layer); a built-in DirectWrite/Direct2D detection tier; and "never skip the context/split value", which is advice for a tool that keys streams on it — under D1 the split value buys nothing that (hook id, call site) does not already give, so it is parsed, logged and dropped |

### Legal and operational position

Textractor is GPL-3.0 and Agent's script corpus is GPL; Agent's GUI ships as an unlicensed binary. Reading either to learn a technique is fine, and copying from either is not: beehook is implemented from the descriptions in `docs/`, not from upstream source. No trampoline byte array, no `HookParam` struct layout, no `engine.cc` signature, and no `libLoader.js` code is transcribed. The AGTH hook-code grammar is a de facto community standard, and the Win32 API surface and Frida are not either project's to license, so H-code compatibility carries no obligation. Charset tables — and any decoder walk that indexes into them — are the real contamination risk in the other direction: sc3tools and its relatives are permissively licensed but require their notice to travel with any copy, so a profile's `charset.txt` and its `decoder.py` may only exist alongside a `NOTICE.md` naming the source and license. That is a rule on the profile format itself rather than on a review process nobody is running yet (Part 3), and beehook ships no table and no decoder it cannot attribute. Operationally, attaching Frida and writing trampolines into a running process is precisely what anti-cheat and anti-tamper systems are built to detect and ban for; protected and multiplayer titles are therefore out by construction rather than by policy, and beehook will not ship an anti-debug patch site of the kind `libFlash.js` carries — that is the line this class of tool sits on, and crossing it changes what the tool is.

---

## Part 1 — Architecture and data flow

### Components

```text
┌─ TARGET PROCESS ─── everything here is UNTRUSTED OUTPUT ─────────────────┐
│                                                                          │
│  game thread ──► Interceptor.attach trampoline ──► agent/agent.js        │
│  game thread ──► Interceptor.attach trampoline ──►   (QuickJS, 1 file)   │
│                                                     resolve · read ·     │
│                                                     clamp · send()       │
└──────────────────────────────┬───────────────────────────────────────────┘
   frida message channel:      │      rpc.exports: install / remove / status
   ready · text(+bytes) · diag │      (one send per event, geom inside text)
════════════════ TRUST BOUNDARY — host re-validates every field ═══════════
┌─ HOST PROCESS  beehook (Python 3.11+, frida-python) ─────────────────────┐
│  cli.py ─► session.py ─► profile.py · hookspec.py · hcode.py             │
│                         └─ ranks: user ▸ synced ▸ bundled  (Part 3)      │
│  session.py ═[event_q]═► decode.py ─► assemble.py ─► egress.py           │
│                                          ▲              │                │
│                           geometry.py ───┤              │                │
│                          audio/ring.py ──┘              │                │
│                               ▲ [ring buffer]           │                │
└───────────────────────────────┼─────────────────────────┼────────────────┘
        raw PCM on stdout       │                         │
┌───────────────────────────────┴──────┐   ┌──────────────▼────────────────┐
│ native/beehook-audio.exe (C++)       │   │ CONSUMERS                     │
│ WASAPI process-tree loopback         │   │ ws:// envelope (GSM, pages)   │
│ ActivateAudioInterfaceAsync          │   │ clipboard (--clipboard)       │
└──────────────────────────────────────┘   │ GET /clip/{seq} · /status     │
                                           └───────────────────────────────┘
```

| Component | Path | Single job |
|---|---|---|
| In-target agent | `src/beehook/agent/agent.js` | Resolve addresses, attach, bounds-checked reads, ship raw bytes. Nothing else. |
| CLI | `src/beehook/cli.py` | Parse `attach`/`hook`/`profiles`/`doctor`, wire objects, exit codes. |
| Session | `src/beehook/session.py` | Frida lifecycle: select target, spawn/attach, load script, readiness, `install`, detach. |
| Profile loader | `src/beehook/profile.py` | `tomllib` load, schema validation, hash-based exactly-one selection. |
| Profile ranks | `%APPDATA%/beehook/profiles/` ▸ bundled `profiles/` | Selection search order: your own profiles beat the bundled ones, first rank that matches wins, and the winning rank, its absolute path, and the loaded `profile.toml`'s SHA-256 go into the log header and `GET /status`. Part 3 owns the directory format and authoring. |
| Hook descriptor | `src/beehook/hookspec.py` | The internal descriptor type + its bounds validator. |
| H-code codec | `src/beehook/hcode.py` | `/H…` ⇄ hookspec, both directions; recognises `/R…` and refuses it. |
| Decoder | `src/beehook/decode.py` | Raw bytes → `str`: stdlib codecs, charset tables, and dispatch to a profile's optional `decoder.py`. |
| Assembler | `src/beehook/assemble.py` | Per-stream mode state machine, consecutive dedup, commit. |
| Geometry core | `src/beehook/geometry.py` | Agent/reader measurement → validated engine-logical native model: union bounds, line grouping, engine-indexed glyph text. |
| GSM adapter | `src/beehook/gsm_compat.py` | The only module owning exact `gsm_text_geometry_v1` / `gsm_overlay_coords_v1` casing, clockwise rectangles, trust markers, and golden serialization. |
| Egress | `src/beehook/egress.py` | WebSocket broadcast, opt-in clipboard write, and the two HTTP routes on `127.0.0.1`. |
| Audio ring | `src/beehook/audio/ring.py` | Fixed preallocated PCM ring + write cursor. |
| Audio capture | `src/beehook/audio/capture.py` | Spawn the helper, read stdout, feed the ring. |
| Audio trim/encode | `src/beehook/audio/trim.py`, `encode.py` | Silence trim; container/codec encode. |
| Loopback helper | `native/beehook-audio/` | Per-process loopback → raw PCM on stdout. |
| Bundled profiles | `profiles/<id>/` | Data: `profile.toml`, optional `decoder.py`, `charset.txt`, `NOTICE.md`. |

### End-to-end flow

```text
beehook attach --pid 4180                             (or --exe, or --spawn)
  -> resolve exe path + arch, SHA-256 the whole file            [session.py]
  -> select EXACTLY ONE profile by (exe name, arch, hash), searching
     user-authored ▸ bundled, stopping at the first rank that matches,
     else refuse with the specific reason
                                          *** FAIL-CLOSED GATE *** [profile.py]
     (--hcode '/HS8@6E300:x.bin' skips this: hcode.py -> hookspec, no profile)
  -> log the winning rank + synced-cache revision; same fields in /status
  -> validate every hookspec field against bounds              [hookspec.py]
  -> frida attach(pid) | spawn(path); create_script(agent.js, runtime="qjs")
  -> connect on_message and on_detached BEFORE script.load()
  -> script.load() -- agent installs NOTHING yet
  -> await `ready` (module base/size/arch, pid) within 5 s
                                       *** READINESS HANDSHAKE *** (GSM's 5 s)
  -> rpc.install(hookspecs) -> per-spec {status, rva}; any `ambiguous`
     or `not_found` fails that hook loudly, never silently
  ... game thread enters a hooked call ...
  -> agent: validate address range, clamp length, read bytes, fill `geom` if
     this hook declares it, then ONE send(json, arrayBuffer)      [agent.js]
  -> host: re-validate every field against explicit bounds     [session.py]
  -> event_q -> decode bytes with declared encoding / charset table [decode.py]
     (decode failure -> diagnostic + replacement chars, line still lives)
  -> route to stream (hook id, "Game.exe+0x4970d"); apply the capture filter
  -> mode state machine; consecutive-dedup inside the window   [assemble.py]
  -> transform `geom` to logical space, group glyphs into lines [geometry.py]
  -> COMMIT: emit EXACTLY ONE frame -- {process_path, id, sentence,
     type:"copyText", dict_from_ocr?} + beehook{seq, hook, site, ts, audio, geometry},
     plus a clipboard write when --clipboard is set              [egress.py]
     beehook.audio = {url, status: "ready"|"pending"|"none", …}; the window
     [t_start - head_pad_ms, t_commit + tail_pad_ms] is cut from the ring,
     trimmed and encoded off-loop, so text never waits for audio
                                          [audio/ring.py, trim.py, encode.py]
  -> consumer reads the envelope, then GET /clip/{seq} when it wants the
     bytes -- 200 ready, 202 pending, 404 otherwise
```

Audio is fetched, not inlined, so a 200 KB clip never bloats an envelope that legacy consumers must still parse; `beehook.audio` carries only a URL, a `status`, and a duration. A clip that is still encoding ships as `status:"pending"` and resolves by polling `GET /clip/{seq}`, never by a second frame — one committed line is one frame forever, because a consumer that has already forwarded the line has nowhere to put an amendment.

### Agent ↔ host protocol

Agent → host, exactly three message types — `ready`, `text`, `diag` — and at most one `send` per hooked event. Frida's `send(json, arrayBuffer)` carries text bytes; geometry rides *inside* the `text` message as a `geom` object, never as a frame of its own. WHY: a separate geometry message needs a correlation key and can arrive late, be dropped, or outlive its line, which is exactly the failure D12 forbids; folded in, a geometry read that throws simply omits `geom` and adds a `diag`, and the line still commits. For the same reason `geom` carries no sequence number, timestamp, or hook id — those belong to the parent message.

```jsonc
{"v":1,"t":"ready","pid":4180,"arch":"ia32",
 "module":{"name":"Game.exe","base":"0x8f0000","size":22282240}}

{"v":1,"t":"text","seq":41,"hook":"dialogue","site":"Game.exe+0x4970d",
 "tid":4180,"at":1755100000123,"enc":"cp932","len":54,
 "geom":{                                         // optional, profile-declared
   "space":{"kind":"scaled-window-client","cw":1920,"ch":1080,"sx":1.5,"sy":1.5},
   "glyphs":[{"i":0,"code":354,"x":161,"y":522,"w":32,"h":32}]}}
// + arrayBuffer: `len` raw bytes, exactly as they sit in target memory
// geometry.py derives bounds and lines[] from these glyphs -- see Part 6

{"v":1,"t":"diag","level":"warn","hook":"dialogue","code":"range_check_failed",
 "site":"Game.exe+0x4970d","msg":"..."}           // msg clamped to 2000 chars
```

`enc` is a label only — `cp932`, `utf-16-le`, `utf-8`, or `codes-u16le` for engine-private code arrays, which `decode.py` resolves through the profile's charset table. The agent never sees the table. `space.kind` stays a raw *measurement* (client size + live scale floats); the host derives the logical width/height, so a fixed-resolution claim is structurally impossible (GSM's rule; storing a coordinate width/height is what the manifest schema there forbids).

Host → agent, `rpc.exports` only — three calls:

| Export | Args | Returns |
|---|---|---|
| `install` | `[hookspec, …]` (already host-validated) | `[{id, status: "installed"\|"not_found"\|"ambiguous"\|"out_of_range", rva}]` |
| `remove` | `id` | `true` if detached |
| `status` | — | `{module, hooks:[{id, rva, hits, drops, errors}], sites:{"Game.exe+0x…": n}}` |

`dispose` is Frida's own unload hook, where the agent calls `Interceptor.detachAll()` — so detach cannot leave trampolines behind (Agent chains `rpc.exports.dispose` the same way).

WHY `rpc.exports` instead of Agent's `send`/`recv(key).wait()` correlation-key pattern: (1) no deadlock risk in the *target* — Agent's blocking form parks the agent's JS thread until the host answers, so a host bug wedges the game; here the awaiting side is Python, which can time out and detach. (2) No `Date.now()` correlation keys, which Agent's own docs flag as a collision hazard for calls issued in the same millisecond. (3) No fs-over-RPC: one file means zero `require()`s, where Agent pays several blocking round trips per module resolution (`_statPath` × N). The whole host→agent surface is 3 calls against Agent's 20-command `cmd` table, because everything else Agent asks the host for — files, prompts, storage, clipboard, HTML, translation — beehook's host already owns without being asked.

### Why this shape

Acquisition must be in the target's address space: the dialogue string and its glyph rectangles exist as plain memory only for the duration of one engine call, and reading them needs `Interceptor`, `Memory`, and the module's live base. Delivery must not be: a WebSocket server, an HTTP server, the clipboard, and a codec inside QuickJS means reimplementing HTTP and TLS in a sandbox that has neither (Agent's doc states exactly this, and puts its own sockets host-side).

One plain JS file beats a bundle plus a module loader because the agent has one job. Agent needs CommonJS to share 574 script files; beehook's per-game variation lives in `profile.toml` on the host, so a loader would buy only the round trips and the ~300 KB parse it costs (Agent ships precompiled QuickJS bytecode to hide that cost — we avoid the cost instead).

Decoding host-side is correct because Python's stdlib already has `cp932`, `utf-16-le`, `utf-8`, and the rest: no vendored iconv-lite, no `TextDecoder` shim, no per-encoding `NativePointer.prototype.read*String` family, no charset file read from inside the agent. It also moves the riskiest arithmetic — a bogus length from a wrong hook — from the game's render path, where it is an access violation, to the host, where it is a `ValueError` and a diagnostic.

### Threading and concurrency

| Thread | Code | May | Must not |
|---|---|---|---|
| Arbitrary game thread, inside the hooked call | `agent.js` `onEnter`/`onLeave` | `Process.findRangeByAddress`, clamped reads into one preallocated-size array, exactly one `send()` per event, per-thread pending state keyed by `this.threadId` | Block or wait on the host, grow persistent state unboundedly, touch windows/Win32 UI, let an exception escape its `try/catch`, or emit without the capture filter having passed |
| Frida callback thread (Python) | `session.py.on_message` | Bounds-validate, then `loop.call_soon_threadsafe(event_q.put_nowait, ev)` | Decode, do I/O, hold a lock the event loop also takes, or touch assembler state directly |
| asyncio loop (single) | `decode`, `assemble`, `geometry`, `egress`, timers, WS + the two HTTP routes | All line assembly, dedup, commit, broadcast — one owner, so no locks around stream state | Run silence trim or encode inline (`run_in_executor`), or await anything unbounded on the commit path |
| Audio reader thread | `audio/capture.py` | Blocking `read()` from helper stdout, copy into the ring, advance the cursor | Allocate per read, parse anything, or call into the event loop except via `call_soon_threadsafe` |
| Helper process | `beehook-audio.exe` | Write raw PCM to stdout | Everything else — it has no protocol to get wrong |

`event_q` (`asyncio.Queue`) is the only object crossing the Frida callback thread into the loop; the ring buffer is the only object crossing the audio thread into it, read under a lock held just long enough to copy a `memoryview` slice. Two crossings, two primitives, no shared mutable state anywhere else. (Exact `frida-python` accessor names for sync RPC and script creation — `script.exports_sync` vs `script.exports` — must be pinned against the installed version.)

Per-thread pending state in the agent is bounded and expired on a short deadline, cleared on detach, and superseded when a newer event arrives on the same thread — GSM's memory-safety rule, and the reason a missed `onLeave` cannot leak.

---

## Part 2 — Profiles: target identity, hook descriptors, and H-codes

### Profile directory

One directory per game under `<search-path-rank>/profiles/<profile-id>/`. Nothing outside it is read. Profiles are local, and there are two ranks: `%APPDATA%/beehook/profiles/<id>/`, which is yours and always wins, and `profiles/<id>/` inside the installed package, which ships with the tool. Precedence, and how a loaded profile's rank and `profile.toml` hash get reported, are Part 3; this part specifies the contents of one directory.

| File | Required | Purpose |
|---|---|---|
| `profile.toml` | yes | Target identity + hash pin + hook descriptors + encoding + capture filter + optional geometry/audio. The whole profile is data. |
| `decoder.py` | no | Host-side Python for engines whose text needs a stateful walk rather than a table — SC3-style control codes, ruby runs, compound glyphs. Selected by `encoding = "decoder:decoder.py"`; runs in the host process, never in the target. |
| `charset.txt` | no | `XXXX=text` table in the classic ROM-hacking format (Agent's `libHelperEncoding` layout, incl. `[AAAA-BBBB]=` ranges). Loaded **host-side** by `decode.py` — the agent never sees it (D4). |
| `NOTICE.md` | when copied | Attribution travels with the table. sc3tools/PersonaEditor-derived charsets carry licence obligations. |

Resource paths are resolved against the profile directory only: relative, no `..`, no absolute (GSM's path-containment rule in `support.ts`).

### `profile.toml`, annotated

Illustrative KiriKiriZ-shaped target; every field is shown, and every value here is a placeholder that a real profile must derive from a live session.

```toml
schema  = 1                      # profile schema version; load iff schema ≤ this build's max (Part 3)
id      = "pc-kirikiriz-example" # must equal the directory name; the log / UI / selection key
engine  = "kirikiriz"            # advisory grouping only; nothing dispatches on it

[meta]                           # provenance and audit trail; field semantics and rules: Part 3
name         = "Example Title (Steam)"
game_version = ["1.07 (Steam build 9921331)"] # a LIST: the GAME build(s) this profile supports,
                                              # never beehook's version. Pairs with known_sha256.
                                              # (The one inside [[meta.verified_on]] is singular —
                                              #  one test session ran against one build.)
author       = "handle"
contributors = ["handle2"]
description  = "Main dialogue + name plate; backlog deliberately not hooked."
known_issues = ["Choice prompts arrive as one line, choices concatenated."]
credits      = ["charset table adapted from sc3tools, see NOTICE.md"]
status       = "verified"        # provenance, not a trust rank: has anyone actually run this?
                                 # "verified" | "unverified" | "deprecated" (Part 3)
[[meta.verified_on]]             # repeatable; one entry per build somebody actually ran
game_version = "1.07 (Steam build 9921331)"
sha256       = "9f2c…a1"
date         = "2026-03-04"
by           = "handle"

[target]
arch             = "ia32"               # "ia32" | "x64"; must equal Frida's Process.arch
module           = "Game.exe"           # main module; identity + default module for hooks
executable_names = ["Game.exe"]         # case-insensitive match against the resolved exe name
known_sha256     = [                    # optional; REQUIRED to use any fixed rva below (D6)
  "9f2c…64 lowercase hex chars…a1",
]
# WHY a list: storefront patches ship new bytes with identical behaviour; one profile,
# several pinned builds. Empty/absent = profile is only eligible when no hash was computed.

[defaults]                              # per-hook fields inherit these; hooks may override
encoding  = "utf-16-le"                 # label only; decode.py resolves a Python codec name,
                                        # "table:<file>", or "decoder:<file>" (D4)
max_bytes = 4096                        # hard clamp on every read, agent-side and host-side

# ── hook 1: the dialogue renderer, found by signature ─────────────────────────
[[hook]]
id      = "dialogue"                    # unique within the profile; part of stream identity (D9)
enabled = true
resolve = { mode = "signature", module = "textrender.dll",
            pattern = "55 8b ec 83 ec ?? 8b 75 08 85 f6 74 ?? 8b 4d 0c",
            entry_delta = 0 }           # must match EXACTLY once in the live module or refuse (D6)
# Signature over rva WHY: ASLR-safe, and survives a repack where a fixed rva would not.

data_offset = -0x14                     # signed; negative = register (AGTH convention), see below
deref       = [0x0c]                    # deref chain applied in order after the initial read; [] = none
padding     = 0                         # bytes to skip past a string-object header; see field table
length      = { mode = "strlen" }       # "strlen" | "arg" | "single_char" | "fixed"
null_terminators = 2                    # consecutive NUL bytes that terminate (UTF-16 needs 2)
encoding    = "utf-16-le"
big_endian  = false                     # byte-swap a 2-byte character (H-code letter `A`)

[hook.filter]                           # capture filter; all conditions must pass
mode_arg  = -1                          # arg index carrying an engine pass discriminator; -1 = none
accepted  = []                          # accepted mode_arg values; empty = accept all
min_chars = 1                           # host-side, post-decode, applied AFTER whitespace stripping,
                                        # so blank and whitespace-only lines fall out here

[hook.assembly]                         # D10 — readable spelling of Agent's mode strings
mode       = "accumulate"               # "passthrough" | "debounce" | "accumulate"
idle_ms    = 200                        # burst window; the de facto sentence boundary
separator  = "\n"                       # "" for per-glyph hooks
dedupe_consecutive = true               # consecutive only, bounded window — never a global set (D11)
reverse    = false                      # true = unshift, for engines emitting lines bottom-up
max_chars  = 3000                       # force a commit before this many characters accumulate

[hook.call_sites]                       # D9; call site = return address as module+0xRVA
policy = "allow"                        # "any" | "allow" | "block"
list   = ["textrender.dll+0x1a4c0"]     # the dialogue stream; the name-plate caller is excluded

# ── hook 2: per-glyph GDI fallback, found by export + offset ──────────────────
[[hook]]
id      = "gdi_glyphs"
enabled = false                         # opt-in; noisy by construction
resolve = { mode = "export", module = "gdi32.dll", export = "GetGlyphOutlineA", offset = 0 }
data_offset = 0x08                      # arg2 on x86 = the character code
length      = { mode = "single_char" }  # 1–2 bytes; DBCS lead-byte pairing happens in decode.py
encoding    = "cp932"
[hook.assembly]
mode      = "accumulate"
idle_ms   = 250
separator = ""
dedupe_consecutive = false

# ── hook 3: name plate at a hash-pinned rva ──────────────────────────────────
[[hook]]
id      = "speaker"
resolve = { mode = "rva", module = "Game.exe", rva = "0x1a2b40" }  # legal ONLY with known_sha256
data_offset = 0x04
length      = { mode = "arg", offset = 0x08 }   # length is itself an argument; doubled for UTF-16
[hook.assembly]
mode = "passthrough"

# ── optional capability: geometry (D13) ──────────────────────────────────────
[geometry]                              # tiers, transform chain, and every other field: Part 6
enabled = false

# ── optional capability: audio (D15) ─────────────────────────────────────────
[audio]                                 # the ONLY per-profile audio field; the five global
enabled = true                          # knobs are host configuration (Part 7)
```

Two schema-level prohibitions bind the `[geometry]` block whatever tier a profile targets, and they are stated here because they are properties of the *schema*, not of the geometry pipeline: there is no field for a stored coordinate width/height and no field naming a fixed-resolution provider (the canvas is derived live, per event), and any RVA inside the block is legal only behind a `known_sha256` pin, exactly as elsewhere. Part 6 owns the rest.

### Manifest validation (`profile.py`)

Modelled on GSM's `gsm_engine_hook_manifest_v1` gate: validate the whole file before anything is resolved, and refuse with a specific reason rather than degrading.

| Field | Type / rule | Violation means |
|---|---|---|
| `schema` | integer ≥ 1; loaded iff `schema ≤ SCHEMA_MAX` for this build, else refused naming both numbers | A profile written against a newer schema must not be half-understood. |
| `id` | non-empty, `[a-z0-9._-]+`, equals directory name | Ambiguous logs, and an ambiguous identity across the two search-path ranks (Part 3). |
| `meta.name`, `engine` | non-empty strings; rest of `[meta]` per Part 3 | Cosmetic; still required so profiles are identifiable in `beehook profiles`. |
| `target.arch` | `"ia32"` \| `"x64"`, must equal `Process.arch` | Wrong-arch profile selected → every offset is wrong. |
| `target.module`, `executable_names` | non-empty; names matched case-insensitively | Selection cannot run. |
| `target.known_sha256` | optional list of `/^[0-9a-f]{64}$/i`, lower-cased on load | A malformed entry silently never matches, i.e. a profile that can never load. |
| `resolve.mode` | `"signature"` \| `"rva"` \| `"export"` | — |
| `resolve.pattern` | Frida match pattern; must match exactly once in the live module | Zero matches → refuse; several matches → refuse. Uniqueness is an invariant, not a tunable: a field that relaxed it would license a guess (D6). |
| `resolve.entry_delta` | signed int, `-0x400..0x400`, `signature` mode only; attach address is `match + entry_delta`, which must stay inside the matched module's range | A signature that lands mid-function attaches to a frame that does not exist yet, and reads plausible garbage from it. |
| `resolve.rva` | `/^0x[0-9a-f]+$/i`, **only if `known_sha256` is non-empty** | A fixed rva on an unpinned build reads arbitrary memory (GSM's rule, and its acknowledged residual risk). |
| `resolve.export` | non-empty; resolved via `Module.getExportByName` | Missing export = clean per-hook failure, not a session failure. |
| `data_offset` | signed int, \|value\| ≤ 0x1000 | Out-of-frame reads. |
| `deref` | list of ints, length ≤ 4, each ≤ 0x10000 | Unbounded pointer chasing in the render path. |
| `padding` | int `0..4096` | — |
| `length.mode` | enum; `arg` requires `offset`; `fixed` requires `bytes` | Under-specified length → strlen over a non-string. |
| `null_terminators` | int `1..4` | — |
| `encoding` | a Python codec name, or `"table:<file>"`, or `"table:<file>|<codec>"`, or `"decoder:<file>"` | Unresolvable label → refuse at load, not at first line (D12 covers runtime decode failure, not typos). |
| `max_bytes` | int `1..65536` | Missing clamp; the length came from another process's memory (D16). |
| `filter.min_chars` | int `0..1000`, counted after stripping | — |
| `assembly.mode` | `"passthrough"` \| `"debounce"` \| `"accumulate"`; `idle_ms` `1..10000`; `separator` ≤ 8 chars; `max_chars` `1..100000` | — |
| `call_sites.policy` | `"any"`\|`"allow"`\|`"block"`; each entry `module+0xRVA`, ≤ 64 chars | Absolute addresses here would not survive a restart. |
| `[geometry]` | `enabled` bool; remaining fields validated per Part 6; every RVA in the block requires `known_sha256` | Same failure as an unpinned code rva, on hotter data. |
| `[audio]` | `enabled` bool, and nothing else | A per-profile duplicate of a host-global knob is a second source of truth for the same number (Part 7). |
| resource paths | relative, no `..`, no absolute, must exist inside the profile dir | Path traversal; a profile that reads outside its own directory. |

Deliberate prohibitions, each with the failure it prevents:

| Prohibited | Why |
|---|---|
| Per-game code running inside the target | `agent/agent.js` is the only code in the game's address space, and it is the same file for every profile — descriptor-driven, never per-game. Script in the target is the one thing that could write target memory or call arbitrary native functions, and its bugs are the game's crashes rather than a dropped line. The imperative work engines actually need — control-code walks, ruby runs, RLE expansion, compound glyphs — is a walk over bytes the host already has, so it belongs in `decoder.py`, host-side (D4). |
| Absolute addresses anywhere | Dead after the next launch; ASLR makes them a silent wrong-read rather than an error. |
| Any fixed rva without `known_sha256` | Reading a build-specific address on an unknown build produces "plausible garbage" — worse than a crash because it looks like it works. |
| A second, data-derived stream discriminator (`split` / ctx2) | Stream identity is (hook id, call site) and nothing else (D9). A pointer read out of the frame as an identity key changes value across saves, reloads and re-renders, so one stream silently forks mid-scene and the UI grows tabs nobody asked for. |
| An automatic prologue scan for a mid-function signature match | Backwards `CC CC` padding walks and per-architecture prologue byte tables guess the entry; a signed `entry_delta` a human verified states it. An unverified mid-function match is a refused hook, not a searched one. |
| An arbitrary user regex on the per-line path | No complexity bound on a filter that runs for every committed line, in a process that must never stall the render thread. `min_chars` after stripping covers the only case v1 has: blank lines. |
| A per-hook or per-profile clipboard flag | Clipboard egress is a host runtime choice (`--clipboard`, off by default, Part 8). A profile that forces writes to the user's clipboard surprises every consumer of that profile. |
| `coordinate_width` / `coordinate_height` | The logical canvas must be derived live per event. Storing it is exactly GSM's "biggest trap": at 1280x720 the scale is 1.0 and the bug is invisible (D13, Part 6). |
| A fixed-resolution coordinate provider | The same failure expressed as a schema option instead of a stored constant. |
| PIDs, window handles, absolute file paths | Not properties of a build; not portable between sessions or machines. |

### The internal hook descriptor (`hookspec.py`)

Textractor's `HookParam` reimplemented from its description (not its source — GPL, see `building-a-text-hooker.md`), minus the four raw function pointers, which have no textual representation and no place in a data-driven profile.

```python
Resolve      = Literal["signature", "rva", "export"]
LengthMode   = Literal["strlen", "arg", "single_char", "fixed"]
AssemblyMode = Literal["passthrough", "debounce", "accumulate"]
CallSitePolicy = Literal["any", "allow", "block"]

@dataclass(frozen=True, slots=True)
class Assembly:
    mode: AssemblyMode = "passthrough"
    idle_ms: int = 200
    separator: str = "\n"
    dedupe_consecutive: bool = True
    reverse: bool = False
    max_chars: int = 3000

@dataclass(frozen=True, slots=True)
class HookSpec:
    hook_id: str
    # address resolution — exactly one mode's fields are populated
    resolve: Resolve
    module: str
    pattern: str | None = None          # signature; must match exactly once
    entry_delta: int = 0                # signed, human-verified correction to the match address
    rva: int | None = None              # requires a hash pin
    export: str | None = None
    export_offset: int = 0
    # where the string is, relative to the captured frame
    data_offset: int = 0                # signed; negative = register (see frame mapping)
    deref: tuple[int, ...] = ()         # applied in order to the value read at data_offset
    padding: int = 0                    # skip a string-object header
    # how long it is
    length_mode: LengthMode = "strlen"
    length_arg_offset: int | None = None
    fixed_bytes: int | None = None
    null_terminators: int = 1
    max_bytes: int = 4096
    # how to interpret it — LABEL ONLY; the agent never decodes (D4)
    encoding: str = "cp932"
    single_char: bool = False
    big_endian: bool = False
    hex_dump: bool = False
    # stream identity and policy
    no_context: bool = False            # force call_site = "" ; merge all call sites
    call_site_policy: CallSitePolicy = "any"
    call_sites: tuple[str, ...] = ()
    # host-side behaviour
    filter_mode_arg: int = -1
    filter_accepted: tuple[int, ...] = ()
    min_chars: int = 1
    assembly: Assembly = field(default_factory=Assembly)
    # provenance
    source: Literal["profile", "hcode", "discovery"] = "profile"
    origin: str = ""                    # profile id, or the literal H-code text as typed
```

Load-bearing fields, and what goes wrong without them:

| Field | Note |
|---|---|
| `data_offset` | One signed field spans two address spaces: positive = argument/stack slot, negative = register. This is the field whose convention becomes part of the H-code format and can never change (mistake #2 in `building-a-text-hooker.md`). |
| `entry_delta` | A signature chosen for uniqueness often matches in the middle of the function, not at its entry; the hook must attach at the entry or the frame it reads is not yet built. The delta is signed, bounds-checked, and declared by whoever verified the match in a disassembler — there is no scan, no padding walk, no prologue byte table, because a heuristic that guesses the entry produces a hook that fires on the wrong frame and still looks like it works. |
| `deref` | Textractor has a single `index` (`DATA_INDIRECT`); a tuple generalizes it at no cost. H-codes fill at most one element (`*`), profiles may fill more. |
| `padding` | Skips a string-object header. Textractor's `padding` is 23 or 11 for two `v8::String` layouts, 12/20 for precompiled Unity x86/x64, 8/16 for `MonoString`. **Leaving this out is the documented mistake**: without it every headered string type needs bespoke code. Kept even though managed runtimes are out of scope in v1 — engine string types (length-prefixed `TJS`/`FString`-alikes) need it too. |
| `length_mode` | Four-way priority, same as Textractor's `GetLength`: explicit `arg` beats `strlen`; `single_char` is what makes per-glyph GDI hooks work at all; `fixed` covers fixed-width buffers. `arg` value `-1` at runtime falls through to `strlen`. |
| `null_terminators` | UTF-16 needs 2; some engines pad with 3–4. A plain `strlen` on UTF-16 stops at the first ASCII character. |
| `encoding` | A label the host resolves, never a codec object: a Python codec name, `table:<file>`, `table:<file>|<codec>`, or `decoder:<file>` to hand the payload to the profile's `decoder.py`. Putting the imperative case behind the same field is what keeps engine-specific walks out of `agent.js` entirely (D4). |
| `single_char` + `encoding` | The agent ships 1–2 raw bytes; `decode.py` does DBCS lead-byte pairing with `cp932` semantics. Doing this in the agent would require a charset in the agent (D4). |
| `no_context` / `call_site_*` | Without a call-site discriminator, dialogue, name plate, and backlog interleave into one stream, and retrofitting identity changes wire format and UI at once (mistake #6). |
| `assembly` | Framework-level, so 300 profiles do not each hand-roll a debouncer — the failure Agent's `PC_HCode.js` hit when it re-implemented one anyway. |
| `source` / `origin` | Lets `beehook hook '/HS8@6E300:foo.bin' --save-profile` serialize an ad-hoc code back to a `profile.toml`, and preserves the code text verbatim for round-tripping. |

One descriptor, three producers: `profile.py` builds it from TOML; `hcode.py` builds it from an AGTH/Textractor code string; a later discovery pass builds it from search results. Everything downstream — agent installation, `assemble.py`, `egress.py` — sees only `HookSpec`, so a new producer costs nothing.

### Capturing the frame under `Interceptor.attach`

Frida hands `onEnter` an `args` array and `this.context`; unlike Textractor there is **no `pushad` stub**, so registers come from `this.context` directly and the "stack base" is `this.context.sp` at entry.

| `data_offset` | x86 accessor | x64 accessor |
|---|---|---|
| `0` | `ctx.sp` → return address = call site (feeds D9 stream identity) | same |
| `+4n`, n ≥ 1 | `ctx.sp.add(4n)` ≡ `args[n-1]` for cdecl/stdcall | — |
| `+8n`, n ≥ 1 | — | `ctx.sp.add(8n)`; args 1–4 live in `rcx/rdx/r8/r9`, so Textractor publishes `+0x08` as its `s_arg5` slot |
| negative | register table index `(-(off+4)/4)-1` over `[eax,ecx,edx,ebx,esp,ebp,esi,edi]` | `(-(off+8)/8)-1` over the 16 `r*` registers in ModRM order |

The negative-offset formulas are Agent's `getRegName` inversion of the AGTH stack-frame convention, which is the right reference here precisely because Agent also hooks with Frida and also has no stub. Textractor's `if (offset < 0) offset -= 4;` on parse exists to compensate for *its* `pushfd/pushad/pushfd` layout; beehook has no such layout, so that skew must **not** be copied blindly. Both docs say the same thing about this class of number: verify empirically against a known-good published H-code for a game you own, dumping the whole frame, rather than trusting the arithmetic — including the arithmetic in the table above (the x64 register-table order in particular is unverified here). Once shipped, the convention is frozen: changing it invalidates every code any user has saved or shared.

### H-codes (`hcode.py`)

Host-side, Python, bidirectional, and the same `HookSpec` out the other end (D8).

```text
/H{A|B|W|H|S|Q|V|M}[F][null_length<][N][codepage#][padding+]
   data_offset[*deref1][:split_offset[*deref2]]@addr[:module[:function]]
                        └── parsed, validated, then DISCARDED: v1 stream identity is
                            (hook id, call site) only. The raw span is retained.

/R{S|Q|V|M}[null_length<][codepage#]@addr    # recognised, then refused: polling is not in v1
```

| Letter | `HookSpec` result |
|---|---|
| `A` | `single_char`, `big_endian`, `length_mode="single_char"` |
| `B` | `single_char`, `length_mode="single_char"` |
| `W` | single wide char, `encoding="utf-16-le"` |
| `H` | single wide char, `hex_dump` |
| `S` | string, `encoding` from `#codepage` (default `cp932`) |
| `Q` | string, `encoding="utf-16-le"` |
| `V` | string, `encoding="utf-8"` |
| `M` | UTF-16 string, `hex_dump` |

| Modifier | Effect |
|---|---|
| `F` | Each call is a complete line → `assembly.mode="passthrough"`, separator `"\n"` |
| `N` | `no_context = True` (merge all call sites) |
| `n<` | `null_terminators = n` |
| `cp#` | `encoding` = codec for Windows codepage `cp` via an explicit table (932→`cp932`, 936→`gbk`, 949→`cp949`, 950→`cp950`, 65001→`utf-8`, 1200→`utf-16-le`); unlisted codepage is a parse **error**, not a default |
| `p+` | `padding = p` |
| `*d` | appends `d` to `deref`; a `*deref` inside the `:split` span is discarded with that span |
| `:s` | parsed and range-checked, then discarded with `split ignored: not part of v1 stream identity` |
| `@a` | `rva = a` with `module` from the trailing `:module`, else `resolve="rva"` against the main module |
| `:module:function` | `resolve="export"`, `export_offset = a` |

All numbers are hex. Parse rules:

- **AGTH register skew.** Negative offsets are registers in AGTH's frame convention; the `-4`/`-8` adjustment must be resolved once, empirically, against a published code, and then frozen (see the frame table). Generate applies the exact inverse.
- **Legacy suffix stripping.** Drop a leading `/`, and everything from the second `/` onward, so `/HQN936#-c*C:C@4AA:gdi.dll /KF` parses. Real-world codes carry trailing AGTH options that were never part of the grammar.
- **Parse what exists, implement what is decided.** `:split` and `/R` are both *in* real published codes, so the grammar must recognise them; neither is in v1, so one is discarded with a log line and the other refuses the whole code. Silently mis-parsing either would be the worst of the three options.
- **Reject, never coerce.** Textractor parses with `std::stoi` and silently yields `0` on garbage; `hcode.py` uses an anchored regex per segment and raises `HCodeError` with the offending span. A code that parses to `data_offset = 0` because the user typo'd is indistinguishable from a hook on the return address.
- **Round-trip is a test invariant.** `parse → generate → parse` must be a fixed point for every supported code — including codes carrying `:split`, whose raw span is kept in `origin` and re-emitted verbatim, so discarding it semantically does not make round-tripping lossy. A corpus of published codes plus every profile's serialization runs in `tests/`. Generate emits `@rva:module` form, never an absolute address.
- Log the resolved access path, as Agent's `PC_HCode.js` does — `DataAddress: [esp+8]`, `DataType: char*`, `CallSite: on`, `Encoding: cp932`, plus any `split ignored:` line — because a wrong H-code is the normal case and the only way a user debugs one is by reading back what the tool understood.

Not implemented in v1, and said so in the log line rather than silently ignored: Textractor's four function-pointer hooks (`text_fun`/`filter_fun`/`length_fun`/`hook_fun` — marked `X` on generate, no AGTH equivalent, unrepresentable as data by construction), `FIXING_SPLIT`, `HOOK_EMPTY`/trigger-bootstrap (needed only for managed runtimes, out of scope per D1), and `KNOWN_UNSTABLE`. `/R` (`DIRECT_READ`) is recognised by the grammar and then **refused** with `polling not implemented in v1`, rather than parsed into a hook that cannot work: a compare-and-emit read on a timer has no call-site value, misses anything that appears and disappears inside one interval, and re-emits on prefix rewrites. It returns together with safe known-text search, which needs the same read-and-diff machinery (Part 11).

### The `decoder.py` escape hatch

Some engines do not store text as a codepage string or a flat glyph table. MAGES/SC3 stores `uint16` codes where the high bit marks a control, and turning those into a sentence needs a stateful walk: speaker-bracket controls, ruby start/text/end with the reading suppressed, and compound codes that map one code point to several characters. That is a small program, not a table, so it lives with the profile that needs it — as host-side Python, selected by `encoding = "decoder:decoder.py"`.

```python
# profiles/<id>/decoder.py — one function, and nothing else.
def decode(payload: bytes, tables: Tables, ctx: DecodeContext) -> Decoded:
    """payload: raw bytes as shipped by the agent (a u16 code array, for MAGES).
    tables:  the profile's parsed charset / compound tables.
    ctx:     hook id, encoding label, and the geometry entries when present.
    Returns Decoded(text=..., glyph_text=[...]) — glyph_text is indexed by ENGINE
    glyph index, and is empty when the profile declares no geometry."""
```

What keeps it an escape hatch rather than a second framework:

| Property | Why |
|---|---|
| Runs in the host process | A bug is a dropped line and a diagnostic, never a crashed game. Nothing per-game is added to the target's address space (D4). |
| Pure: bytes and tables in, text out | No I/O, no target access, no `Interceptor`, no way to write memory or call a native function. The imperative work is a walk over bytes the host already has. |
| `glyph_text` keyed on engine glyph index | Compounds and ruby break the correspondence between Python string index and glyph slot in both directions, so per-glyph text must be keyed on what the engine counted, never on what Python sliced (Part 6). |
| Exceptions are contained | A raised exception is caught, logged once per hook, and the line is dropped with a diagnostic. It must never take the session down. |
| Everything else stays outside it | Assembly, dedup, geometry scaling, and egress are unchanged, so a profile-specific walk cannot bypass the D12 text-only fallback or the D16 re-validation. |

How `decode.py` locates, imports, and calls it — and what a missing or unimportable file does at load time — is Part 5.

---

## Part 3 — Profiles: where they live, and how one gets authored

A profile is a directory of data, and in v1 those directories are local. What has to be right on
day one is narrower than a distribution system: which directory got loaded, how one is chosen
without the user choosing, and how a profile comes to exist at all. The last section says what is
deferred and what it would have bought.

### Where profiles live

| Rank | Location | Purpose |
|---|---|---|
| 1 | `%APPDATA%/beehook/profiles/<id>/` | Your own profiles; always wins |
| 2 | `profiles/<id>/` inside the installed package | Ships with the tool |

`beehook profiles which <id>` and the session log header both report the rank, the absolute path,
and the SHA-256 of the loaded `profile.toml`. WHY: "which profile did I actually load" is the first
question in every bug report, and once a rank-1 directory can shadow a bundled profile of the same
id it stops being answerable by inspection.

### Automatic, hash-gated selection

The host hashes the running executable, matches `executable_names` (case-insensitively), `arch`,
and `known_sha256`, and resolves **exactly one** profile or refuses with a specific reason
(Part 2). Nothing else selects.

Agent cannot do this: there is no `@match`, so nothing binds a script to a process, selection is
manual from a list in the GUI, and how scripts should be matched to processes is still an open
question in its own documentation. Its filenames (`PC_Steam_Unity_AKAIITO.js`) exist to carry that
burden. beehook puts identity in the manifest instead, so the user never picks — and filenames
therefore carry no routing information at all, which means an author needs no naming convention
beyond the id.

### The `[meta]` block

Replaces Agent's `// ==UserScript==` header with parseable fields.

```toml
[meta]
name         = "STEINS;GATE (Steam)"          # display string in listings
game_version = ["1.0.0.1"]                    # the GAME's build(s) — Agent's @version, not beehook's
author       = "handle"                       # original author
contributors = ["handle2"]                    # appended by later edits; nobody's name is overwritten
description  = "MAGES/SC3 32-bit dialogue; speaker tags and ruby handled"
known_issues = ["phone mail screen not captured"]   # Agent's KnowIssue:, as a list
credits      = ["charset from sc3tools (MIT, see NOTICE.md)", "impacto — format reference"]
status       = "verified"                     # verified | unverified | deprecated. Provenance only —
                                              # "has anyone actually run this". Not a permission and
                                              # not a rank; every status loads identically.

[[meta.verified_on]]                          # repeatable: one entry per live test session
date     = "2026-08-13"
by       = "handle"
sha256   = "cbbc5dab…9e16"                    # the build actually run, not the build claimed
scenes   = ["one-line", "wrapped", "ruby", "speaker", "choices", "backlog"]
clients  = ["1280x720", "1920x1080"]          # two sizes, required if geometry is declared
beehook  = "0.4.2"
```

`verified_on` earns its place because of the failure mode both source documents name
independently: a wrong read address "produces plausible garbage text, which is worse because it
looks like it works." No automated check can distinguish an untested profile from a correct one,
so recorded live evidence is the only signal there is. Recording *which scenes* were exercised
also keeps `known_issues` honest — an untested scene is not a working scene.

### Profile ids

Lowercase kebab, `<engine>-<game>-<storefront>`: `mages-steins-gate-steam`,
`kirikiriz-example-dlsite`. Directory name and `id` must agree. WHY: an id that disagrees with its
path makes bug reports ambiguous and makes rank resolution depend on which of the two you believe.

### Authoring a profile, end to end

The authoring path is the debugging path. You do not write a profile and then find out whether it
works; you find the hook live, then serialise what already worked.

```text
1. beehook targets
     -> pid, exe path, architecture, SHA-256. Copy the hash.

2. beehook hook '/HS8@6E300:Game.exe' --pid 1234 --encoding cp932 --join '200+'
     -> iterate. Each run prints the parsed hook descriptor and the decoded lines.
        H-codes need no profile at all, so this loop is available from minute one.

3. beehook profiles new mages-steins-gate-steam --pid 1234
     -> scaffolds profiles/<id>/profile.toml: schema, [target] identity and hash pin
        filled from the live process; every [meta] field present and marked TODO.

4. beehook profiles save --id mages-steins-gate-steam --pid 1234
     -> serialises the session's working descriptors into that profile.toml, converting
        each resolved code address into a signature pattern read from live bytes, and
        refusing (with the address) if it cannot find a pattern that matches exactly once.

5. beehook profiles validate --id mages-steins-gate-steam
     -> the manifest gate of Part 2. Fix until clean.

6. beehook profiles test --id mages-steins-gate-steam --pid 1234
     -> loads the profile *directory*, attaches, prints the evidence block.

7. Fill [meta], add [[meta.verified_on]], add NOTICE.md if a table was copied.
```

Step 4 is the ergonomic claim: nobody hand-writes a hook descriptor, because a hand-written
descriptor has never run. Step 6 is the acceptance gate, and it must load from the profile
directory exactly as an installed user would — GSM's `run-support.mjs` "is the acceptance gate,
because it exercises the shipped package rather than a throwaway probe." A probe can pass while
the packaged artifact fails on a relative path, a field the loader reads differently, or a
resource the manifest forgot to declare.

The evidence block `profiles test` prints: profile id, resolved rank and absolute path; target
exe, arch, SHA-256; module base and size; each signature's match count and resolved RVA; encoding
label plus table or `decoder.py` name; assembly mode; the first 5 decoded lines with timestamps;
if geometry is declared, the logical space, line bounds, glyph count, and first/last glyph boxes
at each tested client size; if audio is configured, clip path and duration.

### Authoring checklist

1. `profile.toml` with `schema`, `id` matching the directory, and `[target]` `executable_names`,
   `arch`, `known_sha256`.
2. Every code address expressed as a signature pattern, each verified to match **exactly once**
   in the live module.
3. Fixed data RVAs only alongside a hash pin, and only for the pinned builds.
4. Encoding declared; `charset.txt` present if a table codec is named, with `NOTICE.md`;
   `decoder.py` present if `encoding = "decoder:decoder.py"`.
5. Line-assembly mode chosen against live evidence (per-glyph vs per-line vs bottom-up), not
   guessed.
6. If the engine emits a measurement pass, the filter that excludes it, proven live — not just
   dialogue but choices, backlog, and menus.
7. `[meta]` complete, with `known_issues` for every scene you could not make work.
8. At least one `[[meta.verified_on]]` entry, and **two client sizes** if geometry is declared,
   because at 1:1 render scale a logical-canvas mismatch is invisible.
9. Prohibited: absolute addresses; PIDs; machine-specific paths; a stored coordinate
   width/height or any fixed-resolution claim; a fixed data RVA with no hash pin.

### Licensing and attribution

A hook descriptor is a fact about a binary, so the profile data itself carries no copyleft. Two
carve-outs, both concrete. Copied charset and compound tables keep their upstream licence and ship
`NOTICE.md` alongside: GSM's `charset.utf8` and `compound_chars.map` come from Committee of Zero's
`sc3tools` under MIT, and "the full notice is in the package's `NOTICE.md` and must travel with any
copy." And no code may be pasted into a `decoder.py` from Textractor (GPL-3.0) or from Agent's GPL
script corpus; copying "including the trampoline byte arrays, the `HookParam` struct layout, or
`engine.cc` signatures" makes the work derivative. Read them, then implement from the description.
The AGTH/H-code grammar itself is a de facto community standard and is not Textractor's to
licence, which is what makes beehook's host-side parser cleanly implementable.

### The honest caveat about `decoder.py`

A `decoder.py` is arbitrary Python executed in your own process. That is a far smaller blast radius
than JavaScript inside the game — it cannot write target memory, it cannot bypass the D12
text-only fallback or the D16 re-validation, and a bug in it is a dropped line and a diagnostic —
but it is not nothing. If profiles ever arrive from strangers the review question returns, and a
profile shipping a `decoder.py` is no longer validatable without running it.

### What is deferred

The format is a directory of data on purpose, so it can become a shared repository with CI
validation the day there is a second contributor. What is deferred is Agent's genuine operational
win: game support shipping on its own cadence, a new game arriving as a pull request rather than a
tool release. This defers the apparatus — a sync client, release channels, pins, a migration
process, a review workflow — rather than deciding that sharing is wrong.

Worth naming now, because it is what the format is shaped to allow: CI on such a repository could
check schema validity, `id`/directory agreement, hash format, signature-pattern syntax, table
parse and duplicate codes, `NOTICE.md` pairing with any copied table, and path containment. It
could never check whether a signature matches exactly once in the real process, whether the RVAs
point at the arrays claimed, whether the decoded text is the dialogue, or whether the geometry
aligns. That asymmetry is why `verified_on` is a field rather than a comment, and why the evidence
block exists at all.

---

## Part 4 — The in-target agent (`agent/agent.js`)

One file, plain ES2020, no `require`, no bundler, no module loader, running on Frida's QuickJS runtime (`ScriptRuntime.QJS`, as GSM's session does). **Budget: 400-500 lines of real code.** GSM's `payload.js` is 376 lines for two hard-coded hooks plus geometry; beehook's is generic over a hook descriptor but carries no charset, no decoder, and no input-synthesis RPC, so the same order of magnitude holds. Past ~600 lines, something that belongs in Python has leaked across the boundary.

### Responsibilities

| Does | Does not |
| --- | --- |
| Resolve hook addresses (export → signature → pinned RVA) | Choose the profile, or decide which hooks to install |
| `Interceptor.attach` one callback per descriptor | Parse H-codes, TOML, or any file |
| Read the frame, named registers, a bounded deref chain, and one byte range | Decode bytes to text — ever (D4) |
| Read count/codes/metrics/positions arrays when geometry is declared | Derive the logical coordinate space, or group glyphs into lines |
| Capture the call site as `module+0xRVA` (D9) | Assemble lines, dedupe, commit, or filter (Part 5) |
| Enumerate top-level windows; measure client rect and live engine scale | Decide *which* window is the game |
| Emit `ready` / `text` / `diag`; at most one `send` per event | Touch the network, clipboard, filesystem, or registry |
| Disable a hook that faulted, once | Decide what a fault means for the session |

WHY the split is this severe: everything on the right can be unit-tested in Python without a game running, and everything on the left cannot be tested at all.

### Startup sequence

1. **Config arrives as source, not as a message.** The host prepends *exactly one* line to the script text:
   `globalThis.__BEEHOOK_CONFIG__ = {…};` — GSM's `createInjectedPayloadSource` trick. The agent parses nothing untrusted and reads no files, and because it is exactly one line every agent line number in a stack trace is host-line + 1. Emit the JSON with `ensure_ascii=True` so the prepended line is pure ASCII and no code point can terminate the literal.
2. Snapshot the target module once (`Process.getModuleByName(cfg.module)` — exact accessor name to verify against the pinned Frida version) and keep `{base, size}` for RVA math. Refuse to continue if the module is absent.
3. Resolve every hook descriptor (below). Resolution failure of one hook is not fatal — record a reason and continue, because a five-hook profile with one dead signature must still deliver the other four (D12).
4. `Interceptor.attach` each resolved descriptor, then `Interceptor.flush()`.
5. Emit `ready` **once**:

```js
send({ t: 'ready', agent: 1, pid: Process.id, arch: Process.arch,
       pointerSize: Process.pointerSize, runtime: Script.runtime,
       module: { name, base: '0x…', size, path },
       hooks:  [{ id, via: 'export'|'signature'|'rva',
                  rva: '0x4970d', matchCount: 1 }],
       failed: [{ id, reason: 'signature matched 3 times' }] });
```

The host enforces a readiness timeout (GSM uses `READY_TIMEOUT_MS = 5000`; keep it configurable) and treats a Frida `error` message as a readiness failure.

**Resolution is single-shot.** Every hook resolves before `ready` is emitted; there is no `pending` status, no deferred resolution, and no re-scan later in the session, so `ready` is a complete and final inventory of what is installed and a hook that could not resolve appears in `failed` and stays uninstalled. A packed target whose code is still encrypted at process entry is handled by workflow, not machinery: **attach after the title screen**, by which point the module is unpacked in memory — which is also the only point at which a signature scan of the live module means anything. WHY no retry ladder: each retry is another bounded scan of a running game's executable ranges, and a hook that materialises halfway through a session hands the host a stream whose absence it has already reported, for an outcome the user can force deterministically by attaching one screen later.

### Address resolution

| Order | Source | Rule | On failure |
| --- | --- | --- | --- |
| 1 | Exported symbol | `Module.getExportByName(mod, name)`. Cheapest and version-stable. | Fall through |
| 2 | Signature scan | `Process.enumerateRanges({protection:'r-x', coalesce:true})`, drop ranges not intersecting the module, `Memory.scanSync(base, size, pattern)`, dedupe by address, **require exactly one survivor** | Refuse this hook with the match count in the reason |
| 3 | Declared `module+RVA` | Permitted **only** when the profile carries a matching SHA-256 pin (D6) | Refuse the hook |

Three tiers, once per session. One bounded scan at attach time is cheap enough that the agent holds no resolution state of its own and never has to decide whether a remembered address is still true.

**Scan the live module, never the file on disk.** GSM found that on-disk bytes around the working RVAs did not resemble the live instructions at all — the game decrypts its own code — so static disassembly yields garbage and a file-derived signature never matches. Data RVAs are the mirror image: stable per build, unresolvable by signature, hence hash-pinned.

**A match usually lands inside the function, not at its entry.** Patterns that generalize across builds key on a distinctive mid-function instruction (Agent's `libYuzu.js` is the exemplar), because a prologue is the least distinctive part of a function. That is legal in itself — an H-code-style descriptor reads registers and stack slots *relative to the address actually hooked*, so a mid-function attach is correct when the descriptor was authored for that landmark. It is wrong only when the pattern names a landmark but the reads need the entry frame, and the single correction for that case is the profile's signed `entry_delta`:

```js
if (h.entryDelta) {                                  // absent => use the match address as-is
  const e = match.add(h.entryDelta);                 // signed; may be negative
  if (!inModule(e) || !sameExecRange(e, match)) return refuse(h, 'entry_delta out of range');
  match = e;
}
```

Validation is: integer, `|entry_delta| ≤ 4096`, result inside the pinned module, result inside the *same* `r-x` range as the match. WHY only a declared delta: a backwards padding scan or a per-architecture prologue table is guessing at a function boundary from bytes that a decrypting packer chose, and a guess that lands one byte inside an instruction corrupts the target. A delta a human verified once and wrote into the profile is reviewable (Part 3's trust tiering), and an unverified delta is a refused hook.

### The hook callback

`h` is the validated descriptor. The host has already converted every AGTH negative offset into a **register name** (Agent's `getRegName` arithmetic, and where the AGTH 4-byte skew is absorbed — D8), so the agent does a property lookup, never offset math into a `pushad` frame that Frida does not build for it.

```js
function onEnterText(h, thiz) {
  if (!h.enabled) return;                       // set false by fault() or teardown; never re-read config
  try {
    const ctx = thiz.context, frame = ctx.sp;   // sp as it was at the original entry
    const site = rvaOf(thiz.returnAddress);     // "Game.exe+0x4970d" or null — D9

    // 1. locate the pointer: named register, stack slot, or positive arg offset
    let p = h.from === 'reg' ? ctx[h.reg] : rd(frame.add(h.offset));
    // 2. deref chain (length capped at 4) then header padding — MonoString, v8::String,
    //    IL2CPP all put a header before the characters; Textractor's `padding` field.
    for (let i = 0; i < h.deref.length; i++) p = rd(p.add(h.deref[i]));
    p = p.add(h.padding);

    // 3. VALIDATE THE RANGE BEFORE ANY READ AT p — including the length scan below,
    //    which is itself a read. This is the GSM payload's acknowledged gap.
    const r = Process.findRangeByAddress(p);
    if (!r || r.protection[0] !== 'r') return void diag(h, 'warn', 'unreadable');
    const room = r.base.add(r.size).sub(p).toInt32();

    // 4. length, four paths, priority declared by the host
    let n;
    switch (h.lenMode) {
      case 'arg':    n = rd32(frame.add(h.lenOffset)) * h.unit; break;   // -1 => fall to 'scan'
      case 'char':   n = h.unit === 2 ? 2 : (isLead(p.readU8(), h.leadRanges) ? 2 : 1); break;
      case 'scan':   n = scanTerm(p, h.unit, h.nulRun, Math.min(room, h.maxBytes)); break;
      case 'fixed':  n = h.fixedBytes; break;                            // declared, not computed
    }
    if (n <= 0) return;
    if (n > h.maxBytes) n = h.maxBytes;         // hard clamp: n came out of the target
    if (n > room)       n = room;               // never read across a range edge

    // 5. one send, raw bytes + a declared label. No decoding here (D4).
    send({ t: 'text', h: h.id, site, seq: ++seq, ts: Date.now(),
           tid: thiz.threadId, enc: h.encoding, unit: h.unit },
         p.readByteArray(n));
  } catch (e) { fault(h, e); }
}
```

`rd`/`rd32` are one-line helpers that range-check and read; every step of a deref chain is a read and gets one. `isLead` compares against numeric byte ranges the host derived from the encoding label (cp932: `0x81-0x9F`, `0xE0-0xFC`) — the agent gets ranges, not a codec, so single-char DBCS hooks work without a charset in the target. This is the four-path length resolution from `TextHook::Send`, minus the function-pointer path, which has no representation here at all: a length cannot be computed by per-game code, because no per-game code runs in the target (D19). A profile that needs a computed length declares `fixed` and lets the host's `decoder.py` find the real end of the string in the bytes it was given.

Nothing in the callback computes a stream *identity* beyond `h.id` and `site`. There is no `split`/ctx2 value: stream identity is (hook id, call site), so there is no second pointer chain to dereference, range-check, or get wrong. And the callback is the agent's **only** read path — no timer, no polling loop, no periodic re-read of a known address — so the agent never touches target memory outside a call the target itself made.

**Hot-path rules, and why.** This code runs inside the game's own call, on arbitrary threads, potentially in the render path:

| Rule | Failure it prevents |
| --- | --- |
| No allocation except the single `readByteArray` | GC pauses inside a frame; Textractor uses a `thread_local` buffer for the same reason |
| No blocking: no `recv()` sync wait, no RPC call out, no `prompt` | Deadlock with the host, or a visible hitch per line |
| No `console.log` on the hot path (only `diag`, rate-limited) | Frida's log channel is a network write per call; a per-glyph hook makes it a flood |
| At most one `send` per event | Backpressure and reordering; the host's stream identity assumes one event per call |
| Read only; never write target memory | v1 has no input synthesis and no patching, so there is no write path to get wrong |
| Keep per-thread pending state bounded and clear it on the next event | GSM's `activeBuilds.delete(threadId)` at builder entry; unbounded maps leak in a process you do not own |

Frida serializes JS callbacks per script behind one lock (verify against the pinned Frida version), so a slow callback stalls *other* game threads too, not only the one that called. That is the real argument for the table above.

### Error handling

Every read is inside `try/catch`, and **a wrong descriptor is the expected outcome**, not an exception case — an H-code the user typed by hand or copied from a 2009 forum post is the normal input. `fault(h, e)` reports once per hook and then sets `h.enabled = false`:

```js
function fault(h, e) {
  if (h.faulted) return;                        // Textractor's one-shot `err` flag
  h.faulted = true; h.enabled = false;
  send({ t: 'diag', level: 'error', h: h.id, msg: String(e).slice(0, 2000),
         action: 'disabled' });                 // host surfaces it; agent decides nothing else
}
```

WHY one-shot-then-disable: a bad descriptor on a per-glyph function faults thousands of times per second and would bury every other message. Textractor gates its report the same way (`if (!err && !(hp.type & KNOWN_UNSTABLE))`).

**Be honest about what the `catch` buys you.** Textractor wraps `TextHook::Send` in SEH top to bottom because an access violation is recoverable there. Frida's `try/catch` is *not* the equivalent: a native access violation from `readPointer()` on a wild address does not reliably become a catchable JS exception — depending on platform and Frida version it can take the process down. So the `catch` is for JS-level errors (a bad property, arithmetic on `null`, a malformed descriptor field that slipped the host validator), and **the `Process.findRangeByAddress` pre-check in step 3 is what actually keeps the game alive**. Any read that skips the pre-check is a latent crash, no matter how many `try` blocks surround it. Frida's nearest structural analogue to SEH is `Process.setExceptionHandler` — deliberately not used (D1 removes the only reason emulator-class hookers need a process exception handler, and installing one changes the target's crash semantics).

### Geometry mode (only when the profile declares it)

Two cooperating hooks, following GSM's shipped shape rather than its handoff's. Geometry is **not a message** — the layout hook fills a `geom` object that rides on that hook's single `text` send (Part 6):

- **Builder hook, `onEnter`:** clear stale state for `threadId`, read the capture-mode discriminator, **return immediately unless it is in `accepted_modes`** (this is what excludes measurement passes with working coordinates near `(0,0)`), then open a build keyed by thread ID with `{seq, tid, mode, style, site}` and the array bases the call hands over. Nothing is read out of those arrays yet and nothing is sent.
- **Layout hook, `onLeave`:** correlate on the same thread — GSM verified builder and layout callbacks share thread and millisecond — then apply the completion gate: `if (count === 0 || build.glyphEnd + 1 < count) return;` — proceed only on the layout return whose glyph end covers the final glyph. WHY the inner per-line function plus a gate, not the outer layout function: the inner call's arguments hand you the per-line glyph range for free, so the gate does not depend on identifying the outer caller. This is the pattern GSM reports as the one that ported cleanly. The per-line range feeds the gate only; it is not what the host groups on.
- **Reads:** on the completing return, in one pass — range-check each array base, reject `count === 0 || count > cfg.max_codes`, walk the parallel arrays at the declared strides, and read coordinates **signed**, because glyphs legitimately sit at negative logical coordinates mid-layout and an unsigned read turns `-4` into 4294967292. Codes first, then positions and metrics.
- **One send, coordinate space measured live, sent raw:**

```js
send({ t: 'text', h: h.id, site: build.site, seq: ++seq, ts: Date.now(),
       tid: thiz.threadId, enc: h.encoding, unit: h.unit,
       geom: { space: { kind: 'client-and-scale', hwnd, hwndCandidates: 3,
                        clientW, clientH, scaleX, scaleY },   // scale read live from memory
               glyphs: [{ i, code, x, y, w, h }, …] } },
     codeBytes);
```

  There is no hook id, sequence, or timestamp inside `geom`: those identify the *message*, and there is exactly one message. The agent computes **no** logical size and the profile has **no** width/height field — it ships the raw client rect and the scale it read out of the engine this frame, and the host divides (`logical = round(client / scale)`), so a bare window-client claim or a baked-in `1280x720` is structurally impossible (D13; the full transform chain and the `[geometry]` block are Part 6). Validating only at 1280x720 hides the bug because the scale is exactly 1.0 there.
- **Per-glyph records, host-side grouping.** The agent sends one record per glyph and nothing derived from more than one: no bounding box, no line array, no reading order. The host computes the bounds and groups glyphs into `lines[]` with index ranges by vertical centre (Part 6), because grouping is a heuristic that must be revisable and testable against recorded fixtures, and none of its inputs live only in the target.
- **Window choice is not the agent's.** It reports the `hwnd` it measured and how many visible top-level windows the process owns; the host pins one and passes it back in config. GSM's first-visible-wins is listed as a known defect — a splash or launcher window silently poisons every measurement.
- **Geometry never gates text.** Codes are read first and are what the byte payload carries; positions, metrics, and the scale measurement are read second and, on failure, the `text` message ships with **no `geom` object** plus a `diag` (D12). GSM's payload sends a diagnostic *instead of* text here, which is exactly the gap this inverts.

### Teardown

`rpc.exports.dispose()` sets `enabled = false` on every descriptor, calls `Interceptor.detachAll()`, `Interceptor.flush()`, and drops all per-thread state; the host then unloads the script and detaches, swallowing errors because the target may already be gone. Nothing is restored by hand — Frida owns the trampolines.

**The removal race.** A hook can fire concurrently with its own removal. Textractor needs an interlocked `useCount` plus a spin barrier because it frees its own trampoline; Frida's `Interceptor` manages trampoline lifetime itself, so the exposure is *JS state*, not code memory. Three rules cover it: (1) the `enabled` flag is monotonic — only ever set `true → false`, so a late callback reads a stable boolean and returns; (2) descriptor objects are never nulled or reused, so a callback that already passed the flag check dereferences a live object; (3) the host tolerates messages arriving *after* it asked for detach and drops them by session generation, rather than treating them as protocol violations. Agent solves the same problem by deferring its breakpoint bookkeeping deletion 500 ms so a concurrent fire is handled instead of looking like a foreign exception; the generation counter is the same idea with no timer.

---

## Part 5 — Host: session, validation, decoding, and line assembly

One asyncio event loop owns all host state. `frida-python` delivers `message` and `detached`
callbacks on a Frida-owned thread; the only thing those callbacks do is
`loop.call_soon_threadsafe(queue.put_nowait, msg)`. Everything after that — validation,
decoding, assembly, timers, egress — runs on the loop thread, so the host contains no locks.

### Session lifecycle (`session.py`)

```text
 1 enumerate targets            frida.get_local_device().enumerate_processes()
 2 resolve executable path      full path for the pid (Windows), or the spawn argv[0]
 3 sha256 the executable file   streamed, 1 MiB chunks
 4 select exactly one profile   profile.select(exe_name, arch, sha256) -> Profile | Refusal
 5 build hookspecs              profile.toml descriptors and/or hcode.parse(...)  -> hookspec[]
 6 attach | spawn               spawn when any hookspec is marked pre_init (D2)
 7 prepend config               ONE line: globalThis.__BEEHOOK__ = {...};
 8 create_script(source, runtime="qjs")
 9 wire handlers BEFORE load    script.on("message"), session.on("detached")
10 script.load()
11 await ready (timeout)        default 5000 ms; a Frida MessageType.Error also fails readiness
12 device.resume(pid)           spawn mode only, and only after ready
13 publish status               resolved RVAs and live call sites, served by GET /status
```

Step 7 is exactly one line so a QuickJS stack trace's line numbers still match `agent/agent.js`
(GSM prepends one line for the same reason). Step 9 before step 10 because hooks resolve during
load: handlers wired after `load()` lose the `ready` and any early `diag`. Step 12 after
readiness, not before, or a spawned game runs its init before the pre-init hook exists.

Refusals are named, not generic — an unhelpful failure here is what drives users to "just try
another profile", which is how you get plausible garbage (D6).

| Refusal | Condition |
| --- | --- |
| `no-candidate-executable` | No profile lists this executable name (case-insensitive) |
| `arch-mismatch` | Profile declares `ia32`/`x64`, target is the other |
| `hash-unreadable` | Cannot read the executable (denied, elevated target, file locked) — only profiles with **no** hash pin remain eligible |
| `hash-not-supported` | Every name-matching profile has a hash list and none contains this hash |
| `ambiguous-profile` | More than one profile survives; list the ids in the message |
| `rva-without-hash-pin` | Profile declares fixed data RVAs but no `known_sha256` — rejected at profile load, not at attach |
| `module-not-loaded` | Declared module absent in the live process |
| `signature-no-match` / `signature-multiple-matches` | Live scan matched 0 or >1 times (D6) |
| `ready-timeout` | No `ready` within the timeout; script unloaded and detached |

`beehook hook '/HS8@6E300:foo.exe'` bypasses steps 3–4 entirely and logs
`identity: unverified (ad-hoc H-code)` once. That is the documented cost of D8's convenience.

| Teardown path | Behaviour |
| --- | --- |
| Normal `detach` | Flush every pending stream (commit, do not discard — the last line of a session is the one the user was reading), `script.unload()`, `session.detach()`, stop the audio helper, drain and close WebSocket clients |
| Unexpected `detached` | Same flush, but skip `unload`/`detach` (the target may be gone; Frida raises) and log the reason. Frida's reason strings (`process-terminated`, `application-requested`, `connection-terminated`, `process-replaced`, `device-lost`) map to exit codes — exact spellings to be verified against the installed `frida-python` |
| Ctrl-C | Loop signal handler cancels the supervisor task, then the normal path with a 2 s deadline per step; a second Ctrl-C exits immediately |

### Message validation — the trust boundary

Every field of every message came out of another process's memory, selected by a descriptor
that may be a user's guess. A wrong profile does not fault; it produces plausible garbage,
which is worse than an obvious error (both source docs say this). So validation is total and
explicit: bounds are checked before use, not asserted by type hints.

| Message / field | Bound | On violation |
| --- | --- | --- |
| `schema`, `type` | `"beehook.msg.v1"`; `type` in `ready` \| `text` \| `diag` | drop |
| `hook_id` | ≤ 64 chars **and** present in this session's hookspec set | drop |
| `call_site` | `module+0xRVA` shape, ≤ 64 chars | drop |
| `seq` | int, `0 <= seq <= 2**53-1`; non-monotonic per hook | drop / diagnostic once |
| `t` (agent clock) | safe int, kept as metadata only | never used for timers |
| binary payload | `0 < len <= max_text_bytes` (default 8192, profile ceiling 65536) | drop |
| `encoding` | must be one of the labels this profile declared | drop |
| `single_char` events | `len` in 1..4 | drop |
| `geom.glyphs[]` | count ≤ `max_glyphs` (default 2000, hard ceiling 4096) | strip `geom` |
| `geom.glyphs[].code` | `0..0xFFFF` | strip `geom` |
| `geom.glyphs[].x`,`.y` | `-32768..32767`, read signed (glyphs sit at negative logical coords mid-layout) | strip `geom` |
| `geom.glyphs[].w`,`.h` | `0..4096`; zero-sized glyphs get no rectangle | drop that glyph |
| `geom.coord_space.scale_x/y` | finite, `0 < s <= 16` | strip `geom` |
| derived logical `w`,`h` | `round(client/scale)`, clamped `1..16384` | strip `geom` |
| `diag.level` | `info` \| `warn` \| `error` | drop |
| `diag.message` | ≤ 2000 chars | truncate, keep |

Geometry arrives as one `geom` object on the `text` message — never as a frame of its own, so
it needs no correlation key and carries no clock of its own. `bounds` and the line grouping
(Part 6) are derived host-side from the validated glyph array, not taken off the wire, because
grouping glyphs by vertical centre is interpretation and interpretation is the host's job (D4).
A glyph array that fails validation strips `geom` whole and no derived shape is produced. The
host also stamps `coord_space.kind` on the egress payload as a tag telling the consumer which
tier produced the numbers; nothing in the profile schema selects it.

Two tiers, and the split is D12: a bad **required** field drops the whole message; a bad
**capability** field (geometry, coordinate space) is stripped and the message continues as
text-only with one diagnostic. Never partially apply — no half-validated glyph array reaches
`assemble.py`. Each distinct `(type, field, hook_id)` violation logs once with a running count,
because a wrong descriptor on a per-glyph hook otherwise floods the log
(Textractor's report-once rule).

### Decoding (`decode.py`)

Three mechanisms, ascending order of engine weirdness. Input is always raw bytes plus a label
(D4); the host never asks the agent what a character is.

**(1) Standard codecs.** `bytes.decode(codec, errors="replace")`. The label→codec map is
closed and validated at profile load, so an unknown label fails then rather than at the first
line. `errors="replace"` because a decode exception on the hot path would suppress the line and
violate D12 — mojibake you can see is a bug report, a swallowed line is a mystery. Count U+FFFD
per stream; above a threshold emit `probable-wrong-encoding` once, and still deliver the text.
`BIG_ENDIAN` single-char hooks (H-code letter `A`) byte-swap before decode.

Encoding is **per hook**, never a global codepage. Textractor lists the global-codepage choice
in its expensive-mistakes list: one process legitimately has a UTF-8 script engine and an ANSI
GDI fallback at the same time, and a single global setting turns exactly one of those two
streams into garbage that looks like a bad hook.

**(2) Charset tables.** `charset.txt` in the ROM-hacking `.tbl` form (`0000=　`), loaded from the
profile for engines with private glyph encodings; plus optional `overrides` (per-slot
corrections) and a compound map (one code → several characters, e.g. `[E094]=ｷﾞ`). The combined
form `charset.txt|cp932` is supported, Agent's `libHelperEncoding` semantics: the table supplies
control codes and game-specific glyphs, the standard codec handles everything else. Unmapped
bytes render visibly as `($xx)` (and unmapped table codes as `(#nnnn)`) rather than being
dropped, so a missing entry shows up as a gap in the text instead of a silently shortened line.
Deliberate divergence from GSM, which throws on an out-of-range charset index: beehook renders
the marker and emits a diagnostic, because D12 forbids losing the line. Overrides resolve to
plain table indices at load time, before any runtime code is seen — GSM's two conflicting
`0x8000` conventions (file-format vs runtime) only stay untangled because of that ordering.

**(3) A per-profile `decoder.py`.** Some engines store text as neither a codepage string nor a
flat run of table indices. MAGES/SC3 — the first real target — ships an array of `uint16` codes
in which the high bit is a tag rather than data: `code & 0x8000 == 0` is a glyph index into the
flat table, and anything else is a control whose id is `code & 0xff`. Turning that array into a
sentence is a stateful walk, not a lookup — speaker-bracket controls open and close a name; ruby
start, ruby-text start and ruby end toggle a suppression flag so the reading never reaches the
text; the space control emits nothing while that flag is set; and compound codes map one code
point onto several characters. That is a small program rather than a table, so it lives in the
profile directory beside the `profile.toml` that names it (D20), selected by its own encoding
label:

```toml
encoding = "decoder:decoder.py"     # alongside cp932, utf-16-le, table:charset.txt
```

Mechanisms (2) and (3) **compose; they do not compete.** The walk supplies control flow and
nothing else — every code→character mapping stays in `charset.txt`, its `overrides`, and the
compound map, which `decode.py` parses exactly as in (2) and hands to the module. WHY that seam:
data is validatable without executing anything, so keeping the whole table as data keeps the
reviewable part reviewable and confines the Python to the part that genuinely needs state. And
WHY in the profile rather than as a named-decoder registry inside `decode.py`: a builtin table of
per-game functions puts one game's control semantics permanently in the tool's own tree, which is
the arrangement Part 3 exists to avoid.

The label's path resolves against the profile directory under the same containment rule as every
other profile resource — relative, no `..`, no absolute (Part 2) — and the module is imported
**once at session start**, together with the charset tables, never once per line. A module that
will not import, or that exposes no `decode`, refuses the profile at load with the file and the
exception named, on the same principle as an unresolvable codec label: a typo must not surface as
a runtime mystery on the first line of dialogue. Each call then receives the raw payload as the
agent shipped it, the profile's parsed tables, and a context carrying the hook id, the encoding
label, and the validated geometry entries when the message had any.

```python
# profiles/<id>/decoder.py
def decode(payload: bytes, tables: Tables, ctx: DecodeContext) -> Decoded:
    """payload: raw bytes as shipped by the agent (u16 code array, for MAGES).
    tables:  the profile's parsed charset / compound tables.
    ctx:     hook id, encoding label, and the geometry entries when present.
    Returns Decoded(text=..., glyph_text=[...]) — glyph_text is per ENGINE glyph
    index, empty when the profile declares no geometry."""
```

One function, deliberately: pure, no I/O, no target access. Three rules:

- **It runs in the host process** — D19, nothing per-game runs inside the game. So a bug is a
  dropped line and a diagnostic, never a crashed game; and because assembly, dedup, geometry
  scaling and egress all sit outside it, it cannot bypass the D12 text-only fallback or the D16
  re-validation.
- **Per-glyph text is keyed on the engine glyph index**, never on the Python string index. Each
  `glyph_text` entry carries the index the engine gave, and the host joins it to the validated
  `geom.glyphs[]` on that index — never by position, never by counting characters — because
  compounds and ruby break the character↔glyph mapping in both directions (Part 6). The list is
  empty whenever the profile declares no geometry.
- **A raised exception costs one line and nothing more.** It is caught, logged once per hook with
  a running count (the report-once rule above), and that line is dropped with a diagnostic. It
  never takes the session down and never uninstalls the hook: a walk that trips on one
  pathological line usually handles the next one.

Agent's `NS_..._Tsukihime.js` is the reference for how much structure a single "string" argument
can hide, and the one thing not carried across from it is its re-read timers. What those were for
— typewriter animation (a delay control code with a zero argument means the line is still being
typed) and characters that arrive after the first parse — is not a decoding problem here, it is
stream assembly. `debounce` with `idle_ms` covers the per-glyph re-render; `accumulate` with
`idle_ms` covers the line that grows. One clock, one mechanism, host-side, testable on a fake
clock: no agent-side timer state to bound or expire, and no revision concept anywhere in v1, so a
consumer never has to un-display a line it already showed.

### Line assembly (`assemble.py`)

One state machine per stream, keyed `(hook_id, call_site)` — Textractor's `ctx`, Agent's
`module:$rva`, D9. There is no second context component: two logical streams that share a hook
id and a call site are one stream. Streams are created lazily on first event and filtered at
creation by the profile's allow/block lists, so a blocked call site costs one dict lookup, not
a buffer.

| `mode` | Semantics and timing | Agent equivalent |
| --- | --- | --- |
| `passthrough` | Commit every event immediately. No timer. | `0` |
| `debounce` | Each event resets an `idle_ms` timer and **replaces** the held value; commit the last one when the timer fires. For engines that re-render the whole line per glyph. | `N` |
| `accumulate` | Append (or prepend when `reverse = true`) in call order; commit on `idle_ms` quiet **or** `max_chars`; join with `separator`. | `"N+sep+"` / `"N-sep-"` |

Those three are the whole set. Per-glyph hooks: `accumulate`, `separator = ""`. Per-line hooks:
`separator = "\n"`, `dedupe_consecutive = true` (D10). Agent's first-and-last mode (`"N"`) is
not carried; `accumulate` plus `dedupe_consecutive` covers what it existed for. Nor is its
throttle mode (`-N`): suppressing every event of a burst after the first loses text, and
`debounce` produces the same one-line-per-burst result while keeping the final value.

**DBCS lead-byte pairing** is mandatory for `single_char` hooks on a legacy codepage (H-code
letters `A`/`B`, and every GDI-style per-glyph hook). If one byte arrives and a lead byte is
pending, decode the pair. If the byte is itself a lead byte for the declared codec, hold it and
emit nothing. Without this, every two-byte Japanese character arrives as two separate
replacement characters and the whole stream reads as mojibake. It lives host-side because the
host owns the codecs (D4); Python has no `IsDBCSLeadByteEx`, so the lead-byte set is derived
once per codec at load (for `cp932`: `0x81–0x9F`, `0xE0–0xFC`). A pending lead byte is dropped
with a counted diagnostic on flush or mode timeout — a stranded half-character must not poison
the next line.

**Consecutive-duplicate suppression** compares the incoming fragment against the previous one
only, inside a bounded window (last 8 fragments per stream). Never a global seen-set: repeated
identical dialogue is legitimate and GSM's global `code:x:y` fingerprint collapses it (D11).
The fingerprint is the decoded text, extended with the glyph run `[code:x:y …]` in the engine's
**logical** space when geometry is present — so the same words re-laid-out at a different
logical origin are a new event, not a duplicate. The client rect and the scale factors are
deliberately not in it: coordinates ship logical (Part 6), so a window resize with unchanged
dialogue produces no event at all and suppression never needs an escape hatch for one.

**Flush triggers** are the idle timer AND `max_chars` (default 3000, Textractor's
`maxBufferSize`). The size cap is what stops a runaway per-glyph hook from producing one
multi-megabyte "line" instead of a stuck buffer.

### Commit

```python
@dataclass(frozen=True)
class Line:
    seq: int              # monotonic per session, assigned at commit (egress order)
    profile_id: str
    hook_id: str
    call_site: str        # "game.exe+0x4970d"
    text: str
    encoding: str
    t_first_ms: float     # host monotonic clock at the stream's first event
    t_commit_ms: float
    wall_utc: str
    warnings: tuple[str, ...]     # decode/geometry diagnostics for THIS line
    geometry: Geometry | None     # None whenever the capability failed (D12)
    audio: AudioRef               # status: ready | pending | none
```

`seq` is assigned at commit, not at hook fire, because per-stream buffering means events and
commits are not in the same order; `seq` is the order a consumer sees.

Commit emits **exactly one** egress frame, and there is never a second frame about the same
line. Audio cannot always be finished by then: the capture window closes `tail_pad_ms` after the
stream's last event (D15), and trim plus encode follow. So the frame carries the clip's state at
frame-build time instead of waiting for it — `audio.url` is always the `/clip/{seq}` route
(Part 8) and `audio.status` says whether fetching it is worth anything:

| `status` | Meaning at frame-build time |
| --- | --- |
| `ready` | The clip was already cut and written. Happens whenever the stream's `idle_ms` alone exceeds `tail_pad_ms` plus encode — i.e. most `debounce`/`accumulate` streams |
| `pending` | The window is still open or still encoding. Always the case for `passthrough` streams |
| `none` | Audio is off (Part 7), or capture failed, or the window produced nothing above the gate |

A `pending` clip is resolved by polling `GET /clip/{seq}`: `200` with the clip, `202` while it is
still being cut, `404` otherwise. That includes a clip that later fails or is evicted — the host
keeps no per-sequence tombstones, so a poll loop needs its own bound. Text never waits on audio,
and that property is carried by the `status` field rather than by a follow-up frame, because a
follow-up frame forces every consumer to hold mutable per-line state to attach it to.

### Backpressure and bounds

| Cap | Default | On breach |
| --- | --- | --- |
| Scrollback lines held in memory | 1000 lines / 8 MiB | Drop oldest, counted once per minute |
| Pending buffer per stream | `max_chars` 3000 | Force-commit and warn |
| Live streams per session | 64 | Refuse new stream creation, log the rejected call site once |
| Pending audio clips | 32 clips / 64 MiB | Drop oldest; a later `GET /clip/{seq}` answers `404` |
| Unacked sends per WebSocket client | 256 frames | Drop oldest frames for that client only, counted warning |
| Diagnostics per `(stream, reason)` | 1 + counter | Suppress, increment |

The extraction path never awaits a client. A slow or hung WebSocket consumer gets its own queue
trimmed; it cannot stall the Frida message queue or stretch the idle timers, which would silently
change every line boundary in the session. The scrollback cap is Textractor's
`maxHistorySize` — it exists because unbounded scrollback was a real filed bug there, and it is
on the expensive-mistakes list: fine in a ten-minute test, fatal in a four-hour reading session
on a per-glyph hook.

---

## Part 6 — Text coordinates: what is possible, and the three tiers

Yes — exact text plus per-glyph rectangles, with no OCR, is possible, and it has already been done. GameSentenceMiner's MAGES hook reads STEINS;GATE's own post-layout glyph arrays out of process memory and emits per-glyph boxes that are trusted well enough to make the OCR engine skip loading entirely (`mages-ocrless-hook-analysis.md`, Stages 5, 10, 13). But coordinates are not free the way text is, and that asymmetry is the thing to internalise before designing around them. Text is generic: one AGTH H-code or one memory hook works on a game nobody has ever reverse-engineered, because a pointer, a length, and an encoding label are the whole recipe. Coordinates require one of two things a string pointer cannot give you — either the engine keeps a per-glyph layout array in plain memory that someone has located *for that exact build*, or the game draws through an OS text API whose call arguments carry a position. Most modern visual novels render dialogue as sprites from their own font atlas through Direct3D, satisfying neither. So beehook always ships text and *sometimes* ships coordinates, declared per profile, and a game with no geometry declared emits no boxes rather than inventing them.

### The three tiers at a glance

| Tier | Coordinate quality | Text exactness | Coordinate space you land in | Per-game RE cost | Works on |
|---|---|---|---|---|---|
| **0 — none** | none | exact | n/a | zero | everything a text hook reaches |
| **1 — API-derived** | per-call origin or line rect; per-glyph if the engine draws glyph-by-glyph | exact (same bytes the API got) | the DC's / render target's logical space — must be resolved, never assumed | low: identify which API and what the split value is | GDI, GDI+, Uniscribe, DirectWrite/D2D renderers |
| **2 — engine post-layout arrays** | per-glyph rectangles with the engine's own word wrap | exact, plus engine control codes (ruby, speaker) | engine-internal logical canvas; scaled at render time | high: signatures + data RVAs + charset, per build, hash-pinned | one engine family per profile (MAGES-class) |

Tier 1 and Tier 2 are not mutually exclusive for a given game: an engine can keep post-layout glyph arrays for dialogue while drawing a menu, choice list, or debug overlay through GDI, and in principle one profile could take text plus per-glyph boxes from the arrays and cover the second surface with an API hook. **v1 declares exactly one tier per profile.** WHY: merging two coordinate spaces into one line record needs a per-line space tag and a reconciliation rule for overlapping boxes, and no consumer has asked for it yet.

### Tier 0 — none

The default, and always available. A memory hook or an AGTH `/H` code resolves a pointer from a stack/register slot, computes a length, and hands you bytes. That is the entire information content of the interception: **there is no geometry to be had from an H-code at any price**, because nothing in the call frame describes where the text will end up — layout happens later, in code the hook never sees. Tier 0 is not a degraded mode; it is the correct output for the large majority of profiles, and every beehook line is a valid Tier 0 line before any geometry is attached.

### Tier 1 — API-derived, generic-ish

The game draws text through an OS API, so the call arguments carry a position.

| Carrier | What it gives |
|---|---|
| `gdi32!TextOutW`, `ExtTextOutW` | draw origin `(x, y)` in the DC's logical units; `ExtTextOutW` may also carry an inter-character spacing array |
| `user32!DrawTextW`, `DrawTextExW` | a bounding `RECT` for the whole draw, not per glyph (its `DT_CALCRECT` form is a measurement call, not a draw) |
| `gdi32!GetTextExtentPoint32W` | measured extent of a run — size only, no origin |
| `gdi32!GetTextExtentExPointW` | measured extent **plus per-character partial widths** — the one GDI measurement call that yields per-glyph advances |
| `gdiplus!GdipDrawString` | a layout `RectF` plus the `GpGraphics` handle |
| `gdiplus!GdipMeasureString`, `GdipMeasureCharacterRanges` | measured bounding box / per-range boxes |
| Direct2D `ID2D1RenderTarget::DrawText` | a layout rect plus the text format |
| Direct2D `ID2D1RenderTarget::DrawTextLayout` | an origin plus an `IDWriteTextLayout` whose metrics can be queried for line and cluster boxes (exact method and struct names to be verified against the SDK during implementation) |

DirectWrite/Direct2D is where most current Windows text rendering happens and Textractor covers none of it (`building-a-text-hooker.md`, "What to build differently"), so a DirectWrite tier is a real differentiator rather than a reimplementation.

Traps, each with the failure it causes:

- **The numbers are in the DC's logical space, not client pixels.** Mapping mode and window/viewport origin must be read from the DC and applied; assuming `MM_TEXT` with a zero origin puts boxes in the wrong place on any game that scales through GDI.
- **The DC may be an offscreen surface** later blitted, scaled, or composited. Coordinates then describe a bitmap, not the window; a profile must declare the surface relationship or claim no coordinates at all.
- **Output is per-glyph on most engines** (`textractor-architecture.md`: the GDI fallback delivers one character per call, so word and line structure is reconstructed from DBCS pairing and a flush timer). Geometry needs the same line assembly as text — a box per callback is not a line.
- **The `hDC` / render-target pointer must be the stream split value.** Without it, HUD, name plate, and backlog text drawn to different surfaces interleave into one stream, and the assembled line boxes are a union of unrelated draws.

Verdict: cheap and broad *where it applies*. A game that composites glyph quads from its own atlas through Direct3D touches none of these APIs, and Tier 1 yields nothing for it — not bad coordinates, none.

### Tier 2 — engine post-layout glyph arrays

The MAGES-class case, and the only tier that gives clean per-glyph boxes carrying the engine's own word wrap.

**Tier 2 does not require injection.** Once the arrays are located and hash-pinned, the host can read them directly with `ReadProcessMemory` and resolve the module base from outside the process — no agent, no hook, no possibility of crashing the game (D21, and the milestone that does this first is in Part 9). Two things are lost by reading rather than hooking, and both matter:

- **The measurement-vs-displayed discriminator is a function argument**, so a poller cannot see it. The substitute is geometric — a measurement pass puts its coordinates near the origin — and it is weaker, so it must be proven live across choices, backlog, phone-mail and menus rather than dialogue alone.
- **Reads are not atomic.** `ReadProcessMemory` gives no consistency guarantee and does not stop the target, so a read can interleave with an engine write and yield a line that is half of one layout and half of the next. Part 9 specifies the seqlock, whole-array-read, and suspend-as-last-resort mitigations, and flags that a seqlock is only sound if the engine writes the count *after* the contents — unverified for MAGES.

Hooking the layout function instead buys back the discriminator and exact timing. Both routes read the same arrays through the same validation, so a profile can move from one to the other without changing its geometry declaration.

#### Hook after layout, not at the string parse

The parser runs before final positions exist; only the layout step assigns `(x, y)` and metrics (`mages-ocrless-hook-analysis.md`, "Engine model"). Hooking the parse gets you text with an empty or stale coordinate array.

GSM's shipped shape, which beehook copies: hook the **inner per-line** layout function, correlate it to an open text-build on the same thread, and emit on the return whose glyph-end index covers the final glyph.

```js
const count = rva(cfg.memory.codeCountRva).readU32();
if (count === 0 || glyphEnd + 1 < count) return;   // not the last line yet
```

WHY the inner function and not the outer caller the RE handoff originally recommended: the inner call's arguments hand you per-line glyph ranges for free, and the completion gate removes any dependency on correctly identifying the outer caller — the handoff notes this is the pattern that ported cleanly.

**The layout hook does not send a geometry frame.** It fills the pending build's `geom` object, and the hook's single `text` message carries it; the agent emits at most one `send` per event, and the agent→host message set is exactly `ready`, `text`, `diag`. So the geometry payload has no hook id, sequence, or timestamp of its own — those belong to the parent `text` message, and correlation is by construction rather than by matching two frames after the fact. WHY: a separate geometry frame reintroduces exactly the correlation and ordering problem the same-thread completion gate exists to avoid, and makes a text-only fallback a race instead of a branch.

#### The parallel arrays

Per-build facts behind a hash pin, never constants. MAGES/STEINS;GATE as the worked example:

| Array | Contents | Element | Stride | Observed RVA (this build only) |
|---|---|---|---|---|
| glyph count | entries laid out | `uint32` | — | `0x12F51B4` |
| codes | glyph index or control | `uint16` | 2 | `0x12F51B8` |
| metrics | four fields (below) | `int32` ×4 | 16 | `0x12F8098` |
| positions | `x` then `y` | `int32` ×2, **signed** | 8 | `0x12FFD98` |
| render scale | live logical→client scale X, Y | `float32` | — | `0x121DC28` / `0x121DC2C` |
| flags (observed, unused) | line/control state used by wrapping | `uint8` | 1 | `0x1304BB8` |

Engine capacity appeared to be 2,000 glyphs; observed counts were far smaller.

#### Metric semantics matter

| Offset | Meaning |
|---|---|
| `+0x00` | base glyph width (from the character-width table) |
| `+0x04` | font size |
| `+0x08` | effective horizontal advance (used by wrapping and coordinate generation) |
| `+0x0C` | glyph height |

GSM reads `+0x08` as width, i.e. **advance boxes**, not tight ink boxes. Advance boxes tile without gaps and are what a consumer highlighting words or mapping a click to a character wants; `+0x00` gives tighter ink extents and is what a consumer cropping an image wants. The profile declares which field is the width source; switching is a one-field change, guessing is a silent one-tier quality regression.

#### Reading rules

- **Read coordinates signed.** Glyphs legitimately sit at negative logical coordinates during layout; an unsigned read turns `x = -8` into ~4.29e9 and the bounds check then rejects an entirely valid line.
- **Clamp every count** against the profile's declared maximum *before* allocating or reading. An uninitialised or mid-write count is the difference between one dropped event and a multi-megabyte read of arbitrary memory.
- **Bounds-check every entry** on arrival at the host, because the values came from another process's memory: index range, code range, `|x|`/`|y|` ceiling, and a width/height ceiling. Out of range → drop the geometry, emit the diagnostic, keep the text.

#### The measurement-vs-displayed discriminator

Engines run a measurement pass whose coordinates sit near the origin. On MAGES two independent discriminators were observed — the text builder's mode argument (`0` displayed, `1` measurement) and the outer layout function's first argument (`0` real, `9` measurement) — and the shipped filter accepts only mode `0`. This filter is per-game, must be derived from live evidence, and must be proven across choices, backlog/history, phone-mail screens, and menus, not just plain dialogue. WHY: a discriminator tuned on dialogue alone typically admits the backlog's measurement pass, which emits boxes at `(0, 0)` for text the player is not reading.

#### Text vs. geometry split

The authoritative text and the geometry are deliberately **not** the same string.

- Text includes what the decoder inserts — speaker brackets, spaces, ruby base text with readings dropped.
- Geometry includes only entries with `width > 0 && height > 0`. Controls get no box. So `【` and `】` exist in the text and never receive an invented rectangle.

Consequently: **a Python string index is not the engine glyph index.** Compound glyphs (one PUA code → several characters) and ruby break the mapping in both directions. Never derive a glyph index by counting characters; carry the engine index on every glyph record and join on it.

#### Line grouping

Recover lines from the flat glyph array by comparing each glyph's vertical centre against the current group's:

```text
tolerance = max(4, min(group_height, glyph_height) * 0.4)
```

Within tolerance → same line; otherwise open a new one, recording a union rect plus the glyph index range. WHY from the glyphs and not from a fixed-height textbox: four consecutive Auto-mode events produced union heights of 32, 164, 32, and 82 at the same origin — any fixed-height assumption is wrong for three of the four.

### The logical canvas — the biggest trap

The engine authors its UI on an internal canvas and scales at render time, so raw glyph coordinates are **not** client pixels. Observed:

```text
client 1920x1080, engine scale 1.5 x 1.5  ->  logical space 1280x720
raw glyph (161, 522)                      ->  client ~= (242, 783)
client 1280x720,  engine scale 1.0 x 1.0  ->  logical == client, 1:1
```

Two structural defences, both load-bearing:

1. **The agent ships the raw live measurement only** — client width/height from `GetClientRect` plus the two live scale floats — and the host derives `logical = round(client / scale)`. The agent computes no coordinate space, exactly as it decodes no text.
2. **The profile schema has no coordinate width or height field and no fixed-resolution provider.** A bare window-client claim is structurally impossible to express, so nobody can accidentally declare `1280x720` as a constant and ship a hook that only works at one resolution.

Validation rule: **test at two client sizes.** At the engine's native size the render scale is exactly 1.0, logical maps 1:1 to client pixels, and a coordinate-space bug is invisible. `GetClientRect` alone never proves the space.

For engines that centre a fixed-aspect viewport:

```text
scale     = min(clientW / engineW, clientH / engineH)
viewportW = engineW * scale ;  viewportH = engineH * scale
offsetX   = (clientW - viewportW) / 2 ;  offsetY = (clientH - viewportH) / 2
```

Engines that stretch non-uniformly need independent X and Y scales kept end to end; collapsing to a single scale factor skews every box vertically at non-native aspect ratios.

### The coordinate transform chain

```text
1. engine logical      raw (x, y, w, h)          needs: nothing (this is what is cached)
2. client pixels       * (clientW/logicalW, clientH/logicalH)
                                                 needs: the current client rect
3. screen              + client origin           needs: ClientToScreen / client physical geometry
4. monitor-relative %  - monitor origin, / monitor size
                                                 needs: the monitor the window is on
```

Design rule: **cache step 1, never step 3 or 4.** A window move or resize then re-derives the whole chain from the current client rect with no re-hook, no re-capture, and no re-decode — which is exactly why GSM's reprocess path works on a moved window.

The dependency this creates is on resolving *the right* window. GSM's `findMainWindow` takes the first visible top-level window owned by the process, so a splash screen, launcher, or auxiliary window yields the wrong client rect (and, on the advance path, receives the synthetic click). beehook resolves the window per profile: prefer the window that owns the rendering surface / foreground window for the process, require a minimum client area, allow a profile-declared class or title filter, and re-resolve on each event rather than caching an HWND — a cached HWND survives the splash window's destruction as a stale handle.

### Output shapes and wire placement

The exact pinned contract, fixtures, provenance boundary, and downstream file plan live in
`docs/coordinate-contract.md`. The short rule is: **emit both forms in one frame**.

**1. Native `gsm_text_geometry_v1`**, preserved at `beehook.geometry`:

```json
"beehook": {
  "geometry": {
    "schema": "gsm_text_geometry_v1",
    "coordinateSpace": { "kind": "engine-logical", "width": 1280, "height": 720 },
    "bounds": { "x": 161, "y": 522, "width": 840, "height": 32 },
    "lines": [ { "bounds": {"x":161,"y":522,"width":840,"height":32},
                 "glyphStart": 0, "glyphEnd": 27 } ],
    "glyphs": [ { "engineIndex": 0, "text": "と", "x": 161, "y": 522,
                  "width": 32, "height": 32 } ],
    "producer": { "kind": "engine-hook", "version": 1,
                  "integrationId": "<profile id>" }
  }
}
```

These spellings match GSM's current public native geometry vocabulary. `lines[]` has no text;
its half-open `glyphStart`/`glyphEnd` indexes `glyphs[]`, not `sentence`. There is no `exact`
field in the current schema. The envelope's `sentence` remains authoritative and can differ from
the concatenated glyph texts because controls, speaker brackets, spaces, compounds, and ruby do
not have a one-character/one-box mapping.

**2. A top-level `dict_from_ocr` containing `gsm_overlay_coords_v1`**, so GSM's existing generic
WebSocket listener consumes the precomputed coordinates without modification:

```json
"dict_from_ocr": {
  "schema": "gsm_overlay_coords_v1",
  "coordinate_space": { "source_width": 1280, "source_height": 720,
                        "mode": "source_content" },
  "lines": [ { "text": "…",
               "bounding_rect": {"x1":161,"y1":522,"x2":1001,"y2":522,
                                  "x3":1001,"y3":554,"x4":161,"y4":554},
               "words": [ { "text": "と", "bounding_rect": {
                 "x1":161,"y1":522,"x2":193,"y2":522,
                 "x3":193,"y3":554,"x4":161,"y4":554} } ] } ],
  "producer": { "kind": "engine-hook", "version": 1,
                "integrationId": "<profile id>" },
  "bypass_ocr": true
}
```

Rectangles are four explicit corners clockwise from top-left. GSM's generic listener reads
`dict_from_ocr` at the frame's top level; nesting it only under `beehook` would require a GSM
change and silently fall back to OCR today. The forced bypass checks `schema`, `bypass_ocr`,
`producer.kind`, `producer.version`, and a non-empty `producer.integrationId` together. Positive
`source_width`/`source_height`, non-empty lines/words, and valid rectangles are additionally
required for useful projection. Golden fixtures are
`docs/fixtures/gsm-text-geometry-v1.json` and
`docs/fixtures/gsm-overlay-coords-v1.json`.

If exact per-glyph text/boxes are unavailable, emit one exact line-level word or omit geometry.
Do not proportionally fabricate glyph boxes: neither frozen v1 schema has an `exact` discriminator
with which to label an estimate.

### Dedup, sequencing, and repeated lines

GSM's fingerprint is per-glyph `code:x:y` joined, held in one global seen-set, and carries neither the build sequence nor the coordinate space. Documented consequences: two consecutive identical dialogue lines at the same position collapse into one event, and a resize-only layout update is suppressed because width, height, client size, and render scale are absent from the key.

beehook's rule: fingerprint over `{sequence, coordinate_space, per-glyph code:x:y:w:h}`; compare only against a **bounded window of recent events** (small N, time-expired), never a global set. WHY the bounded window is the load-bearing part: a global seen-set makes legitimately repeated dialogue unminable, and the failure is invisible — the line simply never arrives.

Resize with unchanged dialogue → **nothing is emitted.** WHY "nothing" is the correct answer here rather than a dropped update: coordinates ship in the engine's logical space, so the consumer already holds everything it needs and re-derives client and screen positions from the current client rect (steps 2–4 of the transform chain) with no new event, no re-hook, and no re-decode. Emitting again would duplicate the sentence in the backlog, the mining queue, and the statistics because the player dragged a window. v1 has no way to say "same line, new geometry" — there is no revision field in the line record or in the egress envelope, and exactly one frame per committed line, forever — and with logical coordinates it needs no such thing. The second GSM consequence above is therefore moot for beehook; the first is the one that is fatal, and the bounded window is what fixes it.

### What is genuinely not possible, or not worth it

- **Engines that compute glyph positions in registers and draw immediately**, keeping no array: there is nothing to read. Tier 2 is unavailable; Tier 1 is the only route, and only if the draw goes through an OS API.
- **Direct3D draw-call interception** — a documented dead end, not an unexplored option. GSM located a D3DX9 sprite-vtable candidate, hooked it, and received **no draw calls during correlated text events**; the probe script is kept in-tree as the record. Worth revisiting only for a game that exposes no layout state at all after its text parser, since the layout array is earlier, semantically meaningful, and already positional.
- **Broad writable-memory scans** to find the arrays: a full scan of a real game's writable address space timed out. Scan the main module's executable (`r-x`) ranges only, asynchronously, in bounded chunks.
- **Static disassembly of a packed executable**: on-disk bytes around the live RVAs did not resemble the live instructions. Signatures must be derived from the live process, and must match exactly once; data RVAs stay hash-pinned because they cannot be signature-derived.
- **OCR is not the fallback for a Tier 0 game.** beehook emits no coordinates rather than guessing them, and a consumer that wants OCR already has one — the thing beehook exists to replace is precisely the screen-region scrape.

### How you know the coordinates are right

The oracle is **debug rectangles rendered over a captured frame**, compared against glyph origins visually, at two client sizes. OCR rectangles are a rough cross-check and explicitly not the oracle — they disagree with correct boxes often enough to send you chasing a non-bug.

To claim Tier 2, a profile must record: executable identity and SHA-256; the resolved signature offsets with a uniqueness assertion; the exact decoded text of a captured line; the raw coordinate measurement *and* the derived logical space; per-line bounds; glyph count; first and last glyph boxes; and an alignment screenshot with debug rectangles — **all of it at two different client sizes**, one of them non-native.

### The `[geometry]` profile block

```toml
[geometry]
tier = 2                       # 0 | 1 | 2 ; absent == 0, and 0 is a valid shipping state
width_source = "advance"       # "advance" (tiling boxes) | "ink" (tight boxes)

# Tier 2 only. RVAs are valid solely for the hashes pinned in [target].
[geometry.memory]
count_rva     = "0x12F51B4"
codes_rva     = "0x12F51B8"
metrics_rva   = "0x12F8098"
metric_stride = 16
positions_rva   = "0x12FFD98"
position_stride = 8
max_glyphs    = 2000           # clamp before any allocation or read
positions_signed = true        # negative x is legitimate mid-layout

# Live scale, never a stored width/height. No fixed-resolution provider exists.
[geometry.coordinate_space]
provider    = "window-client-over-memory-scale"
scale_x_rva = "0x121DC28"
scale_y_rva = "0x121DC2C"
# letterbox = true             # adds the centred-viewport offset formula

[geometry.capture]
accepted_modes = [0]           # displayed pass only; derived from live evidence

# Tier 1 alternative:
# [geometry.api]
# carrier  = "d2d.DrawTextLayout"   # or gdi.ExtTextOutW, gdiplus.GdipDrawString, ...
# split_on = "render_target"        # hDC / render-target pointer; without it surfaces interleave
# surface  = "window"               # "offscreen" => declare the blit relationship or claim no coords
```

`[geometry.coordinate_space].provider` is the one enum worth keeping, because it names a mechanism whose alternatives the schema deliberately cannot express: there is no field for a stored coordinate width or height and no fixed-resolution provider to select, so the only way to describe a coordinate space is to point at live scale state.

CI can validate none of the rest — it can only check that the block parses, that no width/height or fixed-resolution field is present, and that RVAs are accompanied by a hash pin. Everything that determines whether the boxes land on the glyphs is a live fact, which is why evidence captured at two client sizes is a submission requirement rather than a recommendation.

---

## Part 7 — Audio: per-line voice capture

### Why per-process loopback

| Option | Fidelity | Isolated from other apps | Isolated from BGM/SFX | Per-game work | Dependencies |
|---|---|---|---|---|---|
| **Process-tree loopback (WASAPI)** | exact post-mix PCM the game submitted | yes | no | none | in-tree helper `.exe`; Windows build floor |
| Device loopback (WASAPI) | exact post-mix PCM of the whole endpoint | **no** — Discord, browser, notifications bleed in | no | none | none (works on all supported Windows) |
| Hook the engine audio API (XAudio2 / FMOD / Wwise) | exact pre-mix per-voice buffers | yes | **yes** | high — signature + ABI per engine, per version | none, but large code |
| Extract the voice asset from the game archive | original encoded file, perfect | yes | **yes** | very high — archive format, naming, line→voice-id map | per-engine unpackers |
| External recorder (OBS replay buffer) | re-encoded, whatever the scene captures | only if an app-audio source is configured | no | none | OBS + websocket plugin + user setup |

D15: process-tree loopback, with device loopback as an explicitly-degraded fallback that says so in the diagnostic. What the rejected options would have bought: the engine-API hook buys BGM-free voice and exact start/stop instants — that is the v2 "voice-hook tier" below, and it costs a second per-game discovery effort on top of the text hook; asset extraction buys a clean reusable file plus a speaker id, and costs a per-engine unpacker; OBS buys video, which v1 does not deliver, and makes a second application mandatory for a feature that is supposed to degrade to nothing.

### The native helper — `native/beehook-audio/`

One C++ translation unit, statically linked, no third-party libraries, no files, no sockets. It activates a process-loopback capture client for a target pid, pumps the WASAPI capture buffer, and writes the interleaved frames to stdout until stdin closes. All policy (windowing, trimming, encoding) is Python's; the helper has no idea what a line is. It is a separate process rather than a Python C extension so a crash or a hang in COM/WASAPI cannot take the host down — the host just sees EOF and reports "audio unavailable" while text keeps flowing (D12).

```
beehook-audio.exe --pid <n> [--tree|--no-tree] [--rate 44100] [--channels 2] [--include-render]
stdout  raw interleaved PCM, s16le, no header, no framing
stderr  NDJSON, one object per line: {"event":"format",...} | {"event":"log",...} | {"event":"fatal",...}
stdin   control channel: any close/EOF = stop, flush, exit 0. Host kills after a 2 s grace.
```

The FIRST stderr line is always `{"event":"format","rate":44100,"channels":2,"bits":16}`; the host waits at most 2000 ms for it and otherwise declares audio unavailable. WHY a declared format instead of a documented constant: the process-loopback virtual device does not support format negotiation the way a real endpoint does, so the helper opens an explicit `WAVEFORMATEX` and the host must believe the helper, not a hard-coded assumption.

| Exit | Meaning |
|---|---|
| 0 | clean stop (stdin EOF) |
| 2 | bad arguments |
| 3 | target pid does not exist / exited before activation |
| 4 | process loopback unsupported on this OS build |
| 5 | activation or capture failed (HRESULT in the `fatal` object) |
| 6 | stdout write failed (host gone) |

Mechanism: `ActivateAudioInterfaceAsync` against the process-loopback virtual device id, with `AUDIOCLIENT_ACTIVATION_PARAMS` selecting process-loopback and **include process tree** — launchers (Steam wrappers, `*_launcher.exe`, config dialogs that `CreateProcess` the real game) mean the pid beehook attached to is frequently not the pid that owns the audio session, and tree mode makes that a non-issue. Exact constant, struct, and interface names, and the minimum Windows build that supports this activation path, must be verified against Microsoft's ApplicationLoopback sample during implementation (Microsoft's docs cite a Windows 10 20348-era floor; treat the number as unverified until the helper builds and runs).

### The ring buffer — `src/beehook/audio/ring.py`

Preallocated `bytearray` of `RING_SECONDS × rate × channels × 2`, one writer thread draining the helper's stdout in frame-aligned chunks, many readers cutting by absolute frame index. Fixed 60 s, s16le, whatever `rate`/`channels` the helper declared (≈10 MB at 44.1 kHz stereo).

The clock is `frames_written`, a monotonic 64-bit count of frames accepted into the ring — the audio stream's own sample count, **not** wall-clock and never `time.time()`. Wall-clock line timestamps map onto it through a single anchor `(frames_written, perf_counter)` re-stamped on every chunk:

```python
frame_at(t) = anchor_frames + round((t - anchor_time) * rate)   # clamped to the live span
live_span   = [frames_written - capacity_frames, frames_written]
```

Commit timestamps in `assemble.py` (Part 5) are `time.perf_counter()` for exactly this reason; `time.time()` appears only in the human-readable envelope field. WHY: an NTP step or a DST-adjacent clock correction silently offsets every clip by seconds with no error anywhere.

| Condition | Detection | Response |
|---|---|---|
| Gap in delivery (game silent, stream stalls) | chunk's anchor implies more elapsed time than frames delivered, by > 30 ms | writer inserts that many zero frames ahead of the chunk so the sample clock stays wall-aligned; `padded_frames` counter surfaced by `doctor` (whether the API already pads silent periods must be verified against the sample) |
| Clock drift | implied rate over a trailing 10 s window differs from nominal by > 2% | `audio.clock_drift` warning, re-anchor; clips keep being produced |
| Helper restart | writer sees EOF, respawns | `epoch += 1`, ring cleared, `audio.helper_restart` warning. A window whose start frame lies in a prior epoch yields NO audio — never splice epochs, or a line gets a clip from a different scene |
| Window no longer in the ring | requested start < `live_span[0]` | `audio.window_evicted` diagnostic, no audio |

### Windowing and trimming — `src/beehook/audio/trim.py`

Text egress never waits, and there is exactly one egress frame per committed line (G2). On commit of line *N* at `t_N` the line ships immediately carrying `beehook.audio = { url, status: "pending", … }`; a cutter task resolves the window afterwards and writes the file under that same url. The `status` field, not a second frame, is what keeps text off the audio critical path.

```
start = max(t_N - head_pad_ms, t_(N-1))                          # never reach into the previous line's voice
end   = min(t_(N+1), t_N + max_clip_ms)                          # whichever bound arrives first
cut when frames_written >= frame_at(end) + tail_pad_ms × rate    # let the ring fill past `end`
```

The cut trigger is a comparison on the sample clock, not on wall time, so a stalled or padded stream delays the cut instead of producing a short clip.

Trimming operates on 20 ms frames of peak dBFS, head and tail only — interior quiet is never removed, because a natural pause mid-line is part of the delivery. Hysteresis: the clip opens at the first frame ≥ `OPEN_DB`, closes only after `CLOSE_HOLD_MS` continuously below `CLOSE_DB`, and `KEEP_MS` of the trimmed silence is retained on each side so the attack is not clipped. A single threshold would chatter open and closed on breath noise; the open/close pair plus the hold time is the whole mechanism.

Settings — the complete `[audio]` surface, five knobs, host-global:

| Setting | Default | Note |
|---|---|---|
| `enabled` | `true` | the only field a profile's `[audio]` block may contain; a profile setting it `false` wins over the host default |
| `head_pad_ms` | 150 | voice sometimes leads the text hook by a frame or two |
| `tail_pad_ms` | 400 | grace for the ring to fill past `end` |
| `max_clip_ms` | 20000 | long monologues; also bounds the cutter's wait |
| `min_clip_ms` | 250 | below this after trimming, attach NOTHING |

Constants in `ring.py` / `trim.py` / `encode.py`, **not settings**:

| Constant | Value | Module |
|---|---|---|
| `RING_SECONDS` | 60 | `ring.py` |
| `FRAME_MS` | 20 | `trim.py` |
| `OPEN_DB` / `CLOSE_DB` | −40 / −50 dBFS | `trim.py` |
| `CLOSE_HOLD_MS` | 300 | `trim.py` |
| `KEEP_MS` | 50 | `trim.py` |
| `OPUS_BITRATE` | 32 kb/s | `encode.py` |
| `RETAIN_CLIPS` / `RETAIN_BYTES` / `RETAIN_DAYS` | 500 / 500 MB / 7 | `encode.py` |

WHY the split: the five settings are all timing relative to a line, which varies by game and by how fast the player clicks. Every constant above is a property of the silence detector, the encoder, or the disk — changing one without re-measuring against recorded material produces worse clips, so it belongs in code where a change is reviewed and tested, not in a config file where it is guessed.

`min_clip_ms` is the rule that matters: a clip of silence is worse than no clip, because it looks like a working feature. Unvoiced lines therefore normally resolve to `status: "none"`, not a 4-second sample of room tone.

### Encoding and delivery — `src/beehook/audio/encode.py`

Opus in an Ogg container (`.opus`) when `ffmpeg` is on PATH — smallest at speech bitrates, and already accepted by Anki/AnkiConnect and every browser. Without `ffmpeg`, write a RIFF WAV with the stdlib `wave` module: zero dependencies, always available, and a missing encoder must never cost the line its audio.

```
%LOCALAPPDATA%\beehook\sessions\<session-id>\audio\<seq:06d>.opus     # session-id = ISO start stamp + pid
GET /clip/{seq}                                                       # the wire route; no session id in it
```

Naming is keyed on the line's own sequence number, so a consumer that saw the line can name the file without a second lookup. The session id partitions the on-disk tree only — the HTTP route is `seq` alone, because the running host serves exactly one session and a session id in the path would be a second thing to get wrong (G3).

| Code | Meaning |
|---|---|
| `200` | clip ready, body is the file |
| `202` | cutter has not finished this window yet — poll again |
| `404` | anything else: never existed, cutter failed, or retention deleted it |

`pending` is a promise the cutter can fail to keep, and `404` is how that failure is reported. A consumer polls until `200` or `404`; there is no code that means "gone but once existed", because distinguishing eviction from failure would require keeping per-sequence bookkeeping alive for the whole session to serve no decision a consumer can act on differently. Retention is a fixed sweep — most recent `RETAIN_CLIPS` clips or `RETAIN_BYTES`, whichever binds first, evicting by ascending sequence, plus deletion of session directories older than `RETAIN_DAYS` at startup.

Consumers get BOTH a local path and the HTTP url in `beehook.audio` (canonical field list in Part 8). WHY both: a same-box miner should copy the file with no HTTP round trip and no re-encode, while a consumer in WSL, a container, or a browser tab has no usable filesystem path. `duration_ms` is null while `status` is `"pending"`, since the trimmed length is not known until the cut runs.

### Failure modes

| Mode | Detection | Behaviour | Message |
|---|---|---|---|
| Helper missing | `beehook-audio.exe` not next to the package / not on PATH | audio disabled for the session; every line ships `status: "none"`, line still delivered | `audio disabled: beehook-audio.exe not found; text capture unaffected` |
| OS too old | helper exit 4 | fall back to device loopback if configured, else disable and ship `status: "none"` | `process loopback unsupported on this build; falling back to DEVICE loopback — the clip will contain all audio on this device` |
| Target silent | ring gap-fill only, every clip below `min_clip_ms` | line ships `"pending"`, resolves to a `404` poll; one summary warning per 20 lines | `no audio from pid <n> for 20 lines; is the game muted or using a different device?` |
| Game has no voice acting | same signature as above | same | same warning; suggest `[audio] enabled = false` in the profile |
| Device changed mid-session | helper exit 5 or EOF, then re-activation fails | retry twice with backoff, then disable audio; `epoch` bumped so no clip straddles the change. Lines already shipped `"pending"` whose window is in the dead epoch answer `404`; lines committed after the disable ship `"none"` | `audio device changed; capture restarted (clips for the last line may be missing)` |
| Encoder missing | `ffmpeg` not resolvable | WAV instead of Opus, once per session; `status` still resolves `"ready"` | `ffmpeg not found; writing WAV (larger files)` |
| Disk full | `OSError` on write | audio disabled for the session, retention sweep runs once; in-flight `"pending"` lines answer `404`, later lines ship `"none"` | `audio write failed (<errno>); audio disabled, text capture unaffected` |
| Helper crashed | non-zero exit / EOF with data pending | respawn (max 3 times per 60 s), new epoch, ring cleared; windows in the prior epoch answer `404` | `audio helper exited (<code>); restarted` / after 3: `audio disabled` |

The invariant across every row: `"none"` is chosen at commit time when the host already knows no clip is coming, `"pending"` means the cutter was scheduled, and a `404` on the poll is a `"pending"` that did not survive. Either way the decoded line was on the wire before the cutter ran, so no audio failure can suppress text (D12).

### Known limitations

This is a timing heuristic keyed on the text hook, not a hook on the audio path. BGM and sound effects that overlap the voice are inside the clip, and there is no way to remove them from a post-mix stream. Lines advanced faster than `tail_pad_ms` produce overlapping windows — the `t_(N-1)` start clamp keeps the previous line's voice out of line *N*'s clip, but a fast-clicked line still ends up with a fragment. Unvoiced lines yield whatever ambience was playing, which `min_clip_ms` converts to "no audio" only when the ambience is genuinely quiet.

A later voice-hook tier — profile-declared, alongside the text hooks, using the same `Interceptor.attach` primitive on the engine's voice-playback entry point — would give an exact start instant, an exact stop instant, and often a voice-file identifier, which removes the padding guesses and lets the clip be cut to the voice rather than to the text timing. It is deferred because it doubles the per-game reverse-engineering cost (a second signature, per engine, per build) for a quality delta that only matters on the subset of lines where BGM is loud, and because it is worth nothing until the loopback path, the ring clock, and the trimming defaults have been validated on real games.

---

## Part 8 — Egress contracts

### The WebSocket envelope

One frame per committed line, forever — JSON text frame, broadcast to every connected client.
The outer four keys preserve Agent's `libWebSocket.js` meanings. GSM compatibility adds the one
top-level `dict_from_ocr` key; every non-compatibility beehook field lives under `beehook`.

```jsonc
{
  // --- base: Agent-compatible, byte-for-byte same semantics ---
  "process_path": "D:\\games\\ChaosHead\\chaoshead.exe", // full target path
  "id": "chaoshead.exe",                                 // target id (Agent.setTargetID)
  "sentence": "「……ここは、どこだ？」",                     // authoritative decoded text
  "type": "copyText",                                    // the only value beehook ever emits

  // --- compatibility metadata consumed directly by GSM's generic WS listener ---
  "dict_from_ocr": { /* optional gsm_overlay_coords_v1; Part 6 */ },

  // --- beehook-native additive object, ignorable in its entirety ---
  "beehook": {
    "v": 1,
    "seq": 1487,                              // monotonic per session, 1-based
    "profile_id": "mages-chaos-head-steam",   // or "hcode" for an ad-hoc /H code
    "hook_id": "text_builder",
    "call_site": "chaoshead.exe+0x47d80",     // stream identity, ASLR-independent
    "captured_at": 1755100800123,             // ms epoch, first fragment of the line
    "committed_at": 1755100800471,            // ms epoch, assembly flush
    "assembly": { "mode": "accumulate", "parts": 27 },
    "encoding": "mages-charset",              // codec name or profile charset id
    "diagnostics": ["geometry: scale read failed, text only"],
    "audio": { /* optional, see below */ },
    "geometry": { /* optional, see below */ }
  }
}
```

| Field | Type | Notes |
|---|---|---|
| `process_path` | string | Full path of the attached executable. Agent semantics. |
| `id` | string | Target identifier. Defaults to the executable basename. |
| `sentence` | string | The committed line after assembly + dedup. Never prefixed with hook name or identity tuple — Textractor's log projection does that in its *UI*, not on the wire. |
| `type` | `"copyText"` | The only value. `"translate"` is Agent's MT reply type; beehook never emits it (D14). There is no second frame type and no amend frame — one frame per committed line is the whole contract. |
| `beehook.v` | int | Presence of `beehook.v` is how a consumer detects beehook. |
| `beehook.seq` | int | Key for `GET /clip/{seq}`. |
| `beehook.call_site` | string | `module+0xRVA`. `null` when the descriptor has no return-address identity. |
| `beehook.diagnostics` | string[] | Non-fatal degradations for *this* line. Empty array is the normal case. Presence never implies the text is bad (D12). |

**Compatibility rule.** A consumer that knows only the four base keys must work unchanged
against beehook with zero configuration and ignore extras. beehook may never repurpose a base key,
change its type, or stuff structured data into `sentence`. Top-level `dict_from_ocr` is the one
reserved compatibility extension because GSM's current generic WebSocket listener reads the
precomputed overlay payload there; nesting it only under `beehook` does not work without changing
GSM. Every non-compatibility beehook concept goes inside `beehook`.

### Versioning and evolution

| Rule | Consequence |
|---|---|
| Detect by `beehook.v` presence | No handshake, no capability negotiation, works on the first frame. |
| Add fields freely inside `beehook` | Adding a key is not a version bump. |
| Never change a field's type or meaning | Rename instead: add the new key, keep the old one emitting the old meaning for one release, then drop it. |
| `beehook.v` bumps only if the *container* shape changes | Expect it to stay `1`. |
| Unknown field, outbound → inbound | Consumers must ignore unknown keys. Documented, not enforced. |
| Unknown inbound frame | Host ignores it and logs one diagnostic per frame `type`, never disconnects. Agent's `{"type":"translate",...}` request is explicitly ignored — no MT in v1. |
| Missing optional object | `audio`/`geometry` are absent, not `null`, when unavailable. |

### The geometry object

Present only when the profile declares the capability (D13) and the read succeeded. It is the
egress projection of the `geom` object the agent attaches to the line's `text` message — never a
message of its own, so a consumer that ignores `beehook.geometry` sees an ordinary text frame.

| Field | Type | Notes |
|---|---|---|
| `schema` | `"gsm_text_geometry_v1"` | The pinned native compatibility vocabulary; independently produced. |
| `coordinateSpace` | object | `{kind:"engine-logical",width,height}`, derived per event from live client size and render scale. Never read as fixed dimensions from a profile. |
| `bounds` | object | `{x,y,width,height}`, the union of all glyph rects. |
| `lines[]` | array | One entry per rendered line: `bounds` and a half-open `glyphStart`/`glyphEnd` range into `glyphs[]`. It has no `text` field. |
| `glyphs[]` | array | Per glyph: `engineIndex`, optional exact `text`, `x`, `y`, `width`, `height`. |
| `producer` | object | `{kind:"engine-hook",version:1,integrationId}`. Exact casing is part of the contract. |

`lines[]` is not speculative structure: the `gsm_overlay_coords_v1` adapter that lets
GameSentenceMiner's overlay bypass OCR requires lines each containing words, so line grouping has
a real consumer in v1. Part 6 owns the full schema, the availability tiers, the provenance
markers, the transform chain, and the adapter's output shape; this part fixes only where the
object sits in the envelope.

A window resize with unchanged dialogue emits nothing. Coordinates ship in the engine's logical
space, so a consumer re-derives screen positions from the current client rect with no new event,
no re-hook, and no re-decode. There is no revision concept in v1.

Two traps the envelope shape does not protect a consumer from (detail in Part 6):

- **Not every character in `sentence` gets a rectangle.** Speaker brackets (`【`, `】`), inserted
  spaces, and any glyph with `width <= 0 || height <= 0` are in the authoritative text and absent from
  `glyphs`. Never invent a rectangle to make the counts line up. Corollary: the concatenation of
  `glyphs[].text` is a *different string* from `sentence`, deliberately.
- **The glyph index is the engine's, not a string offset.** Compound glyphs (one engine code
  expanding to several characters) and ruby break the mapping. A consumer must not slice
  `sentence` by a glyph index or by `glyphStart`/`glyphEnd`; those index `glyphs[]` only.

### The audio object

```jsonc
"audio": {
  "url": "http://127.0.0.1:6923/clip/1487",       // GET it; 200 ready, 202 pending
  "status": "ready",                              // ready | pending | none
  "format": "opus",
  "duration_ms": 2140,
  "window": { "start_ms": -1800, "end_ms": 340 }, // slice actually cut, rel. captured_at
  "trimmed": true
}
```

| `status` | Meaning |
|---|---|
| `ready` | The body exists now. `GET /clip/{seq}` returns `200`. |
| `pending` | Capture or encode is still in flight. The consumer polls `url` until it returns `200`; it returns `202` meanwhile. |
| `none` | No clip for this line — audio disabled, an all-silent window, or a failed capture. `url`, `format`, `duration_ms`, `window` and `trimmed` are absent. |

The text frame never waits for audio, and that property is preserved by `status` rather than by a
second frame: an `audio_ready` follow-up would double the frame count, force every consumer to
implement correlation, and reintroduce the ordering questions that one-frame-per-line exists to
avoid. Polling one route is strictly cheaper for both sides.

`window` is the ring-buffer slice actually cut, relative to `captured_at`, after padding — not the
requested window, so a clip truncated by a short buffer is visible rather than silently short.
`trimmed` says whether silence removal moved the boundaries, because a consumer building Anki
cards needs to know the clip is not the raw window. Capture mechanics, padding, and the
device-loopback fallback are Part 7; when the fallback is in use the clip may contain other
applications' audio and that fact appears as a `beehook.diagnostics` entry on every affected line.

### Clipboard egress

Host configuration, **off by default**, enabled with `--clipboard`. It is not a per-hook or
per-profile field — the clipboard is one piece of machine-global state, so the decision to write to
it belongs to the person running the host, not to a profile they downloaded. Writes `sentence`
exactly: the authoritative text, not the geometry line text (which omits brackets and spaces).

- One write per commit, coalesced within a 200 ms window (module constant): a pending write is
  *replaced*, not queued, so the clipboard converges on the newest line rather than replaying a
  backlog.
- Retry on failure 3 times with 20/40/80 ms backoff — Textractor does exactly this because another
  process may hold the clipboard — then drop the write and emit a diagnostic. The clipboard never
  blocks or fails a commit (D12).
- Honest caveat: the clipboard is global machine state with a single owner. A clipboard manager,
  Textractor's own `WM_CLIPBOARDUPDATE` capture, or another hooker will fight beehook for it, and
  Agent's browser-engine path uses `SetClipboardData` as an *IPC channel* — so a
  clipboard-monitoring consumer plus beehook clipboard writes can form a feedback loop. This is why
  the WebSocket is the primary egress and the clipboard is a compatibility shim.

### The HTTP surface

One server, one port, WebSocket upgrade on `/ws`, and exactly two routes. (Default port is
beehook's own setting; the Agent doc documents the port as renderer-supplied `{host, port}` and
names no default, so the value GSM expects must be verified before release.)

| Route | Returns | Must NOT expose |
|---|---|---|
| `GET /status` | `{"ok":true,"version":"…","uptime_ms":…}` plus attached pid, exe basename, profile id, hook ids, per-hook commit counts, audio helper state. Usable as a liveness probe with no target attached. | Resolved absolute addresses, RVAs, signature patterns, charset contents. Those are the ingredients of a hook descriptor. |
| `GET /clip/{seq}` | `200` with the audio body and correct `Content-Type` when ready; `202` with an empty body while pending; `404` otherwise. | No path parameter, ever: `seq` is an integer looked up in an in-memory map; no filesystem path is joined from request input. No session id in the route — that lives in the on-disk path only. |

`404` covers unknown, never-captured and evicted sequences alike, without distinguishing them: a
`410` plus eviction bookkeeping would buy a consumer nothing it can act on and costs a second
lifetime to keep correct.

Reconnect replay is deliberately not offered in v1 — no `/lines`, no ring buffer of past envelopes;
the host scrollback is the only line history, and a client that misses frames while disconnected has
missed them.

Also not in v1: no route that creates, edits, or arms a hook; no `/api/translate`; no `/api/ocr`;
no overlay static files; no `/healthz` (folded into `/status`). Agent has the first four; beehook's
D14 scope drops them.

### Bind address and access control

Bind is hard-coded `127.0.0.1` for both WS and HTTP. The trust argument is the one the source docs
make about Textractor's null DACLs: every IPC object is created world-accessible, so any local
process can open the pipe and submit a `HookParam` carrying an arbitrary `address` — which is
arbitrary read and patch inside the attached game. A hook descriptor is inherently a capability, so
*any* remotely reachable route that accepts one is a remote arbitrary-memory primitive.

v1's mitigation is structural, not cryptographic, and it is the real defence: **the network surface
accepts no hook descriptor at all.** Hooks arrive only from the CLI, a profile on disk, or an H-code
typed locally. There is no dangerous route to protect, so there is no token to leak, no
non-loopback mode to misconfigure, and no auth code path to get wrong.

Not defended against in v1: any local user on the machine can connect to loopback and read every
line and every clip — loopback is not an authentication boundary, only a network one; no TLS; no
per-client authorization; and beehook does nothing to protect the game process from other software
on the box. Stated so nobody assumes otherwise.

---

## Part 9 — Build order and milestones

Thirteen milestones. Each is independently demonstrable, and each demo is uninterpretable until the
previous one is proven. The chain is deliberately narrow through M5 — identity, then descriptors,
then meaning, then the wire — because every later failure has to be attributable to one layer. It
stays narrow through M9 for a different reason: M6 through M9 are one acquisition path and one
game's profile grown in four provable steps, and splitting them is what keeps "the read is torn",
"the RVAs are stale", "the decoder is wrong" and "the coordinate space is wrong" distinguishable
from each other.

The order below follows D21. beehook has two acquisition paths and they do not have the same
requirements:

| | Reader (polling) | Hook (Frida) |
|---|---|---|
| Mechanism | `ReadProcessMemory` from the host process | `Interceptor.attach` inside an injected agent |
| Injection | none | required |
| Needs | a hash-pinned fixed-RVA array set | a resolvable code address |
| Sees | whatever is in the array at the moment it looks | every call, with arguments and a call site |
| Cannot | see text that never lands in a known array, or tell two identical consecutive lines apart | run where injection is blocked or refused |
| Can break the game | no | yes |
| First target | MAGES STEINS;GATE, text *and* per-glyph coordinates | every game nobody has profiled |

For the confirmed first target the reader alone yields exact text and exact per-glyph rectangles, so
it is the path that first produces real output and it lands first. The hook path is still the
architecture — H-codes are function hooks and cannot exist without it — but it is not on the critical
path to a working profile, and a blocked injection degrades the tool instead of breaking it.

```text
M1 skeleton + doctor + identity ─┬─ M3 descriptors + profile tooling ─ M4 decode + assemble ─ M5 egress
M2 synthetic target ─────────────┘                                                               │
   ┌─────────────────────────────────────────────────────────────────────────────────────────────┘
   └─ M6 reader + read consistency ─ M7 first profile: MAGES text ─ M8 decoder.py ─ M9 geometry ─┐
   ┌─────────────────────────────────────────────────────────────────────────────────────────────┘
   ├─ M10 audio ──────────────────────────────────────────┬─ M13 hardening
   │                                                      │
   └─ M11 hook path: agent + Interceptor ─ M12 H-code ────┘
      ▲ first milestone that injects anything; M7 already produced real text with nothing injected
```

### Where each milestone actually runs

Development is on Linux; the game and every live run are on Windows. That split maps exactly onto
the test tiers in Part 10 and it is worth stating once, because it sets the rhythm of everything
below. Every pure unit test — H-code round-trips, profile schema and prohibition checks, decoding
fixtures, line assembly on a fake clock, the reader's seqlock, retry and fingerprint-stability logic
behind an injectable read function, geometry sanitize and the logical-space derivation at scales
other than 1.0, audio windowing and gate hysteresis on synthetic PCM, the envelope golden — is 10.2,
needs no target process and no Frida, and runs on the Linux box. Everything else needs the Windows
machine: `synth.exe` is one MSVC build with no gcc equivalent, the integration suite in 10.3 uses
real `frida-python` against a real process, and every `doctor`, attach, `profiles test` and live
acceptance run is by definition on the game's platform. Taking Frida off the first-output path moves
none of that to Linux — `ReadProcessMemory`, `EnumProcessModulesEx` and `GetClientRect` are Win32, so
M6 onward is still a Windows session. What changes is that the session no longer puts code in the
game.

Practical consequence: each milestone below is written so its host-side logic lands and is tested on
Linux first, and the Windows session is a verification step with a stated demo rather than the place
the code gets written. M2 is what makes that possible at all — without a synthetic target, half of
these milestones would have no Linux-side test and the whole plan would collapse into "go poke the
game".

### M1 — Skeleton, `doctor`, and target identity

- **Build.** `pyproject.toml`; `cli.py` with `attach | hook | profiles | doctor`; config/cache dir
  resolution. `doctor` checks exactly what exists at M1: Python ≥ 3.11 (`tomllib`, so zero deps for
  profiles — D5), host arch and elevation, profile-catalog parse, and the `frida` import + version as
  a **WARN, not a FAIL**. WHY the demotion: v1's first acquisition path injects nothing (D21), so a
  box with a broken, blocked or absent Frida must still be a box that runs a polling profile —
  a hard failure here would make injection load-bearing for a feature that does not use it. Then
  `session.py`: process selection by name or pid, resolution of the executable's absolute path and
  architecture, and the SHA-256 of the whole file, which is the sole input to M3's hash gate. Attach
  is the only verb — the packed-target workflow is attach after the title screen, when the module is
  already unpacked — and `--spawn` is parsed and refused until M11, since spawning is a Frida
  capability (D2).
- **Files.** `pyproject.toml`, `src/beehook/cli.py`, `session.py`.
- **Demo (Windows).** `beehook doctor` on a clean Windows box: one row per check, PASS/WARN/FAIL,
  each FAIL carrying a remedy; nonzero exit only on hard failures, and an unusable Frida is not one
  of them. Then select a harmless process by name and by pid and print the resolved absolute path,
  architecture, and file SHA-256; the same process selected twice yields the same hash; a name
  matching two live processes refuses and prints both pids. Module base and size — previously the
  agent's first `ready` message — are not needed until M6 and land there, read from outside the
  process.
- **Bite.** Every check passes on the dev machine for the wrong reason (elevated shell, a stale
  `frida` on PATH). Print resolved absolute paths and versions, not "found". Elevation is asymmetric
  and it bites both acquisition paths identically: a non-elevated host can neither `OpenProcess` nor
  Frida-attach an elevated game, and both APIs report it as a generic permission error — name it
  explicitly here or field the bug report forever. Second bite: hash the file on disk, never the
  mapped image. STEINS;GATE unpacks itself, so the two differ, and only the on-disk bytes are
  reproducible across runs. Third bite: every later milestone adds its own `doctor` rows — port
  bindability at M5, the memory-read dependency and read probe at M6, audio helper and encoder at
  M10, injection at M11 — so each check lands with the component it probes and `doctor` never reports
  on something that does not exist yet.

### M2 — The synthetic target

- **Build.** `tests/synth/`, built to `synth.exe`, exactly as specified in Part 10, which owns it:
  the emitter set (`synth_*`), one MSVC build for x86 and x64, and SHA-256 regeneration as a build
  step. Nothing here restates it. `profiles/synth/profile.toml` pins the built hash.
- **Files.** `tests/synth/*`, `profiles/synth/profile.toml`.
- **Demo (Windows).** Run `synth.exe` standalone: it prints, to its own console, the exact sequence
  of lines and glyphs it is about to emit. That transcript is the golden file for M4, M6, M9, M11 and
  M13.
- **Why this is the highest-value hour in the project.** It is the regression suite for the entire
  extraction path — frame convention, offsets, array reads, decode, DBCS pairing, assembly, dedup,
  egress — and
  the only part of that path that runs without a game. More importantly it makes "is it my hook or
  my parser?" a decidable question instead of a debate, because ground truth is a file, not a
  screenshot. `building-a-text-hooker.md` lists it as testing item 1 and prices it at an hour.
- **Bite.** The optimizer will inline, constant-fold, and COMDAT-fold everything you need to stay
  distinct: `__declspec(noinline)`, `volatile` sinks, `/OPT:NOICF`, and verify by disassembling the
  shipped binary. Every rebuild changes the SHA-256 and trips the hash gate, so hash regeneration
  must be a build step — which is a free rehearsal of the profile-authoring workflow. A rebuild also
  moves the static glyph arrays M6 and M9 read, so the synthetic profile's array RVAs are emitted by
  that same build step and never typed in by hand. There is no gcc build of it to keep honest, so M2
  and everything downstream of it that spawns a process live on the Windows side; the portable
  pure-unit tier is what the Linux box gets instead.

### M3 — Descriptors, declarative resolution, profile loading, hash gate, and profile tooling

- **Build.** `hookspec.py`: descriptor (id, acquisition path, resolve = `export | signature | rva`,
  data source, deref chain, signed `entry_delta`, length rule, encoding label, capture filter,
  assembly config, call-site allow/block) plus its validator. One descriptor field names the
  acquisition path — a hook resolved inside the target, or an array read from outside it (D21) — and
  the same validator checks the reader kind's fields (array base RVA, element width, stride, count
  RVA, capacity clamp) against the same bounds table. WHY one field rather than two descriptor types:
  the validator, the log header, the evidence block and `--trace` all stay single-format, and a
  profile cannot request injection implicitly. `profile.py`: `tomllib` load, schema validation,
  relative-path containment (no `..`, no absolute — GSM's `support.ts` rule), the single schema rule
  (`schema ≤ SCHEMA_MAX` or refuse, naming both numbers), and selection by executable name +
  architecture + SHA-256 that must yield **exactly one** profile or refuse with a specific reason
  (D6), searching two ranks only: `%APPDATA%/beehook/profiles/<id>/` first, the installed package's
  `profiles/<id>/` second. Fixed data RVAs are dereferenced only behind a hash pin, and that rule
  does not soften for the reader: a fixed RVA with no matching pin is a refusal, not a warning,
  because a fixed RVA is a claim about one build and nothing else can check it. Then the local
  tooling, because a profile format nobody can author is not a format: `profiles new` (scaffold
  `[target]` identity and hash pin from a live process — process open plus a file hash, so it needs
  nothing injected — every `[meta]` field present and marked TODO), `profiles save` (serialise the
  session's working descriptors), `profiles validate`, `profiles test` (load the profile *directory*
  as an installed user would, attach, print the evidence block of Part 3), and `profiles which <id>`
  (which rank the loaded profile came from plus the SHA-256 of the loaded `profile.toml`, the same
  pair the session log header prints). `profiles save`'s other half — converting a resolved code
  address into a live-bytes signature — needs the scanner that resolves it and lands at M11; at M3 it
  serialises reader descriptors only.
- **Files.** `hookspec.py`, `profile.py`, `session.py`, `cli.py`, the synthetic profile.
- **Demo.** On Linux, the validator against a fixture set: every Part 2 prohibition rejected with a
  named error, a profile declaring `schema = 2` refused with both numbers printed, and a reader
  descriptor whose declared count could run its array past the capacity clamp rejected before any
  process is opened. On Windows, the hash-gate negatives against `synth.exe`, each printing a
  distinct reason and exiting nonzero — rebuilt target (hash mismatch), an RVA-only profile with no
  hash pin, two profiles matching the same hash. Then the authoring loop as far as it goes without an
  agent: `profiles new` → `profiles validate` → `profiles which synth` naming rank 2 and a hash, the
  same id dropped into `%APPDATA%`, and `which` flipping to rank 1 with a different hash. The two
  signature negatives — matching twice, matching zero times — genuinely need the agent's scanner and
  land with it at M11; nothing the reader does can stand in for them, because the reader never scans.
- **Bite.** The validated profile reaches the agent as exactly one prepended line —
  `globalThis.__BEEHOOK_CONFIG__ = <json>;`, GSM's `createInjectedPayloadSource` trick — so the
  agent reads no files and parses nothing untrusted (upholds D3); reader descriptors need none of
  that, because they never leave the host. Second bite: a signature that lands mid-function is
  corrected by the profile's signed `entry_delta` and by nothing else. No prologue byte table, no
  padding walk, no window search: a delta a human verified beats a heuristic, and an unverified delta
  is a refused hook. Third bite: signatures authored from on-disk bytes will not match a packed
  executable. STEINS;GATE unpacks itself and static disassembly around a live RVA yields garbage, so
  signatures must be lifted from live memory, and a zero-match failure must say so rather than just
  "not found". Fourth bite: `profiles save` must round-trip, and its oracle is M2's golden transcript
  — a saved profile that produces different output than the hand-written descriptor is a serialiser
  bug. That check runs for reader descriptors at M6, for hook descriptors at M11, and gains a second
  independent oracle in the H-code corpus at M12; do not wait for the last one. Fifth bite:
  precedence must be printable, because the failure users report is "it worked yesterday" after a
  rank-1 profile shadowed the shipped one, or the reverse.

### M4 — Decoding and line assembly

- **Build.** `decode.py`: bytes + label → `str` via `cp932` / `utf-16-le` / `utf-8`; charset-table
  path from `charset.txt` where an out-of-range index **raises** rather than emitting mojibake
  (GSM's `decodeCharacter`); a control-code walker for in-band control bytes; DBCS pairing for
  single-byte per-glyph hooks (pending lead byte, lead-byte test host-side). The label is a
  dispatcher, not an enum baked into call sites, because M8 adds one more label to it.
  `assemble.py`: the three D10 modes — `passthrough | debounce | accumulate` — with `idle_ms`,
  `separator`, `dedupe_consecutive`, `reverse`, `min_chars`, `max_chars`; consecutive-only dedup in
  a bounded window (D11); commit producing a line with sequence, stream identity, first-push and
  commit timestamps; a flush timer per stream; bounded buffer and bounded scrollback.
- **Files.** `decode.py`, `assemble.py`, `tests/`.
- **Demo.** On Linux, `pytest` replays the M2 transcript through all three modes on a fake clock and
  matches the golden file exactly — DBCS pair reassembled, per-glyph typewriter line accumulated,
  growing re-rendered line debounced to its final form, both consecutive identical lines surviving,
  measurement pass filtered out. The live leg of this demo — the same result against a running target
  — is the first thing M6 does with the reader, because assembly against a real clock needs a real
  event source and there is no acquisition path in the tool until then.
- **Bite.** Agent couples two behaviours: its accumulator drops consecutive duplicate fragments only
  when the separator is `"\n"`. Do not inherit the coupling — `dedupe_consecutive` is an independent
  flag, defaulted true for `separator = "\n"` and false for `""`. Second bite: `idle_ms` is the only
  mechanism for typewriter animation and late-arriving tails, so its fake-clock tests are
  load-bearing, not decoration — and they are load-bearing twice, because at M6 the idle window
  becomes the reader's only completion signal, standing in for a call the reader never sees. Third
  bite: a decode failure must emit a diagnostic plus the
  salvageable text, never swallow the line (D12); wrong encoding is the normal first outcome on a
  new game, and a silent drop makes it indistinguishable from a wrong hook. Fourth bite: the
  stateful walk a real engine needs is not this control-code walker. Keep `decode.py`'s walker to
  in-band control *bytes* and resist growing it into a per-engine state machine — that is what M8
  exists for, and the moment this file learns about ruby the profile boundary is gone.

### M5 — Egress: WebSocket, HTTP, clipboard

- **Build.** `egress.py`: WebSocket server broadcasting Agent's compatible prefix
  `{process_path, id, sentence, type}` with `type = "copyText"`, top-level `dict_from_ocr` when
  geometry is available (the location GSM's generic WebSocket listener already consumes), plus one
  additive `beehook` object carrying sequence, hook id, call site, timestamps, and later audio and
  native geometry (D14). Exactly one
  frame per committed line, forever: no amend frame, no second `type` value. HTTP surface is exactly
  two routes; `GET /status` lands here and `GET /clip/{seq}` lands with audio at M10. There is no
  `/lines` and no replay ring — the host scrollback is the only line history — and `/healthz` is
  folded into `/status`. Bind address is hard-coded `127.0.0.1`. Clipboard writer behind a
  `--clipboard` host flag, off by default. Bounded per-client queue, drop-oldest with a counted
  warning. `doctor` gains its port-bindability row here.
- **Files.** `egress.py`, `session.py`, `cli.py`.
- **Demo (Windows).** Point GameSentenceMiner's Agent text-hook engine at beehook and mine a card —
  a real consumer, not a hand-written test client. The line source is M2's transcript replayed
  through M4's assembler in-process, not a live target, because acquisition lands at M6; a real
  consumer mining a real card does not care where the line came from. Then two consumers at once.
  Then a consumer that knows nothing about the `beehook` key, proving it ignores the extra object.
  Then `--clipboard` on and off, showing the socket send is unaffected either way. The envelope-shape
  assertions themselves are a Linux unit test against a golden frame. The live-game consumer runs
  land at M7 for text and M9 for the overlay.
- **Bite.** Loopback is not an authentication boundary. Any local process, including a browser tab
  driven by a hostile page, can connect and read every line. beehook ships no token because a token
  in a config file that both endpoints read is theatre, not authentication; the honest statement is
  that the security model is "do not run this on a machine you share". Second bite: host/port
  defaults and whether the consumer expects to connect or be connected to must be confirmed against
  a live GSM install (exact default port to be verified). Envelope drift is unrecoverable once
  anyone depends on it: nothing new ever goes at the top level. Third bite: Windows clipboard access
  fails transiently while another process holds it — retry a bounded number of times and never let a
  clipboard failure suppress the socket send (D12).

### M6 — `reader.py`: external memory reads and read consistency

This milestone reverses an earlier decision to cut polling from v1. That cut was right when it was
made: polling had no consumer, and a compare-and-emit read on a timer with no call site is a strictly
worse hook than a hook. It is wrong now, because the first confirmed target keeps its laid-out glyphs
*and* their rectangles in fixed arrays, which makes the array read the primary feature rather than a
fallback (D21).

- **Build.** `src/beehook/reader.py`. `OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ)` by
  pid; module base, size and name from `EnumProcessModulesEx` + `GetModuleInformation`, which resolve
  from **outside** the process, so a 64-bit Python host gets a 32-bit WOW64 target's base with
  nothing injected; `VirtualQueryEx` to confirm the target range is committed and readable *before*
  each read — the outside-the-process analogue of the agent's `Process.findRangeByAddress`
  pre-check (D16), and the difference between a diagnostic and a partial read of whatever now lives
  at a stale RVA. `pymem` wraps that whole Win32 surface; the pinned version is a `doctor` row, and a
  direct `ctypes` binding against `kernel32`/`psapi` stays the documented fallback. WHY a wrapper: the
  psapi enumeration variant matters (see the bite) and a maintained wrapper that gets it right beats
  four hand-rolled `ctypes` signatures — but only if the version is pinned and printed, so a wrapper
  that changes which entry point it calls is a visible change and not a silent one. Reader descriptors
  are hash-pinned fixed RVAs only: no scan, no signature, no speculative deref. WHY: an unpinned read
  from outside would need range enumeration and protection handling the reader deliberately does not
  do, and the hash gate (M3, unchanged) is the only thing standing between a fixed RVA and plausible
  garbage.

  The poll loop runs on its own thread with a monotonic tick, default 60 Hz, and feeds `event_q` via
  `call_soon_threadsafe` exactly as the Frida callback thread does — it reuses the existing crossing
  rather than adding a third primitive to Part 1's threading table. Each cheap tick reads the count
  (`uint32`) and the code array and fingerprints them; the remaining arrays are read only when the
  fingerprint changes. That is two reads per idle tick and three to six on a change — a few hundred
  syscalls a second at 60 Hz, which is not a cost worth optimising against.

  Completion has no call to hang off, so it is derived: a fingerprint change starts or restarts the
  idle timer, and the line commits through `assemble.py`'s `debounce` mode when the fingerprint has
  been stable for `idle_ms` (M4). Stream identity stays (id, call site) with no new concept, because
  the reader's call site is the array's own module-relative RVA — `Game.exe+0x12F51B4` — so the log
  header, the evidence block and `--trace` keep one format across both acquisition paths (D9).

  **Read consistency is the substantive engineering here.** `ReadProcessMemory` offers no atomicity
  and the target is not suspended, so any read can interleave with an engine write and return half of
  one line and half of the next. Three mitigations, in order of preference:

  | Mitigation | Mechanism | Cost | Sound when |
  |---|---|---|---|
  | Seqlock | read count → read arrays → re-read count → retry on mismatch, bounded retries then drop with one diagnostic | one extra 4-byte read per pass | the engine writes the count **after** the array contents |
  | Whole-array reads | one `ReadProcessMemory` per array rather than per element; unpack host-side | none | always — but it only prevents *self-inflicted* interleaving |
  | Target suspension | `SuspendThread` over every thread of the pid, or undocumented `ntdll!NtSuspendProcess`, around the pass | visible hitching at 60 Hz, and it reintroduces the "can this break the game" risk polling exists to avoid | always, regardless of write order |

  Whole-array reads are unconditional. The seqlock is the default. Suspension is an opt-in flag, off
  by default, and a last resort.

  **The seqlock's precondition is unverified for MAGES.** Nothing in
  `docs/mages-ocrless-hook-analysis.md` records whether the glyph count is written before or after the
  glyph contents, and the seqlock is sound only in the second case. This has to be established live,
  and the tell is cheap: a torn read under a count-written-first engine produces a line whose tail is
  stale text from the previous line, visible in `--trace` and in a long session's transcript. If the
  count turns out to be written first, the fallbacks are suspension (correct, hitchy) or the hook path
  at M11 (correct, injected) — and both are worse than what this milestone assumes.

  Plausibility checks backstop what the seqlock cannot catch: count ≤ the declared capacity clamp,
  codes that decode without raising, and — from M9 — non-degenerate rectangles. The idle window does
  most of the work in practice, because a torn intermediate state is usually superseded by a clean
  read before the debounce fires; that is a mitigation, not a guarantee, and it is the reason the
  retry counter is logged rather than silent.
- **Files.** `src/beehook/reader.py`, `session.py`, `hookspec.py`, `profile.py`, `cli.py`,
  `profiles/synth/profile.toml`, `tests/`.
- **Demo.** On Linux, `pytest` against `reader.py` with an injectable read function: the seqlock
  retries on a mismatched count and gives up after N with exactly one diagnostic; a scripted tear —
  the fake reader rewrites the contents mid-pass — is caught rather than emitted; each array is read
  in exactly one call (assert the call count, which is the only way that property stays true); a count
  above the capacity clamp is refused; and the fingerprint harness on a fake clock commits exactly one
  line per change and nothing at all while the arrays are unchanged. Then, on Windows, attach by pid
  to `synth.exe` and read its static glyph arrays at their hash-pinned RVAs: print module base, size
  and arch for a 32-bit target from the 64-bit host, then the arrays, matching M2's printed transcript
  — with no agent loaded and `frida` uninstalled, and the target's own module list showing nothing
  injected. Then the live leg M4 deferred: the same three assembly modes against a real clock and a
  real event source. Then kill the host mid-poll: the target is unaffected, because nothing was ever
  put into it.
- **Bite.** `EnumProcessModules` from a 64-bit host against a WOW64 target returns nothing usable —
  `EnumProcessModulesEx` with `LIST_MODULES_ALL` (or `LIST_MODULES_32BIT`) is required, and `pymem`'s
  wrapper has to be *checked* to use it, because the failure presents as "module not found" against a
  game that is visibly running. Second bite: pointer width comes from the *target's* architecture, not
  the host's. A pointer read out of a 32-bit target is 4 bytes; unpack it as 8 and every deref lands
  in a different universe. Third bite: `ReadProcessMemory` signals a short read through
  `ERROR_PARTIAL_COPY` and `lpNumberOfBytesRead`. Check the count on every call and treat a short read
  as a failure — never as a short array, which decodes into a plausible truncated line. Fourth bite:
  the seqlock precondition above; it is the one thing in this milestone that cannot be settled on the
  Linux box. Fifth bite: a stale RVA reads whatever occupies that address now and decodes to
  believable nonsense, so the hash gate is load-bearing and `VirtualQueryEx` only catches the
  unmapped case. Sixth bite: the poll loop must never run on the asyncio commit path — a blocking
  `ReadProcessMemory` inside the loop stalls egress for every consumer, and the symptom is "the
  overlay lags" rather than "the reader is wrong".

### M7 — The first real profile: MAGES STEINS;GATE, text path

This is where beehook stops working only against a target it wrote itself, and it is the milestone
that first produces real output: exact dialogue out of a shipping game with nothing injected into it.
It is also the one milestone in the plan that is mostly **transcription plus live re-verification**
rather than discovery, because `docs/mages-ocrless-hook-analysis.md` records the internals of this
exact build. Treat the document as the source and the live session as the check, in that order — the
reverse wastes the advantage.

- **Build.** `profiles/mages-steins-gate-steam/profile.toml`: `[target]` naming `Game.exe`, arch
  `ia32`, and the hash pin; one reader descriptor set — the hash-pinned `count` (`uint32`) at
  `0x12F51B4` and the `uint16` code array at `0x12F51B8` (`+2i`), capacity 2000, clamped on every
  read; the encoding label `codes-u16le`; assembly mode `debounce` with an `idle_ms` long enough to
  outlast the engine's own write of one line. The metric and position arrays and the two scale floats
  stay declared nowhere until M9; the two signature-resolved code hooks and the completion gate stay
  declared nowhere until M11. `[meta]` starts at `status = "unverified"` and flips to `verified` only
  once `profiles test` has produced an evidence block.

  What the document already supplies, and what still has to come from a live session:

  | Already documented | Value | Must be re-established live |
  |---|---|---|
  | Target identity | `Game.exe`, x86 / Frida `ia32`, file version `1.0.0.1`, SHA-256 `cbbc5dab…b69e16`, Steam app `412830` | that the installed copy still hashes to it |
  | Code array | count `0x12F51B4` (`uint32`), codes `0x12F51B8` (`uint16` at `+2i`) | that both RVAs still point at the arrays for the pinned hash |
  | Capacity | 2000 glyphs, clamp every read | nothing |
  | Charset source | sc3tools — a 2895-entry flat table, 34 overrides, 22 compound entries | resolution into one shipped `charset.txt` (M8) |
  | Array write order | not recorded | whether the count is written **after** the glyph contents — this decides whether M6's seqlock is sound, and it is the first thing to check in this session |
  | Measurement pass | builder mode `1` lays out with coordinates near `(0,0)`; the discriminator is a hook argument | whether the measurement pass writes these same arrays, and whether the idle window absorbs it — the reader has no arguments to filter on |
  | Packed executable | on-disk bytes ≠ live instructions | irrelevant to the reader (the gate hashes the file on disk and the arrays are data), load-bearing at M11 |
  | Text-builder signature | `55 8b ec 81 ec 94 01 00 00 a1 ?? ?? ?? ?? 33 c5 89 45 fc 8b 45 18 8b 55 0c 53 56 8b 75 08`, observed at `+0x496A0` | at M11, not here |
  | Line-layout signature | `55 8b ec 81 ec f0 01 00 00 a1 ?? ?? ?? ?? 33 c5 89 45 fc 8b 45 08 8b 4d 20 53 8d 1c 40 c1 e3 04`, observed at `+0x48AE0` | at M11, not here |
  | Argument meanings | builder `args[1]` = capture mode, `args[2]` = style; layout `args[3]`/`args[4]` = glyph start/end | at M11, not here |
  | Completion gate | emit on the layout return where `glyphEnd + 1 >= count`, skip when `count == 0` | at M11, not here; the reader's equivalent is fingerprint change plus idle |

- **Files.** `profiles/mages-steins-gate-steam/profile.toml`, `reader.py`, `profile.py`,
  `hookspec.py`.
- **Demo (Windows).** `beehook profiles test --id mages-steins-gate-steam` against a running
  STEINS;GATE prints an evidence block where the hash matched and both array RVAs resolved and read,
  printed as `Game.exe+0x…`. Then, per dialogue event, the raw code array with its count: a 27-glyph
  line whose bracket controls appear as `0x8001`/`0x8002` and whose trailing entry is `0x8003`.
  Decoding through M4's flat-table path deliberately produces *nearly* right text and then raises on
  the first control code, naming the code it could not map — which is exactly the specification of M8,
  demonstrated rather than asserted. Then the whole chain: that line committed and broadcast to
  GameSentenceMiner over M5's socket, which is the first real line beehook has ever put on the wire.
  Then the negative: one nibble changed in the hash pin → refusal "unknown build", nothing read. Then
  the property that is easiest to lose later — the game's module list contains nothing of ours, and
  the run is observationally a debugger reading memory.
- **Bite.** The sharp one is **build drift**, and moving acquisition to the reader does not soften it
  by one bit. Every documented constant was captured against file version `1.0.0.1` and that SHA-256,
  and the array RVAs the reader depends on are hash-pinned constants whose *values* the document
  records without recording the method that found them. If Steam has shipped an update, M7 stops
  being transcription and becomes discovery, with only the RE toolkit shape (probe / scan /
  disassemble / find-callers / trace-text-conversion) to work from. So hash first, before reading
  anything else in the profile. Second bite: the reader cannot tell two identical consecutive lines
  apart, because the arrays do not change between them — a repeat that is legitimate dialogue (D11)
  reads as no event at all. There is no fix inside the polling path; the hook path at M11 sees the
  call and does not have the problem, and that limitation belongs in the profile's `[meta]` notes
  rather than in a heuristic. Third bite: the measurement pass. The documented discriminator is a hook
  argument and the reader has none, so if mode `1` writes these arrays the tell is a transient line
  positioned at `(0,0)` — which the text path cannot see at all and the geometry path at M9 can.
  Establish it live before trusting a long session. Fourth bite: the
  recorded dead ends are recorded so they are not repeated — D3D9 sprite-vtable interception was
  located, hooked, and received no draw calls during correlated text events; a broad writable-memory
  scan timed out against the game's address space; on-disk disassembly yields garbage. If drift forces
  discovery, scan `r-x` ranges of the main module, in bounded chunks.

### M8 — `decoder.py`: the SC3 codes, controls, ruby and compound walk

- **Build.** `decode.py` learns one more encoding label, `decoder:decoder.py`, dispatched exactly
  like `cp932` or `table:charset.txt`. The host imports `profiles/<id>/decoder.py` and calls its
  single pure function `decode(payload, tables, ctx) -> Decoded`; no I/O, no target access, no
  Frida. The profile directory grows `decoder.py`, `charset.txt` (the flat sc3tools table with the
  34 overrides already resolved into plain indices at author time), the compound map, and
  `NOTICE.md` naming sc3tools and its licence. The walk itself: `code & 0x8000 == 0` is a glyph and
  the value indexes the charset; `code & 0x8000 != 0` is a control with id `code & 0xff`. Controls
  acted on are `0x00` space (suppressed inside a ruby reading), `0x01` speaker start → `【` and set
  `inSpeaker`, `0x02` speaker end → `】` if `inSpeaker`, `0x09` ruby start (base text follows),
  `0x0a` ruby text start (reading follows, suppressed), `0x0b` ruby end. Every other control is
  consumed and ignored, including the trailing `0x8003`; the argument-taking controls
  `SetFontSize` (`0x0C`), `SetTopMargin` (`0x11`) and `SetLeftMargin` (`0x12`) have their two-byte
  arguments **skipped**, not decoded as glyphs. Compound expansion is applied by *character* after
  charset lookup, expanding ranges to one entry per code point at load. An out-of-range index
  raises. The return carries `text` plus `glyph_text[]` keyed on engine glyph index, empty until M9
  declares geometry.
- **Files.** `decode.py`, `profiles/mages-steins-gate-steam/{decoder.py,charset.txt,NOTICE.md}`,
  `tests/`.
- **Demo.** On Linux, `pytest` over the code arrays recorded at M7 → the exact expected sentences,
  including `とんでもない大物か、とんでもないバカかのどちらかだな。` at 27 glyphs, plus fixtures for a
  compound code expanding to two characters and a charset index past the table raising. Then, on
  Windows, live over M6's reader and still with nothing injected: exact decoded dialogue matching what
  is on screen for three cases — a plain line, a speaker-tagged line where `【` and `】` appear in the
  text, and a ruby line where the base text is kept and the reading appears nowhere in the output. A
  decoder that raises on a torn array is indistinguishable here from a decoder that is wrong, so run
  it against the fixtures first and the game second. Then delete `decoder.py` from the directory:
  the profile refuses to load naming the missing file, instead of silently falling back to the flat
  table that produced M7's wrong output.
- **Bite.** The two `0x8000` conventions look contradictory and are not. The sc3tools override table
  is keyed in the SC3 **file-format** convention, where character codes carry the high bit and
  controls are small values, so its index is `code - 0x8000`; the **runtime** arrays use the
  inverted convention, where a bare value is a glyph index and `0x8000` marks a control. The two
  never meet only because the overrides are resolved to plain charset indices at load time, before
  any runtime code is seen. "Fixing" either one without knowing that breaks 34 characters silently.
  Second bite: compounds are keyed by character, not by code, and one code can expand to several
  characters (`[E01F]=キタ`, `[E094]=ｷﾞ`, plus ranges). That is precisely why `glyph_text` is keyed on
  **engine glyph index** and never on Python string index — compounds break the mapping forwards and
  suppressed ruby breaks it backwards, and a consumer that assumed string indices draws boxes on the
  wrong characters. Third bite: controls get no glyph box. `【` and `】` belong to the authoritative
  text and must never receive an invented rectangle, so the text string and the geometry glyph list
  are deliberately different lengths *and* deliberately different strings. Freeze that here or M9
  inherits an off-by-N that only shows up on speaker-tagged lines. Fourth bite: this is arbitrary
  Python in the host process, so a bug is a dropped line and a diagnostic, never a crashed game —
  but only if the exception is caught at the call site, reported once per hook rather than per call,
  and structurally unable to bypass the D12 text fallback or the D16 re-validation, both of which
  sit outside it.

### M9 — Geometry, one profile, two client sizes

Geometry sits here, three milestones after the first profile rather than at the end of the plan,
because the first target is a Tier 2 geometry target from day one and its arrays are already
documented — and because the reader that reads its code array reads its rectangles with the same call
shape. Waiting would mean shipping a text-only tool against a game whose per-glyph rectangles are
sitting in plain memory eight bytes apart.

- **Build.** The profile's optional `[geometry]` block per Part 6 (D13): `tier = 2`,
  `width_source = "advance"`, the metrics array at `0x12F8098` with stride 16 (four `int32`) and the
  positions array at `0x12FFD98` with stride 8 (`int32 x` then `int32 y`), `positions_signed = true`,
  `max_glyphs = 2000`, and the two live scale addresses `0x121DC28` / `0x121DC2C`. The metric record
  is read as `+0x08` (effective advance) for width and `+0x0C` for height; `+0x00` is base ink width
  and is what `width_source = "ink"` would select. The reader reads all four arrays and both scale
  floats **inside the same seqlock-validated pass as the code array** (M6), reads x/y **signed**, and
  the whole pass is what one committed line is derived from. WHY one pass: text from read N paired with
  rectangles from read N+1 draws boxes on the wrong glyphs and presents as a broken transform, so the
  fingerprint that gates the commit covers every array that ships together. Client size comes from
  `GetClientRect` on the target's top-level window, found from outside by `EnumWindows` filtered on
  `GetWindowThreadProcessId` — no injection (D21). The host derives `logical = round(client / scale)`
  bounded to 1..16384, groups glyphs into lines by vertical centre with
  `tolerance = max(4, min(group_h, glyph_h) * 0.4)`, keeps only glyphs with `width > 0 && height > 0`,
  and emits `bounds` plus `lines[]` with glyph index ranges. Both output shapes ship: the native
  block and the `gsm_overlay_coords_v1` adapter. Geometry is never its own frame and carries no
  sequence, key, or timestamp of its own, on either acquisition path; the hook path's
  completion-gated snapshot of these same arrays lands at M11.
- **Files.** `reader.py`, `geometry.py`, `gsm_compat.py`, `hookspec.py`, `profile.py`,
  `egress.py`, `src/beehook/schema/{gsm_text_geometry_v1,gsm_overlay_coords_v1}.json`,
  `tests/{test_geometry,test_gsm_compat}.py`, and the two `tests/fixtures/` goldens copied from
  `docs/fixtures/`.
- **Demo.** On Linux, the transform and adapter unit tests: logical rects derived at scale 1.0, 1.5
  and 0.75; the tolerance formula against the synthetic target's static glyph arrays including a
  genuinely two-line box that must not merge; both golden fixtures exact; all five forced-bypass
  trust markers exact; positive source dimensions;
  and a fixture where the fake reader returns codes from one pass and positions from another, which
  must fail the commit with a diagnostic rather than fail an assertion. Then, on Windows, the demo
  that counts: STEINS;GATE at 1280x720 and 1920x1080, driving
  GameSentenceMiner's overlay through `gsm_overlay_coords_v1` so the overlay draws over live
  dialogue with OCR switched off — a real consumer, not a test client — with the logical rects
  identical at both sizes. The 1920x1080 run is the one that proves anything: at 1280x720 the engine
  scale is 1.0 and a coordinate-space bug is invisible (the documented "biggest trap"). Then resize
  the window with the dialogue unchanged: beehook emits nothing at all, and the overlay stays
  aligned because the consumer re-derives screen positions from the current client rect against the
  cached logical coordinates.
- **Bite.** Do not use OCR boxes as the correctness oracle — the source is explicit that they are a
  rough cross-check only; the throwaway debug renderer that draws rectangles over a captured frame
  lives under `tests/` and should be budgeted as a script, since no overlay ships from beehook (D14).
  Second bite: a resize must not produce a line, and on the reader this is nearly free — a resize does
  not touch the glyph arrays, so the fingerprint does not change and nothing commits. That is what
  makes it safe to leave the dedup fingerprint exactly as M4 defined it: coordinates ship in the
  engine's logical space, so there is no re-read, no re-decode, and no revision concept to invent.
  Emitting a resize as a new line was GSM's documented bug; the fix is not a richer fingerprint, it is
  not emitting. Third bite: the window handle is the reader's one piece of non-memory state, and a pid
  can own several top-level windows — a splash window, a hidden message-only window — so pick the
  visible one with a non-zero client rect, remember the handle, and re-resolve only when it goes away.
  A wrong window is a wrong scale, which is the same class of bug as the coordinate-space trap and
  just as invisible at 1280x720. Verify at a non-100% desktop scale factor before trusting the
  derivation, because the host's own DPI awareness must not change what `GetClientRect` reports for a
  non-DPI-aware target. Fourth bite: line
  grouping is not speculative work to be deferred — the `gsm_overlay_coords_v1` adapter requires
  `lines[]`, so the tolerance formula is on the v1 critical path. Fifth bite: the consumer-side
  bypass is all-or-nothing and silent. If `schema`, `bypass_ocr`, `producer.kind`,
  `producer.version`, or a non-empty `producer.integrationId` is wrong by one character, the forced
  bypass is lost; malformed or empty `coordinate_space.source_width/height`, lines, words, or
  rectangles separately makes projection unusable. Either can present as "geometry didn't help"
  rather than as a transport bug. Sixth bite: the documented union heights for four consecutive
  events were 32, 164
  and 82 — a fixed-height textbox assumption fits the first one and is wrong on the rest, which is
  why per-glyph and per-line boxes both ship and neither is derived from the other.

### M10 — Audio

- **Build.** `native/beehook-audio/` from Microsoft's ApplicationLoopback sample: process-tree
  loopback via `ActivateAudioInterfaceAsync` with `AUDIOCLIENT_ACTIVATION_PARAMS`, raw PCM to stdout
  behind a one-line format header (D15). `audio/ring.py` drains stdout on a thread into a
  fixed-duration ring keyed by monotonic time; `audio/trim.py` cuts the window and trims silence
  with a hysteresis gate; `audio/encode.py` encodes to the on-disk clip path (encoder dependency to
  be pinned when that file is written). `GET /clip/{seq}` serves it: `200` ready, `202` pending,
  `404` otherwise. The committed line's single frame carries
  `beehook.audio = { url, status: "ready" | "pending" | "none", … }`. Configuration is global and has
  exactly five knobs — `enabled`, `head_pad_ms`, `tail_pad_ms`, `max_clip_ms`, `min_clip_ms`; gate
  thresholds, hold time, frame size, bitrate and retention are module constants, and a profile's
  `[audio]` block contains `enabled` and nothing else. Device-level loopback fallback with the
  explicit all-audio warning. `doctor` gains its two rows here: `beehook-audio.exe` presence and
  `--probe` exit, and the encoder binary.
- **Files.** `native/beehook-audio/*`, `audio/{ring,trim,encode}.py`, `egress.py`, `cli.py`.
- **Demo.** On Linux, ring wraparound, window cut against `head_pad_ms`/`tail_pad_ms`, the two
  clamps, and gate hysteresis on synthetic PCM (sine with leading and trailing silence), all with no
  audio device present. On Windows, twenty consecutive lines from STEINS;GATE — reader-driven, with
  nothing injected, because audio hangs off commit timestamps and is indifferent to which acquisition
  path produced the line, which is also why it lands before the hook path rather than after it. The
  game is fully voiced: each clip contains that line's voice and no part of the next. The text frame
  for each line
  arrives before its clip finishes encoding, carrying `status: "pending"`, and the consumer's poll
  of `/clip/{seq}` flips `202` to `200`. Then delete the helper: every line still commits with
  `status: "none"`, one warning, and the two `doctor` rows at WARN while the exit stays zero — audio
  is never load-bearing (D12/D15). Then force the fallback and show the warning names the
  device-wide caveat.
- **Bite.** The commit timestamp is the *end* of the line; the voice began before it. Anchor the cut
  on the stream's first-push timestamp minus `head_pad_ms` — which is why `assemble.py` records it in
  M4. On a reader stream that timestamp is the tick that first saw the new fingerprint, so it lags the
  engine by at most one poll interval — 16 ms at 60 Hz, well inside any sane `head_pad_ms`, and the
  reason the poll rate does not need to be a per-profile knob. Second bite: `tail_pad_ms` must not
  delay the line. The frame ships immediately with
  `status: "pending"` and there is never a second frame for the same sequence; the `status` field is
  what keeps text from waiting on audio, and reintroducing a follow-up frame to "fix" a pending clip
  breaks the one-frame-per-line contract for every consumer. Third bite: a child process's stdout on
  Windows deadlocks the child if you stop draining it. Fourth bite: this is the only component the
  source documents say nothing about, so the exact `AUDIOCLIENT_ACTIVATION_PARAMS` behaviour on
  older Windows builds is a hardware question, not a reading question.

### M11 — The hook path: agent, readiness handshake, and descriptor-driven `Interceptor.attach`

The hook path is the architecture (D2, D7, D19) and it is not on the critical path to first output.
It lands here because this is where it becomes load-bearing: H-codes at M12 are function hooks and
cannot exist without it, and every game whose text never reaches a documented array needs it. By now
descriptors, decode, assembly, geometry, egress and audio have all been proven end to end against a
real game through the reader, so a failure in this milestone is attributable to injection and nothing
else — which is the whole reason it is worth doing last rather than first.

- **Build.** Five pieces, in this order. (a) Frida lifecycle in `session.py`: `frida.attach` as the
  default and `frida.spawn` + `resume` (D2) behind `--spawn`, `create_script(..., runtime="qjs")`,
  handlers for `script.on("message")` and `session.on("detached")` wired **before** `load()` (GSM's
  Stage-2 ordering), then await a `ready` message under a hard timeout (GSM uses 5000 ms) where a
  Frida `error` message also rejects readiness; `rpc.exports` `install | remove | status`; `dispose`
  calling `Interceptor.detachAll()`; clean detach on Ctrl-C. The agent's first `ready` carries module
  name/base/size, `Process.arch` and pointer size, which the reader has been resolving from outside
  since M6 — cross-check them against each other on the first attach, because two independent answers
  to the same question is a free correctness test nobody gets twice. (b) `agent/agent.js` with one
  hardcoded-RVA `Interceptor.attach` (D7) on `synth_line`: resolve the string pointer from an argument
  slot, clamp the length, validate the resolved address with `Process.findRangeByAddress` **before**
  reading (D16, the GSM payload's acknowledged gap), then one `text` message per call with the raw
  bytes as its binary payload — the agent never decodes (D4) and emits at most one `send` per event.
  Host prints hex, declared encoding label, byte length, and call site as `module+0xRVA` (D9). (c) The
  resolver: `Memory.scanSync` over `Process.enumerateRanges({protection: 'r-x'})` restricted to ranges
  intersecting the target module, deduped, throwing unless exactly one match survives (GSM's
  `findUniqueSignature`). Uniqueness is an invariant, not a tunable, so there is no field to relax it.
  Then `entry_delta` application and the other half of `profiles save` — converting each resolved code
  address into a live-bytes signature, refusing with the address if it cannot find one that matches
  exactly once. (d) MAGES' two documented code hooks as the same profile's *second* acquisition path:
  the text-builder signature `55 8b ec 81 ec 94 01 00 00 …` (observed `+0x496A0`), the line-layout
  signature `55 8b ec 81 ec f0 01 00 00 …` (observed `+0x48AE0`), builder `args[1]` capture mode with
  accepted modes `[0]`, layout `args[3]`/`args[4]` as glyph start/end, and the completion gate
  `glyphEnd + 1 >= count` skipping `count == 0`. (e) Degradation, which is the milestone's real
  contract: a `frida` import failure, a refused injection, a version mismatch or a readiness timeout
  fails **hook descriptors only**, one WARN per hook, while reader descriptors in the same profile keep
  committing lines (D21, D12). `doctor` gains its injection row here.
- **Files.** `agent/agent.js`, `session.py`, `cli.py`, `hookspec.py`,
  `profiles/mages-steins-gate-steam/profile.toml`, `tests/`.
- **Demo (Windows).** Host hexdump equals `synth.exe`'s printed transcript for every emission,
  including the two 1-byte frames of the split DBCS pair and the UTF-16LE line; the three call sites
  render as three distinct `synth.exe+0x…` values. This is the demo the reader genuinely cannot stand
  in for: the strings exist only for the duration of the call, so there is no array to poll and no
  fingerprint to diff. Then the same output with zero hardcoded addresses, plus three negatives each
  printing a distinct reason and exiting nonzero — a signature matching twice, one matching zero times,
  an `entry_delta` landing outside the module. Then `profiles save` against the synth session
  reproduces the hand-written descriptor's transcript byte for byte. Then STEINS;GATE with both paths
  enabled: for the same dialogue event the hook's captured code array is byte-identical to the
  reader's, at the same count — a cross-check no single-path design can perform, and the cheapest
  available proof that the seqlock is not silently returning torn data. Then block injection (a
  non-elevated host against an elevated game) and watch the reader-only run continue with one WARN.
- **Bite.** **Freeze and document the offset convention here.**
  `building-a-text-hooker.md`'s expensive mistake #2 is committing to a frame layout without
  documenting it, and M12 turns that convention into a published format that cannot change afterwards.
  The two milestones are adjacent for exactly that reason: land M11 without M12's corpus close behind
  and the convention gets re-litigated by the first published code that disagrees with it. beehook's
  advantage over a hand-written trampoline: `Interceptor` gives named `args[n]` and `this.context`, so
  the descriptor speaks in `arg0…argN` and `reg:ecx`, and AGTH's byte offsets are translated into that
  vocabulary host-side in `hcode.py`. Second bite: Frida delivers messages with and without a binary
  payload through the same callback — handle both or silently drop half the stream. Third bite: spawn
  leaves the process suspended until `resume()`; forget it and the game never draws, which reads as a
  hang, not a bug. Fourth bite: if readiness only times out and never inspects the Frida `error`
  message, a syntax error in `agent.js` looks identical to a missing hook; and teardown order is
  unload-then-detach with errors swallowed, because the target may already be gone. Fifth bite: two
  different measurement-vs-displayed discriminators are documented, on two different functions — the
  builder's `args[1]` and the *outer* layout function's first argument — and they are not the same
  observation. The profile uses the builder's; conflating them produces a filter that passes
  measurement passes at `(0,0)`. Sixth bite: do not hook the outer layout function `0x47D80` that the
  original handoff recommended. The pattern that ported cleanly is the inner per-line function plus a
  self-detected completion gate, because the inner function's arguments hand you per-line glyph ranges
  for free and the gate does not depend on identifying the outer caller. Seventh bite: injection is the
  first thing anti-tamper and AV notice, and it is now the only part of the tool that can crash a game
  — which is why the failure is per-hook and never per-session.

### M12 — H-code parser and ad-hoc `beehook hook`

H-codes sit after the first game and after the hook path, because the first game needs neither: its
addresses are documented, its descriptor is a hash-pinned array, and it never had to be hooked at all.
Their value arrives with the *second* game, and with every game that has a community code and no
documented arrays. Nothing is lost by the wait — the frame convention they calibrate against was
frozen at M11 and the oracle they calibrate with is M2, both of which are already done.

- **Build.** `hcode.py`: parse
  `/H{A|B|W|H|S|Q|V|M}[F][N][<][#][+] off[*d][:split[*d]]@addr[:module[:function]]` into a hookspec
  (D8); strip the leading `/` and everything from the second `/` onward, so real-world codes like
  `/HQN936#-c*C:C@4AA:gdi.dll:GetTextOutA /KF` parse; apply the AGTH register skew (`offset -= 4`
  when negative on parse, inverse on generate) calibrated against the M11 frame convention. The
  `:split[*deref]` field is parsed because published codes carry it, then discarded with
  `split ignored: not part of v1 stream identity` — stream identity is (hook id, call site) only —
  while the raw code is retained verbatim so round-tripping stays a fixed point. `/R{S|Q|V|M}` is
  recognised and refused with `polling not implemented in v1`, exactly the string Part 2 specifies.
  The refusal survives M6 and the reason changed underneath it: the machinery now exists, but an `/R`
  code hands over a bare address with no build identity, and a fixed RVA is only ever legal behind a
  matching hash pin (M3). Read the message as "`/R` codes are not implemented", not "beehook cannot
  read memory". `beehook hook "<code>" --name game.exe` runs with no profile.
- **Files.** `hcode.py`, `cli.py`, `tests/`.
- **Demo.** On Linux, round-trip parse → generate → parse is stable across the whole collected
  corpus, including codes carrying a `split` field; malformed codes are rejected rather than
  silently yielding `offset = 0`; an `/R` code prints the refusal and exits nonzero; the skew maps a
  known-good published code onto the intended register on both architectures. On Windows, three
  published community codes for games you own extract dialogue on first try, and `profiles save` on
  one of them produces a profile that reproduces the ad-hoc run byte for byte — the second oracle
  M3 was promised.
- **Bite.** The skew is empirical, not derivable — calibrate on one known-good published code, then
  never touch the convention again. Because beehook reads registers through `this.context` rather
  than a push frame, AGTH's negative offsets must be mapped to register names per architecture, and
  the x86 and x64 maps differ; build that mapping as a table with the M2 target as oracle. Second
  bite: recognising `/R` in order to refuse it costs three lines and prevents the worst outcome,
  which is an `/R` code falling through the `/H` grammar and producing a plausible hook at the wrong
  address. Third bite: discarding `split` must be loud. A user whose community code has a split
  field and who sees two streams collapse into one needs the log line to explain why.

### M13 — Hardening

- **Build.** Fault injection, on both acquisition paths. Hook path: a deliberately wrong offset, a
  doubly-matching signature, a zero-matching signature, an `entry_delta` that lands outside the
  module, a length field of `0xFFFFFFFF`. Reader path: a count above the capacity clamp, a stale RVA
  pointing at unmapped memory, a short read reported as `ERROR_PARTIAL_COPY`, a seqlock that never
  agrees, a target that exits mid-poll, a window handle that goes away. Both paths: a charset index
  past the table, a `decoder.py` that raises on every call, a coordinate of `2^31-1`. Each must yield
  one diagnostic, a live target, and either the line or nothing. Report once per hook or per array,
  not per call and never per tick. Host-side re-validation of every message field against an explicit
  bounds table (GSM's `sanitizeEngineHookMessage`, D16), applied to reader output too — it came out of
  another process's memory either way. Bounded, counted queues at every stage: agent → host,
  reader → host, host → assembler → each WebSocket client. A log-honesty pass where each failure names
  the check that failed and the next action, and a "what the user sees" pass over unknown hash,
  ambiguous signature, no text after 30 s, port in use, elevated target, injection refused with a
  reader profile still working, missing audio helper, a `schema` above `SCHEMA_MAX`, a profile
  directory missing a file its `encoding` label names, and a refused `/R` code.
- **Files.** `agent/agent.js`, `reader.py`, `session.py`, `assemble.py`, `egress.py`, `cli.py`,
  `tests/`.
- **Demo (Windows).** A scripted fault matrix against the synthetic target where every row ends with
  the target alive and one specific message; plus a four-hour STEINS;GATE session with geometry on
  where RSS stays flat (unbounded scrollback is the classic late-discovered bug) and the seqlock retry
  counter is either zero or bounded and printed — a session-long retry count nobody looked at is how a
  count-written-first engine gets discovered by a user instead of by us.
- **Bite.** The most common real failure is none of these. On the hook path it is "attached, resolved,
  no text", with at least six causes — wrong call site, filtered capture mode, wrong encoding, an
  assembly mode that never flushes, dedup eating everything, a block list. On the reader path it is
  "reading, count is zero forever", with four — wrong RVA for this build, arrays not yet initialised
  because the attach beat the title screen, the game on a code path that uses different arrays, or a
  count that lives somewhere else entirely. Ship `beehook attach --trace` printing every raw frame with
  call site, byte length, and the first 16 bytes in hex — Textractor's `HEX_DUMP` flag, which the guide
  says ship. Second bite: `--trace` on a 60 Hz poll loop is a firehose that hides the thing you are
  looking for, so print fingerprint *changes* plus one periodic summary line carrying tick count,
  unchanged ticks, retries and drops.

### Explicitly later, not now

| Deferred | Reason |
|---|---|
| Shared profiles repository with CI validation | The directory format is already repo-shaped, so this is deferred until there is a second contributor, not decided against: game support shipping on its own cadence and a new game arriving as a pull request are real operational wins with nobody yet to collect them (Part 3). |
| Resolve cache for signature RVAs | A performance optimisation that carries correctness risk, and one bounded scan per hours-long session does not pay for it. When it returns it stores RVAs only, never absolute addresses (D17), and every entry is a hint verified by byte comparison at the cached RVA, never an authority. |
| Deferred resolution and pending-hook retry | The packed-target workflow is attach after the title screen, when the module is already unpacked, which covers every game in scope. It returns when a specific game is found whose text hook must precede initialisation. |
| Overlay renderer | Geometry is already on the wire (D13/D14) and GSM's overlay consumes it today through `gsm_overlay_coords_v1`; rendering it ourselves is a UI project. |
| Managed-runtime backend (Mono, IL2CPP, V8, CPython) | Best coverage per line for post-2015 games, but a different resolution model (exports plus object-header padding) and out of scope by D1. |
| Emulator / JIT backend | Reintroduces INT3 traps, an exception handler, mutex serialization, soft-stepping, and block-registration hooks — the omission D1 buys, and the single largest simplification in the design. |
| Brute-force hook discovery | Tens of thousands of trampolines destabilizes a live process, and the handler may not call any external function without re-entering itself. |
| Safe known-text search | Cheap and cannot crash anything, and the right first-run experience. The read machinery it needed now ships at M6, so what is left is a scan UI plus a bounded search over a live address space — and the recorded dead end says that search is not cheap: a broad writable-memory scan timed out against STEINS;GATE. `hcode.py`'s `/R` refusal is the placeholder. First thing after H-codes. |
| Machine translation | A consumer's job; the envelope already carries `type` and GSM already translates. |
| Engine voice-asset extraction | Per-engine archive formats, one game at a time; WASAPI loopback is engine-independent. |
| Android, macOS, Linux, browser-engine games | D1. Linux is the development machine, not a target. |

### Effort shape

| Milestone | Size | Risk | Runs on | Note |
|---|---|---|---|---|
| M1 skeleton, doctor, identity | S | low | Windows | Process selection and a file hash; the value is honest messages. |
| M2 synthetic target | S | low | Windows | Smallest milestone with the largest downstream leverage; specified in Part 10. |
| M3 descriptors, hash gate, profile tooling | M | med | both | Widest host-side surface: schema, validator, both descriptor kinds, the authoring loop. |
| M4 decode + assemble | M | low | Linux | Bounded by M2's golden file and a fake clock; its live leg lands at M6. |
| M5 egress | S | med | both | Small code, external contract, needs a live consumer; line source is a replayed fixture. |
| M6 reader + read consistency | M | med | Linux, then live | The one genuinely new mechanism, and the seqlock's precondition is unverified. |
| M7 first profile: MAGES text | M | **high** | Windows | Transcription, not discovery — unless the build has drifted, in which case it is discovery. First real output. |
| M8 `decoder.py` | M | med | Linux, then live | Small program, two inverted conventions, and the glyph-index contract M9 depends on. |
| M9 geometry | L | med | both | Arrays, strides, tolerance and scales are documented; the transform, the window lookup and the consumer contract are not. |
| M10 audio | L | **high** | Windows | The only C++, plus timing, plus a degraded fallback path, plus no documentation. |
| M11 hook path: agent + `Interceptor` | L | med | Windows | Everything below it is already proven, so a failure here is injection and nothing else. Freezes the offset convention. |
| M12 H-code | M | **high** | Linux, then live | Empirical calibration against a convention frozen one milestone earlier. |
| M13 hardening | M | med | both | Breadth, not depth, over two acquisition paths; grows if earlier milestones cut corners. |

Risk concentrates in **M7, M10 and M12**, and the shape has a property the previous ordering did not:
nothing high-risk stands between the project and its first real output.

M7 is the top risk *because* everything it needs is already written down. Moving acquisition to the
reader does not soften that by one bit — the reader reads the same RVAs behind the same pin. Those
array RVAs are hash-pinned constants captured against file version `1.0.0.1`, and
`docs/mages-ocrless-hook-analysis.md` records their values without recording the method that found
them. A Steam update therefore converts the cheapest milestone in the plan into the most expensive
one, with only the RE toolkit shape to work from. Check the hash first; the whole milestone's cost
depends on that one comparison. M10 because it is the only native component, the only
wall-clock-sensitive path, the only feature whose failure mode is silently attaching the wrong three
seconds of audio, and the only one the source documents say nothing about. M12 because a
mis-calibrated register skew produces text that looks nearly right, and once codes are published the
convention cannot be changed.

What moved, and what appeared. The injection risk did not go away, it relocated: a refused injection,
an AV false positive, a Frida version mismatch, a readiness timeout or a mis-frozen offset convention
now costs the H-code feature and the second-game story rather than the tool, because M6 through M10
have already shipped text, geometry and audio out of a real game with nothing in its address space.
In exchange there is one new medium risk, at M6. `ReadProcessMemory` gives no atomicity and the target
is not suspended, so the seqlock is the entire defence against a read that straddles an engine write —
and the seqlock is sound only if MAGES writes the glyph count *after* the glyph contents, which is not
established anywhere. If the count turns out to be written first, the answers are suspension (correct,
hitchy at 60 Hz) or the hook path (correct, injected), and both are worse than what M6 assumes. The
experiment is cheap and it belongs at the top of M7's first session, not at the end of it.

Geometry stays medium, for the reason it was medium before: the four arrays and their strides, the
metric-record field choice, the signed-coordinate rule, the 2000-glyph clamp, the line-grouping
tolerance formula and the scale numbers at both client sizes are all recorded, backed by a four-event
live proof and the exact rectangles it produced. What remains at M9 is the coordinate transform, the
window lookup, and an external consumer contract — not reverse engineering — and the transform fails
loudly, as a constant offset or a proportional drift visible at 1920x1080. Two quiet failures are left
there instead. The trust-marker set: get one of the five wrong and the overlay silently falls back to
OCR, which reads as "geometry didn't help". And the pass-pairing rule: rectangles from a different read
than the text they belong to draw boxes on the wrong glyphs and present as a transform bug. Both are
residual risks worth a test rather than a demo.

The social risk that used to attach to the profiles repository is gone with it. What replaced it is
narrower and technical: the authoring loop at M3 has to be good enough that the person authoring the
second profile is not reading this document to do it.

---

## Part 10 — Verification and tests

Injection cannot be unit-tested (`building-a-text-hooker.md`, "Testing"), and the GSM doc's own verification section admits its runtime claims were "read from the checked-in documentation rather than independently reproduced". So the plan is: one synthetic target that makes the whole extraction path executable without a game, pure unit tests for every host-side transform, and an explicit written-down list of what remains hand-verified.

Development happens on Linux, where there is no game and no Windows process to attach to, so the tiers are split by what each one actually needs rather than lumped into one "CI":

| Tier | Sections | Where it runs |
|---|---|---|
| Pure unit tests | 10.2 | The Linux development machine, no game installed. No Frida, no target process, nothing Windows-shaped: H-code round-trips, profile validation, decoding fixtures, `decoder.py` loading and contract, assembly on a fake clock, geometry sanitizing, audio windowing on synthetic PCM, egress goldens. This is the tier that gates every commit |
| Synthetic-target integration | 10.1, 10.3, 10.5 | The Windows machine only. `synth.exe` is an MSVC build and `frida-python` has to attach to a real Windows process, so none of it is portable and none of it runs during ordinary Linux development |
| Live acceptance and the geometry oracle | 10.4, 10.7 | The Windows machine with the real game installed. Manual, per profile, recorded as evidence |

WHY state the split rather than say "CI": a single implied environment is how a Windows-only assertion ends up in the portable tier, where it is skipped on the developer's box and only fails much later, on the one machine that cannot be debugged quickly.

### 10.1 The synthetic target

`tests/synth/synth.cpp` → `synth.exe`. One source file, no dependencies, driven by a scenario file: `synth --scenario tests/synth/scenarios/dbcs.txt --client-size 1280x720`, which emits a fixed event sequence with `sleep_for` between events and exits 0. Every exported emitter is named `synth_*`. This section is the single specification of the synthetic target; Part 9 refers to it rather than restating it.

One MSVC build, produced in both x86 and x64, run on a Windows runner or as a local pre-merge gate. WHY both architectures: 32-bit dominates the real corpus, and register/stack offset semantics differ per ABI, so any descriptor carrying an offset must be asserted against both. WHY no Linux build: the descriptors under test are Windows-ABI-shaped, and a portable build would only exercise the parts that already have pure unit tests. The tier that needs no target process is 10.2, which is portable by construction.

| Exported emitter | Call pattern | Extraction path covered |
|---|---|---|
| `synth_str_sjis(const char*)` | one call per line, NUL-terminated cp932 | string hook, `encoding = "cp932"`, `passthrough` |
| `synth_str_utf8(const char*)` | same, UTF-8 with a 4-byte astral glyph | UTF-8 + non-BMP survives to egress |
| `synth_str_utf16(const uint16_t*, int len)` | explicit length, no NUL | `utf-16-le`, length-carrying descriptor |
| `synth_char_sjis(uint16_t)`, `synth_char_utf8(uint32_t)`, `synth_char_utf16(uint16_t)` | one call per character, same line content as the string emitters | single-char hooks in all three encodings; `accumulate` + `separator = ""` |
| `synth_byte(uint8_t)` | one call per BYTE; every DBCS pair split lead/trail across two calls | Textractor's `IsDBCSLeadByteEx` pairing rule — the reason per-glyph Shift-JIS hooks work at all |
| `synth_glyph(uint16_t)` | one call per glyph, 40 ms apart, then 400 ms idle | typewriter line: `accumulate`, `idle_ms` boundary |
| `synth_grow(const char*)` | re-renders the whole accumulated line: `A`, `AB`, `ABC` | `debounce`; only the settled line commits |
| `synth_repeat()` | line X, line X again, line Y, line X | D11: consecutive dup suppressed, the later legitimate X is NOT |
| `synth_pass(int mode, const char*)` | same string twice, `mode = 0` (measurement) then `mode = 1` (display) | displayed-pass filter: the measurement pass must be dropped by a declared argument predicate |
| `synth_site_a()`, `synth_site_b()`, `synth_site_c()` | three distinct call sites into `synth_str_sjis`, interleaved | D9 stream identity = (hook id, `module+0xRVA` return address); profile allow/block of one call site |
| `synth_layout()` | fills a static glyph array (code, `i32 x`, `y`, `w`, `h`) plus a live scale pair, then calls the text function | Part 6 tier-2 geometry read, logical-space derivation, bounded counts |
| `synth_u16_codes(const uint16_t*, int len)` | a `uint16` code array with high-bit control codes, a ruby start/text/end run, and one compound code that expands to several characters | the `decoder.py` path end to end: `encoding = "decoder:decoder.py"`, engine-glyph-indexed per-glyph text |
| `synth_sig_unique()`, `synth_sig_dup_a()`, `synth_sig_dup_b()` | never called; distinctive `volatile` byte patterns, the first unique, the latter two byte-identical | D6: signature must match EXACTLY ONCE; ambiguous match must refuse |
| `synth_bad()` | valid function, descriptor deliberately points 0x40 off into an unmapped guard page | fault injection (10.5) |

`--client-size WxH[,WxH]` sets the reported client size; a second pair makes `synth` switch size mid-scenario without re-emitting text, so both the two-size coordinate rule and the resize-emits-nothing rule are testable without a game. The scenario file also sets a declared-vs-actual mismatch case (declared length 64, buffer 8) so host-side re-validation (D16) has something real to reject.

Goldens live at `tests/golden/<scenario>.txt`, one per scenario name in 10.3, and are compared by full-transcript equality.

### 10.2 Pure unit tests

No target process, no Frida, millisecond runtime. Fake clock for anything timed. This is the portable tier: it runs on the Linux development machine with no game anywhere in the loop, and it is what every commit is gated on.

| Area (module) | Asserted | Value |
|---|---|---|
| `hcode.py` round-trip | parse→generate→parse idempotent for every letter in `/H{A,B,W,H,S,Q,V,M}`, with `F`, `null_length<`, `N`, `codepage#`, `padding+`, `*deref`, `@addr:module:function` | cheap, high — Textractor gates this on a `_DEBUG` `TEST` macro; beehook makes it a normal test |
| `hcode.py` split discard | a published code carrying `:split[*deref]` parses; the split is discarded; exactly one log line `split ignored: not part of v1 stream identity`; generate reproduces the original raw code byte-for-byte so round-tripping stays a fixed point | cheap, high — the corpus is full of these codes, and silently binding a split into a stream key would be unfalsifiable in the field |
| `hcode.py` polling refusal | `/R{S,Q,V,M}` is recognised and refused with exactly `polling not implemented in v1`; never coerced into an `/H` parse | cheap, high — a mis-parsed `/R` reads a pointer that was never a text pointer |
| `hcode.py` skew | `offset < 0 → offset -= 4` on parse and the exact inverse on generate; a published real-world code lands on the intended register | cheap, high — silent-wrong-register is unfalsifiable in the field |
| `hcode.py` rejection | `/HQN936#-c*C:C@4AA:gdi.dll /KF` parses after suffix strip (with the split discarded); non-hex offsets, missing `@addr`, unknown letter, trailing garbage all RAISE — never produce `offset = 0` (Textractor's `std::stoi` silently-0 behavior) | cheap, high |
| `profile.py` schema | every Part 2 PROHIBITION rejected with a named error: absolute address, PID, machine-local path, stored coordinate width/height, fixed data RVA with no hash pin, mid-function match without a declared signed `entry_delta`, missing `arch`, unbounded `max_count`/`max_bytes`, unknown top-level key | cheap, high |
| `profile.py` validator over the shipped `profiles/` tree | the same validator, run as one parametrised test per profile over the bundled `profiles/` directory and over the user profile directory when present: profile id equals its directory name; `schema` present and `≤ SCHEMA_MAX` for this build; every hash pin exactly 64 lowercase hex characters; every signature pattern parses (whole bytes or `??` wildcards only, non-empty, no odd nibble, no unanchored empty pattern); `charset.txt` and any compound table parse completely with no duplicate codes; `NOTICE.md` present whenever a charset or compound table is present; every resource path relative with no `..` and no absolute prefix, and the resolved real path contained inside the profile directory | cheap, high — a bad profile is a wrong hook reading garbage, and this is the only gate in front of one. These are exactly the tests a shared profiles repository's CI would run if one existed (Part 3), which is why they are written against a directory of data rather than against a build step |
| `profile.py` selection | 3 profiles + 1 executable hash → exactly one; two matching profiles → refuse "ambiguous"; unknown hash → refuse "unknown build"; never a "closest match" | cheap, high |
| `profile.py` rank precedence | the same id present at both ranks resolves to rank 1 (user) whole, never merged field-by-field; `profiles which <id>` reports rank, absolute path, and the SHA-256 of the loaded `profile.toml`; the same three values appear in the session log header | cheap, high — a shadowed profile makes every later answer in a bug report wrong |
| message bounds (`hookspec.py` validator) | oversized length, negative length, negative count, `NaN`/`Inf` coordinate, float where int required, count over cap, `len(arrayBuffer) != declared_len`, unknown encoding label → rejected + `diag`, session survives | cheap, high — this is the untrusted-input surface (D16) |
| `decode.py` fixtures | per-encoding byte→str goldens; DBCS pair arriving as two 1-byte messages; unmapped charset-table entry → replacement char + `diag` + line STILL emitted (D12); control-code walker skips ruby, keeps base text | medium cost, high |
| `reader.py` read consistency | A synthetic writer mutates the count and array contents while the reader is mid-read, driven from a fixture rather than a real game: the seqlock detects the count change and retries; a read whose count changes on both attempts is **dropped with a diagnostic and no line emitted**, never emitted half-torn; a count exceeding the profile's declared capacity is rejected before any allocation. Also assert the reader survives the target exiting mid-read (handle becomes invalid → clean session end, not a traceback) | cheap, and the only place the tearing logic is falsifiable without a game |
| `reader.py` module base | base resolved from outside the process for a 32-bit target from a 64-bit host, and an RVA-only descriptor refused when the profile carries no matching hash pin | cheap |
| `decoder.py` loading and contract | loaded from the profile's own directory by explicit path with containment enforced — a `decoder.py` reached through `..`, a symlink, or an absolute path outside the profile directory is REFUSED and never imported; the returned per-glyph text is keyed on ENGINE glyph index, asserted with a compound fixture where one code expands to several characters, and the same fixture asserts that a naive `text[i]` mapping lands on the WRONG glyph, so the test fails if string indexing is ever reintroduced; a decoder that raises is caught, logged exactly ONCE per hook however many times it fires, drops only that line, and the next line from the same hook still commits with the session intact | cheap, high — this is the only place a profile can execute code, and the two ways it hurts are silently wrong glyph text and an exception that ends the session |
| `assemble.py` modes | synthetic timed event lists on a fake clock through all three modes — `passthrough`, `debounce`, `accumulate` — with `separator`, `reverse` (bottom-up engines), `dedupe_consecutive`, `min_chars`, `max_chars`; a burst straddling `idle_ms` | medium cost, highest — this is where perceived quality lives and where refactors break things silently |
| dedup | `X, X, Y, X` → `X, Y, X`; window bounded, not a global never-expiring seen-set (the GSM `code:x:y` bug); the fingerprint is over decoded text and stream identity only — coordinates are deliberately absent, because a resize with unchanged dialogue emits no event at all (Part 6) and so there is no re-layout to distinguish | cheap, high |
| geometry sanitize | non-finite, negative, zero-area, count-over-cap rejected; logical rect derived from the LIVE scale at scale `1.0`, `1.5`, `0.75`; a payload claiming a fixed coordinate width/height rejected; glyphs grouped into lines by vertical centre within the declared tolerance, and a genuinely two-line box does not merge; line rect == union of its glyph rects | cheap, high |
| `gsm_text_geometry_v1` native + `gsm_overlay_coords_v1` adapter | exact equality to both `docs/fixtures/` goldens; camelCase native fields; all five forced-bypass trust markers; positive source dimensions; non-empty line/word text; rects are four explicit corners clockwise from top-left; each marker/dimension/word removed in turn is rejected or loses bypass | cheap, high — casing drift or one missing marker makes geometry disappear or OCR run, which looks like "geometry didn't help" rather than a contract bug (Part 6) |
| `audio/` | ring buffer wraparound and overwrite; window cut honours `head_pad_ms` + `tail_pad_ms`; `min_clip_ms` / `max_clip_ms` clamps; silence trim and gate hysteresis on synthetic PCM (sine + leading/trailing silence); all-silence → `status: "none"`, line still commits | cheap, medium |
| `http.py` surface | exactly two routes registered, `GET /status` and `GET /clip/{seq}`; `200` ready, `202` pending, `404` otherwise; bind address is `127.0.0.1` with no override path in the code | cheap, medium — the surface is small only if it stays small |
| `egress.py` | golden envelope: Agent-compatible `{process_path,id,sentence,type}`, top-level `dict_from_ocr` only when geometry is valid, and `beehook.geometry` preserving native geometry; GSM-listener fixture extracts `dict_from_ocr` unchanged; a four-field reader ignores both additions; exactly one frame per committed line | cheap, high — protects both the Agent text prefix and GSM's zero-change coordinate intake (D14) |

No automated test can check the things that make a profile actually correct: that the pinned hash belongs to the build the author claims, that a declared `entry_delta` lands on a real function entry, that the displayed-pass predicate excludes every measurement and backlog pass, or that the extracted text matches what is on screen. Those stay human obligations recorded in the profile's own `EVIDENCE.md` (Part 3).

Cheap-and-boring (hcode, profile prohibitions, bounds) exist to prevent the two user-visible catastrophes: a wrong hook that reads garbage, and a wrong-build attach that produces plausible garbage. The tests that actually catch regressions during development are assembly-on-a-fake-clock, DBCS pairing, the `decoder.py` glyph-index contract, and geometry at a scale that is not `1.0`.

### 10.3 Integration tests against the synthetic target

`tests/integration/`, `pytest`, real `frida-python`, real `agent/agent.js`. Windows machine only — this tier exists precisely because it needs a live process to attach to. Each test spawns `synth.exe` with a scenario, loads the agent with a test profile from `tests/profiles/`, collects committed lines from an in-process egress sink (a WebSocket client plus a commit callback), then asserts the FULL transcript against `tests/golden/<scenario>.txt` by equality — not `assert x in output`.

| Scenario | Asserted |
|---|---|
| `resolve_unique` | signature matched exactly once; the `ready` message lists resolved RVAs; a second attach resolves from scratch and yields byte-identical RVAs (there is no resolve cache in v1) |
| `resolve_ambiguous` | duplicated pattern → refusal naming the hook and the match count; no hooks installed; target untouched |
| `entry_delta` | a mid-function signature with a profile-declared signed delta resolves to the function entry; the same signature with the delta removed is REFUSED, never silently hooked mid-body |
| `identity_refuse` | profile hash pin altered by one nibble → refusal "unknown build"; no attach |
| `encodings` | six transcripts — string emitter and single-char emitter per encoding — byte-exact including the astral glyph |
| `dbcs_split` | per-byte scenario reassembles to the same string as the whole-string scenario |
| `decoder` | `synth_u16_codes` through a test profile declaring `encoding = "decoder:decoder.py"`: the controls, the ruby run and the compound code produce the golden sentence; per-glyph text is keyed on engine glyph index; a decoder raising on one line drops that line only, emits one `diag`, and the following lines commit |
| `typewriter` | 12 `synth_glyph` calls → exactly ONE committed line |
| `grow` | `A`, `AB`, `ABC` → exactly one commit, value `ABC` |
| `measure_pass` | `synth_pass` fires `mode = 0` then `mode = 1` → exactly one commit; with the predicate removed from the test profile, two — so the test proves the filter rather than the absence of a second call |
| `three_sites` | three streams keyed `module+0xRVA`; blocking one call site in the profile removes exactly that stream and leaves the other two byte-identical |
| `geometry` | glyph count == decoded visible char count; line box == union of glyph boxes; logical rects IDENTICAL across two `--client-size` runs; geometry read failure (scenario sets count to 0xFFFF) still commits the text, with no `geom` on the `text` message |
| `resize` | `--client-size 1280x720,1920x1080` with unchanged dialogue → ZERO additional events: no new line, no re-hook, no re-decode; the shipped logical rects remain valid and a consumer re-derives screen positions from the current client rect |
| `envelope` | one egress frame per commit; with audio disabled every line carries `beehook.audio.status = "none"` and `GET /clip/{seq}` returns `404`; text never waits on anything |
| `fault` | see 10.5 |
| `detach` | after detach: target still running, zero further messages, re-attach yields a byte-identical transcript |
| `multi_attach` | two `synth.exe` processes at once → two sessions, two `process_path` values, no cross-talk (from the `building-a-text-hooker.md` multi-attach item) |

Determinism: the scenario file fixes order and content; `idle_ms` in test profiles is set an order of magnitude above the synth's inter-event sleep so burst boundaries cannot flip under CI load; every timing-sensitive semantic is asserted in 10.2 against a fake clock instead, never here; each test has a hard wall-clock cap and no retries. A flaky integration test is deleted or moved to a unit test.

### 10.4 Live acceptance matrix (real game, manual, per profile)

Adapted from the GSM handoff matrix. Windows machine, real game, by hand. The first target it is run against is **MAGES STEINS;GATE (Steam, 32-bit)** — `docs/mages-ocrless-hook-analysis.md` already carries its signatures, data RVAs and strides, metric-record semantics, displayed-vs-measurement discriminator, charset source and logical-canvas scale numbers, so the first pass through this matrix is live re-verification of documented numbers rather than discovery. Recorded in the profile's own directory as `profiles/<id>/EVIDENCE.md` (Part 3) with the exact commands, build hash, and resolved RVAs.

| Case | Pass condition |
|---|---|
| One-line dialogue | exactly one commit, text matches the screen |
| Automatic wrapping | one logical line, not N; wrap points do not create commits |
| Explicit line breaks | engine break becomes `\n`, not a commit boundary |
| Ruby / furigana | base text kept, reading suppressed (or emitted in a declared side field), never interleaved |
| Speaker/name tag | speaker separated per profile, no invented glyph boxes for brackets |
| Dialogue with no speaker | no empty speaker artifact, no dropped line |
| Choice menus | either captured as their own stream or blocked by call site — the choice is explicit, not accidental |
| Backlog / history | opening the backlog does not re-commit history |
| Windowed and fullscreen | identical text; geometry (if declared) still in logical space |
| Two client resolutions | logical rects IDENTICAL at both sizes. WHY two: the render scale is 1.0 at the native logical size, so a client-space/logical-space confusion is invisible there — the GSM doc names this "the biggest trap" |
| Window resize mid-dialogue | nothing is emitted; the overlay re-derives from the new client rect using the coordinates it already has |
| Restart, save/scene change | resolver never depends on a previously observed base address; transcripts resume |
| Detach + re-attach | no hooks left behind, no double commits; resolution repeats from scratch and produces the same RVAs |
| Wrong-build executable | REFUSED with a specific reason; nothing extracted (the fail-closed property Agent lacks) |
| Voiced line + unvoiced line | voiced line ships `beehook.audio.status = "ready"` — or `"pending"`, resolved by polling `GET /clip/{seq}` — with a plausible duration; unvoiced line commits with `"none"` and no error |

### 10.5 Fault injection as a first-class test

Scenario `fault` installs the `synth_bad()` descriptor (wrong by 0x40, into an unmapped page) alongside two good hooks. Four assertions, all automated:

1. **No crash.** `synth.exe` exits 0 and its own transcript on the good hooks is unchanged.
2. **Reports once.** Exactly ONE `diag` for that hook, even though the emitter fires 50 times. WHY: `building-a-text-hooker.md` calls out "report once rather than flooding" — a flooding hook is indistinguishable from a hang.
3. **Auto-disables.** After three consecutive failures the hook is detached and a `diag` carrying `hook_disabled` and the reason is emitted.
4. **Other hooks keep working.** The good streams' transcripts are byte-identical to the no-fault run.

The address is rejected by `Process.findRangeByAddress` before any read (D16) — the try/catch is the second line of defence, and a variant scenario that points inside a mapped-but-wrong range exercises it.

### 10.6 Not covered by any automated test

Stated in the GSM doc's style, because pretending otherwise is how the GSM payload shipped without a text-only fallback.

- Frida attach/detach race and readiness lifecycle; spawn-then-resume ordering against a game that reads its config in `DllMain`-equivalent init.
- Real payload execution in a real game: the real engine's text lifecycle, measurement-vs-display passes, and whether the chosen layout point actually has complete coordinates.
- The audio helper on the real WASAPI path — process-tree loopback via `ActivateAudioInterfaceAsync`/`AUDIOCLIENT_ACTIVATION_PARAMS`, and the device-loopback fallback (exact activation-params behavior on older Windows builds must be verified on hardware).
- Geometry alignment against real pixels (10.7).
- Clipboard contention when another application holds the clipboard (Textractor hits this) — reachable only when the host is started with `--clipboard`.
- Fullscreen-exclusive presentation, DPI changes mid-session, monitor switch.
- AV / anti-tamper reaction to Frida injection.
- The real GameSentenceMiner build consuming the envelope — 10.2 asserts against a recorded shape, not the live consumer.

### 10.7 The correctness oracle for geometry

OCR is not the oracle. The GSM doc is explicit: debug rectangles over a captured frame, compared visually at several glyph origins, and "**do not use OCR rectangles as the correctness oracle** — they are a rough cross-check only". An OCR pass may be run as a smoke signal (recognized string similar, boxes roughly overlapping); a mismatch means "go look", never "the test failed".

Method, shipped as `beehook doctor --geometry-debug`:

1. On commit, capture the client area of the target window (one frame, PNG).
2. Transform each per-glyph logical rect → client space using the SAME live scale the event carried, and draw it; draw the line rect in a second color; annotate the first and last glyph indices.
3. Write the PNGs alongside the profile's `EVIDENCE.md`, at **two different client sizes**. Compare origins by eye: a constant offset means a wrong anchor; a proportional drift means the scale is being applied twice or not at all.

Automatable invariants that back the visual check, all in 10.2/10.3 and none of them sufficient alone: glyph count == decoded visible character count; monotonic advance within a line (with the engine's declared direction); no glyph box outside the line box; line box == union of glyph boxes; and the strongest one — **the logical rectangles for the same line must be identical at two client sizes**, because if they change, the code is reporting client space and calling it logical.

---

## Part 11 — Pitfalls carried forward, and what is deliberately not built

### Pitfalls carried forward

| Pitfall | Where it bites in beehook | Mitigation beehook adopts |
|---|---|---|
| Packed/encrypted executable: on-disk bytes ≠ live instructions (GSM's `Game.exe`) | Any signature authored from a static disassembly matches nothing; `profiles/*/profile.toml` ships a dead pattern | Code addresses resolve **only** by live scan over `r-x` ranges intersecting the target module (`agent/agent.js`); the profile-authoring workflow disassembles the live process, never the file, and attaches after the title screen so the module is already unpacked. Fixed data RVAs are legal only behind the D6 hash pin |
| Signature matches inside a function, not at its entry | `Interceptor.attach` on a mid-body address makes `args[n]` meaningless and can corrupt the frame | The profile declares a signed `entry_delta` that a human verified against the live disassembly and recorded in the profile's evidence block; the agent adds it to the match address and attaches there. No backwards padding walk and no prologue-byte table: a mid-function match with an undeclared or unverified delta is a **refused hook**, because a heuristic that guesses an entry point fails silently while a refusal does not |
| Signature does not survive a rebuild or a fork | One toolchain/fork change silently breaks resolution, or worse resolves elsewhere | Wildcarded patterns with every historical byte string kept as a comment in the profile; a scan matching ≠ 1 refuses (D6); the executable hash is part of profile selection, so a changed build is a specific refusal with a remedy rather than a silent mis-resolve |
| Struct layout drift between builds | Geometry field offsets and stride (Part 6, Tier 2) and any pointer-chase offset in a hookspec | Fixed offsets require a hash pin; where the struct contains a known literal, scan for it instead of trusting the offset (Agent's `"Application"` trick in `CreateProcessParameter`); every derived record is bounds-checked before use |
| ASLR invalidates stored absolute addresses | H-code `@addr`, stream identity, logs, and any future persistence | Nothing that outlives an event holds an absolute address: stream identity, log lines and serialized H-codes all render as `module+0xRVA` (D9, D17), and `hcode.py` generates `@rva:module`. Textractor had to mask `ctx` to 16 bits to survive this; an exact RVA needs no such heuristic. The rule binds any later resolve cache too — it may store RVAs and never absolutes |
| Wrong build silently produces plausible garbage text rather than an error | Ad-hoc H-codes and any profile without a hash list — Agent's documented failure mode | Fail closed (D6): exactly one profile, exactly one signature match, unknown hash + fixed data RVA = refuse with a specific reason. The unpinned H-code path is labelled as such in the line's `beehook` object, so garbage is attributable |
| A profile ships with no evidence it was ever run against a live game | Any `profile.toml` written from a static disassembly or transcribed out of a document — including the first MAGES profile, whose numbers come from `docs/mages-ocrless-hook-analysis.md` rather than from a run | `[meta].status` is provenance, not a trust rank (Part 3): `verified` requires at least one `[[meta.verified_on]]` entry — build hash, module size, date, extracted-line sample — and the validator (Part 10) rejects `verified` without one, leaving the profile honestly labelled `unverified`. A wrong read address produces plausible garbage that *looks* like success, so "text appeared" is not evidence; the named build plus the sample is |
| Two profiles in different search ranks claim the same id | `%APPDATA%/beehook/profiles/<id>/` and the bundled `profiles/<id>/` both exist, and the copy you edited is not the copy that loaded | Two ranks only, and precedence is whole-file, not field-by-field: rank 1 (user) wins outright over rank 2 (bundled), never merged (Part 3). `beehook profiles which <id>` and the session log header both print the rank, the absolute path, and the SHA-256 of the `profile.toml` actually loaded. WHY: "which profile did I really load" is the first question in every bug report, and a silently shadowed profile makes every answer after it wrong |
| A profile's `decoder.py` is installed and run without anyone reading it | An optional per-profile Python decoder arriving in a zip from a forum, executed in the host process | Bounded by construction rather than by review: it runs **host-side only**, never in the game, so a bug is a dropped line and a diagnostic instead of a crashed target; it is handed bytes and parsed tables and is given no target access and no I/O; a raised exception is caught and logged once per hook and drops only that line (D12); and it cannot bypass the D12 text-only fallback or the D16 bounds re-validation, because both sit outside it. Said plainly: this is still arbitrary Python in your own process, and a profile that ships a `decoder.py` is not validatable without running it — which is the one residual risk v1 accepts, on the grounds of one user and one machine |
| Text captured mid typewriter animation | `passthrough` on a per-glyph or per-repaint hook emits a truncated line as final | `debounce` with an `idle_ms` longer than the engine's inter-glyph interval — each event replaces the held value and only the last snapshot commits (D10); per-glyph hooks use `accumulate` with `separator = ""` and the same idle window. A profile may declare the engine's animation/delay control byte, which `decode.py` strips as a control code (the Tsukihime script's `0x0a`). Nothing is re-read and nothing is revised: a line commits once, when it has stopped changing |
| Characters appended after the hook fires | A committed line is short by the tail | Nothing commits until the stream is quiet, so a tail arriving inside `idle_ms` joins the same line — `accumulate` with an `idle_ms` wide enough to cover it. A growing re-rendered line (each event carries the whole line so far) uses `accumulate` with consecutive-duplicate suppression, which discards the re-emitted repeats. There is no snapshot-and-compare re-read and no amendment: exactly one egress frame per committed line, forever |
| Engine emits a measurement pass before the visible pass | Two events per line, one with junk coordinates near (0,0) | Profile `capture` filter over a declared discriminator argument (GSM's text-builder `args[1]`, `accepted_modes = [0]`), plus call-site allow/block (D9). Every new game re-derives its own discriminator from live evidence — never inherited |
| Legitimately repeated identical lines deduped away | `assemble.py` dedup, and geometry fingerprints | Consecutive-only suppression inside a bounded window, never a global seen-set (D11); when geometry is present the fingerprint includes the build sequence and the coordinate space, not just `code:x:y` (GSM's documented bug collapsed identical consecutive dialogue). A window resize with unchanged dialogue emits nothing at all, by design: coordinates ship in the engine's logical space, so the consumer re-derives screen positions from the current client rect with no new event |
| Per-glyph hooks flood the consumer | One WebSocket frame per glyph, one clipboard write per glyph | `accumulate` with `separator = ""` (D10, Agent's `'200++'`); `assemble.py` caps in-flight buffer size with `max_chars` and commits once per idle window |
| Bottom-up line emission | Multi-line dialogue arrives last-line-first | `reverse = true` (D10 — Agent's `'200-<sep>-'` unshift mode), declared per hook |
| One hook yields several unrelated text streams | Dialogue, name plate, backlog and menu text interleave into one line stream | Stream identity = (hook id, call site as `module+0xRVA`) and nothing else (D9 = Textractor's `ctx`, Agent's `module:$rva`); profiles allow/block call sites, and a `merge_call_sites` switch covers uninformative callers (Textractor's `NO_CONTEXT`) |
| Global codepage where per-hook encoding is needed | One process with a UTF-8 script engine and an ANSI GDI fallback | `encoding` is a field on the hook descriptor in `hookspec.py`, not on the profile root; the agent stamps the declared label on every payload and `decode.py` honours the label per stream |
| A read interleaves with an engine write, yielding half of one layout and half of the next | `reader.py`, every poll (D21). `ReadProcessMemory` gives no atomicity guarantee and does not stop the target, and the docs are silent on whether a single small read can be interleaved — so assume it can | Seqlock: read the count, read the arrays in **one** call each, re-read the count, retry on mismatch, drop with a diagnostic rather than emit on a second failure. Whole-array single-call reads so beehook's own reads cannot interleave with each other. Target suspension is the correct-but-hitchy last resort. **Load-bearing caveat:** a seqlock is only sound if the engine writes the count *after* the contents — unverified for MAGES, and if it turns out to write the count first the only options are suspension or the hook path |
| The polling reader cannot see the measurement-vs-displayed discriminator | It is a function argument, and a poller reads memory rather than calls (Part 6) | Substitute a geometric filter — a measurement pass puts coordinates near the origin — and prove it live across choices, backlog, phone-mail and menus, not dialogue alone. It is strictly weaker than reading the mode argument, so a profile that cannot make it hold declares the hook path instead |
| Unclamped lengths and counts from the target | Agent read loop; host message handler | Agent clamps every length/count, validates each resolved address with `Process.findRangeByAddress` **before** reading, and wraps every read in try/catch (D16 — the acknowledged gap in GSM's payload); host re-validates every field against explicit bounds before use |
| A multi-byte character split across two single-byte events | Direct consequence of D4: the agent ships bytes, so pairing cannot happen there | `decode.py` keeps per-stream pending-lead-byte state for DBCS codepages (Textractor's `Push` step 1). Host-side, so it survives agent reload and is unit-testable with byte fixtures |
| Unbounded buffers | Assembly buffer, WebSocket backlog, audio ring | Hard caps on the assembly buffer (`max_chars`) and a fixed-size audio ring (D15), trimmed on every commit — Textractor shipped this only after a filed bug. There is no line-replay ring to grow, because there is no route that serves line history; the host scrollback is the only history |
| The logical-canvas scale trap, invisible at the engine's native resolution | Geometry (D13, Part 6); validating at 1280x720 hides it because the scale is 1.0 | Two structural defences, not a convention: the agent ships the raw measurement (engine coordinates plus the live scale and client rect) and the host derives everything else, and the profile schema has **no** coordinate width or height field to fill in wrong. Acceptance requires the same scene validated at two client sizes |
| Geometry, coordinate measurement, audio, or decode failure suppressing the line | The whole point of the tool | D12: each is additive. Failures emit a `diag` message and the decoded line ships regardless — named in the GSM doc as that implementation's single biggest gap |
| A blocking full-heap scan hangs or times out | Signature resolution at attach | Scan only `r-x` ranges intersecting the target module, in bounded chunks; never writable memory, never the whole address space (GSM's D3D9 attempt timed out doing exactly this) |
| First-visible-window-wins measurement | Geometry scale and any audio/window binding picks a splash or launcher window | Match by PID plus a profile-declared window class/title; refuse and emit a diagnostic when ambiguous rather than measuring the wrong window |
| Malformed hook code silently parsing to `offset = 0` | `hcode.py` (Textractor uses `stoi`, which does this) | Strict parse, reject on anything unconsumed; round-trip fixtures (parse → generate → parse) plus explicit rejection tests; the AGTH skew and the trailing-suffix rule (D8) each get their own fixture. Published codes carrying `:split[*deref]` parse and round-trip as a fixed point, but the field is discarded with `split ignored: not part of v1 stream identity`; a `/R{S|Q|V|M}` polling code is refused with `polling not implemented in v1` rather than mis-parsed into a read offset |
| Local egress open to every process on the machine | `egress.py` WebSocket + HTTP | Bind is hard-coded `127.0.0.1`, and that is a network boundary, not an authentication one — any process on the box can read every line. What removes the Textractor-class risk is structural: there is no inbound command channel into the target, unlike Textractor's null-DACL pipe, where a co-resident process could request an arbitrary patch |
| The `gsm_overlay_coords_v1` trust markers drift and the consumer silently falls back to OCR | The overlay adapter shape (Part 6) emitted by `egress.py` (Part 8) | The adapter test asserts all five markers present and exactly spelled on a golden frame (Part 10). The failure is silent by construction — the overlay simply keeps OCR'ing and nothing errors — so only a test catches it |
| Hooks or per-thread state left behind on detach/crash | `session.py`, agent dispose | Agent `dispose` detaches all interceptors and clears per-thread pending build state; host detaches on exit and refuses a second attach to the same PID |
| Glyph index ≠ index into the decoded string | Any consumer of per-glyph geometry, and any `decoder.py` | Compounds and ruby break the mapping (the GSM handoff says so explicitly); glyph records carry their own text and engine index, never a substring offset, and `decoder.py` returns per-glyph text keyed on engine glyph index for exactly this reason |
| Copied charset/compound tables lose their provenance | `profiles/<id>/charset.txt` | `NOTICE.md` travels with any copied table (sc3tools is MIT and the notice is a condition) |
| Audio helper missing, stalled, or unsupported by the OS | `audio/capture.py` reading `beehook-audio.exe` stdout | Bounded read with timeout; documented fallback to device-level loopback with an explicit "this captures all audio on this device" warning; never blocks or delays line commit, which ships with `status: "pending"` and a poll route rather than waiting (D12) |

### Mistakes beehook structurally cannot make

| Mistake in the source docs | Decision that removes it |
|---|---|
| Trampoline authoring bugs: unsaved `EFLAGS`, unsaved XMM, x64 stack misalignment, `push`/`ret` with a 64-bit immediate, stub immediate offsets drifting from their named constants | D2/D7 — Frida authors and relocates the prologue. beehook emits no machine code, so this entire bug class (the guide's #1 "expensive to fix later") does not exist |
| Patching a function a thread is currently executing inside | Frida's `Interceptor` does the suspend/IP-fixup that MinHook's `MH_ApplyQueued` does; there is no naive-write path in the design |
| `DllMain` loader-lock deadlock (`std::thread`), double-inject mutex, `DisableThreadLibraryCalls` | D2 — there is no DLL and no `DllMain` |
| Bitness-mismatch injection, `IsWow64Process2` routing, two hosts or a 32-bit broker, "`ERROR_ACCESS_DENIED` means run the 64-bit build" | D2 — one `frida-python` host attaches to `ia32` and `x64` targets alike |
| Named-pipe handshake, client-side message-mode flag, re-arming the pipe after connect for multi-attach, untagged text frames relying on PIDs never being 0–3 | D2/D4 — Frida's per-session `send`/`message` channel, with an explicit `type` field on every message and a message set of exactly `ready`, `text`, `diag` |
| W^X violation from an executable shared section | No shared section; hook metadata lives in host Python objects |
| Null-DACL kernel objects letting any local process request an arbitrary patch in an attached game | No inbound command channel into the target; the only inbound path is the host calling the agent's own rpc exports |
| Vendoring iconv-lite, reimplementing `TextDecoder`, per-encoding pointer readers, loading charset tables inside the agent | D4 — raw bytes plus a label; `cp932`/`utf-16-le`/`utf-8` come free with CPython |
| CommonJS-over-RPC in the agent, several blocking `_statPath` round trips per `require`, `Date.now()` as a correlation key, `recv().wait()` deadlocking when the host never answers | D3 — one plain JS file, no module system, no blocking host calls from the agent |
| INT3 traps, `Process.setExceptionHandler`, `GMutex` via `CModule`, `X86Relocator` soft-step, and the disarm window between restore and re-arm | D1/D7 — static native code only; emulators are out, so trampolines are safe |
| JIT block-registration hooks, guest register synthesis from JIT state, fastmem vs page-table translation, the `HOOK_EMPTY` one-shot bootstrap for Mono | D1 — no JIT or managed targets in v1 |
| Rewriting `index.html` on disk and exfiltrating via `SetClipboardData`, plus asar extraction | D1 — browser-engine games are out |
| Depending on unofficial MT endpoints or a scraped Lens response (Agent's most breakage-prone tier) | D14 — no machine translation, no OCR |
| Extension DLL ABI: `HeapAlloc`/`HeapReAlloc` buffer ownership, leading-NUL-discards-the-sentence, user-ordered chains | Egress is a WebSocket envelope; consumers are separate processes with no ABI to get wrong |
| Every new game means new game-specific script code, unvalidatable until it runs on a player's machine (Agent's per-game `*_HCode.js`) | D3 — there is **no per-game code in the target at all**. `agent/agent.js` is one fixed file driven by a declarative descriptor, so the whole class of "a game-specific script corrupted the game process" is gone, not merely gated: a game is a `profile.toml` plus tables, which the validator parses, schema-checks and lints with no game present (Part 3, Part 10). Honestly stated: the optional `decoder.py` reintroduces a smaller version of the unvalidatable-artifact problem — a profile carrying one cannot be fully checked without executing it — but it executes in the host, where the worst case is a dropped line and a diagnostic rather than a damaged target process |

Still ours to solve, Frida notwithstanding:

- **Fail-closed identity.** Frida will cheerfully attach to the wrong build; `profile.py` + `session.py` must refuse (Agent does not, and the doc calls the result "plausible garbage").
- **Pointer discipline.** Frida hands out raw memory access. An in-range-but-wrong pointer reads plausible garbage without throwing, so D16's clamps and re-validation are load-bearing.
- **Callback cost.** Frida callbacks take the JS lock on the game's own thread. A per-glyph hook lives in the render path: read + at most one `send` per event, no allocation, no host round trip.
- **Self-modifying/packed code overwriting an installed trampoline** after attach — attach after the title screen, when the module is already unpacked, and re-verify the prologue on an interval. There is no deferred-resolution retry ladder in v1: a game whose text hook must precede initialisation is a game beehook does not support yet.
- **Frame convention.** `Interceptor.attach` gives `args[]`/`context`, not Textractor's `stackBase`; the H-code offset mapping must be derived here and then frozen forever (it becomes part of the compat surface).
- **Assembly, dedup, multibyte state, and audio alignment** are all host code and entirely beehook's problem.
- **Attach latency.** One bounded scan per hours-long session is the accepted cost of v1; there is no resolve cache, and a future one would remove the scan, not the script parse, so measure both before adding it.
- **Anti-tamper.** A Frida hook is still a patched prologue. The scope note from the guide stands: never point this at anti-cheat-protected or multiplayer titles.

### Open questions, and how each gets answered

1. **Exact `args`/register offset convention under `Interceptor.attach`, per architecture.** Hook the synthetic target (Part 10) with known argument values, dump `args[0..7]` and every `this.context` register on x86 and x64, and freeze the table in `hookspec.py`. Do not port Textractor's `stackBase ± n` arithmetic — that is a different frame, and the guide says not to trust even its own numbers.
2. **The AGTH register skew constant for that frame layout.** Take published working H-codes for a game on hand; Textractor compensates with `if (offset < 0) offset -= 4;` and inverts it on generate. Try with and without, keep whichever extracts correctly, then freeze it and never change the mapping. Encode both directions in `tests/` round-trip fixtures.
3. **Exact process-loopback API surface and Windows build floor.** Read Microsoft's ApplicationLoopback sample: the precise `AUDIOCLIENT_ACTIVATION_PARAMS` field and enum spellings, the virtual process-loopback device id string, and the minimum Windows 10 build. (All four must be verified against the sample and Microsoft's docs before `native/beehook-audio` is written; they are not asserted here.)
4. **The host and port a real GameSentenceMiner Agent consumer expects.** Agent's `libWebSocket.js` receives `{host, port}` from GUI settings, so no default is visible in the analyzed sources. Read GSM's Agent-engine client default and adopt it as the configurable default (value to be verified against GSM's source).
5. **Whether QuickJS bytecode precompilation is worth it at this agent size.** Measure attach→`ready` with plain JS versus precompiled bytecode on the target machine. Agent precompiles a ~300 KB Browserify bundle; a single-file agent is an order of magnitude smaller, so adopt only if the measurement shows a real saving.
6. **Which of the GSM doc's documented signatures, RVAs and strides still hold on the STEINS;GATE build actually installed.** The target itself is settled — MAGES STEINS;GATE, Steam, 32-bit — so the open question is not *which game* but *which numbers survive*. Every signature, data RVA, record stride, discriminator value and scale address in `docs/mages-ocrless-hook-analysis.md` is per-build, and the doc's own numbers came from one session on a build it does not fully pin. Re-derive each one against the installed executable before it enters `profile.toml`: scan each signature and require exactly one match (D6), confirm each data RVA points at an array whose stride and field types match the recorded record layout, confirm the displayed-vs-measurement discriminator against live events, and pin the executable SHA-256 that the verified set belongs to. Any number that does not reproduce is kept as a comment naming the build it came from, never shipped as live data.
7. **Whether the `gsm_overlay_coords_v1` field spellings in Part 6 match the consumer's current source.** Read GameSentenceMiner's overlay coordinate reader and diff every field name and nesting level against the adapter. A spelling mismatch is a silent OCR fallback, so this is verified against source and pinned by the adapter's golden-frame test (Part 10) before the adapter is advertised.
8. **Whether the three assembly modes are sufficient.** Replay captured per-glyph and per-line event traces through `assemble.py`. Agent's `PC_HCode.js` hand-rolled its own assembler despite the mode strings existing, which suggests the mode set was incomplete; add a fourth mode only when a recorded trace cannot be expressed in `passthrough | debounce | accumulate`.
9. **Audio cut window and pad defaults.** Measure `head_pad_ms`, `tail_pad_ms` and `max_clip_ms` against two or three games with known voice-line lengths. These are global host knobs, not per-profile hints, so the answer is one measured default per knob plus the flag to change it.

### When to stop

The smallest genuinely useful build: **one profile, one hook, text only — MAGES STEINS;GATE (Steam, 32-bit) reading correctly over the WebSocket.** A `profile.toml` with executable name, SHA-256, and one `Interceptor.attach` descriptor; the agent shipping raw bytes plus a label; the SC3 codes/controls walk in `decoder.py` with its `charset.txt`, because for this engine there is no correct sentence without it; `assemble.py` in `debounce`; `egress.py` emitting the four-field Agent envelope over the WebSocket. No geometry, no audio, no H-code, no clipboard, no overlay. If that reads STEINS;GATE into an unmodified GameSentenceMiner, everything after it is additive and independently sheddable — geometry, then audio, then the H-code parser, in that order. The resolve cache, safe known-text search with the `/R` acquisition it needs, and deferred resolution stay on the explicitly-later list; none of them is on the path to that first sentence.

Signals the design is wrong rather than merely incomplete:

- **Most profiles need a `decoder.py` rather than a declared encoding and a table.** The descriptor vocabulary is wrong, and an escape hatch used by the majority is really the interface. Stop adding fields; re-derive the vocabulary from ten real games at once.
- **Every second game needs a new assembly mode.** Line assembly is not a mode-enum problem. Replace D10's enum with an explicit per-hook state machine before growing it further.
- **A per-glyph hook visibly stutters the game.** The one-JS-callback-per-glyph shape is wrong: batch inside the agent and send per line, or move to a coarser hook. A lock on the render path is not fixed by more milestones.
- **Hash pinning refuses more often than it protects.** If profiles go stale every patch, split identity into must-match (arch, module, executable name) and advisory (hash), and keep the pin only where it is actually load-bearing — fixed data RVAs and geometry offsets.
- **Decode needs information only the agent can compute** (a length that depends on decoded content, a charset walk that must run in-target) in more than a rare case. D4's split is leaking; ship a bounded length walker into the agent deliberately rather than eroding the rule game by game.
- **Nobody consumes the `beehook` extras.** Drop geometry, keep the base envelope, and the tool gets smaller instead of larger.

The healthy end state is that adding a game stops being reverse engineering and becomes writing a profile. When that happens, freeze the framework.
