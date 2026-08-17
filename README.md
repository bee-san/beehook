# beehook

An OCRless text hooker for Windows visual novels.

"OCRless" means every character comes from a real value in the game's own address space — a
function argument, an engine string buffer, or an already-laid-out glyph array — and never from a
screenshot. The text is therefore exact rather than recognised, it is available before the frame
is drawn, and it costs no OCR engine, no API key, and no GPU. Where the engine keeps its own
post-layout glyph rectangles, beehook emits those too, so an overlay can position words exactly
over the game's text without OCR at all. Each committed line optionally carries a captured voice
clip.

**Status:** the installable Python 3.11+ host-side core now includes strict profile loading and
selection, bounded decoding and line assembly, sanitized diagnostics, deterministic synthetic
targets, `doctor`/`synthetic` CLI workflows, AGTH/Textractor H-code parsing, and the
descriptor-driven Frida agent (`src/beehook/agent/agent.js`) with its host-side config compiler.

The agent's resolution, unique-signature gate, bounds-checked reads, length modes, stream
identity, and install/remove/detach lifecycle are proven by a Node `--test` suite driving the
agent against a *synthetic* Frida address space on Linux (`tests/agent/`), surfaced through
`pytest` via `tests/test_agent_js.py`. **This is not Windows execution.** The agent has **not**
been run under real Frida/QuickJS against a real Windows x86 or x64 target on this runner — no
Windows host, Frida runtime, or game was available, so no `attach`/`spawn` against a live process
has been performed or verified. The synthetic harness models the Frida surface the agent touches
faithfully enough to catch a bounds or uniqueness bug, but a green suite here proves the agent's
*logic*, not that injection succeeds on Windows. The `attach`/`spawn` process lifecycle wiring on
the Windows platform boundary (`profiles`, live `attach`, `hook`) remains unexecuted and is the
next verification step whenever a Windows + Frida runner is available.

## Layout

| Path | What it is |
|---|---|
| `plans/beehook.md` | The design and build plan. Twelve parts, ~2,700 lines. Start here. |
| `docs/` | Prior-art analyses plus the pinned coordinate contract and fixtures. |
| `src/beehook/` | Installable platform-neutral host core and CLI. |
| `tests/` | Linux-safe unit, boundary, deterministic-clock, synthetic-target, and CLI coverage. |

### The prior-art analyses

These were written first, to make building a fourth tool cheap rather than exploratory.

| Document | Subject |
|---|---|
| `docs/textractor-architecture.md` | [Textractor](https://github.com/Artikash/Textractor) — DLL injection, prologue patching, the hook-descriptor-as-data idea, the AGTH hook-code grammar, sentence assembly |
| `docs/building-a-text-hooker.md` | The same material as a build guide: the decisions, the load-bearing mechanisms, and the mistakes that are expensive to discover late |
| `docs/agent-text-hooker-architecture.md` | [0xDC00/agent](https://github.com/0xDC00/agent) — script-driven Frida hooking, the host/agent split, line-assembly modes, H-code reuse, the WebSocket egress envelope |
| `docs/mages-ocrless-hook-analysis.md` | [GameSentenceMiner](https://github.com/bpwhelan/GameSentenceMiner)'s OCRless MAGES hook — hash-pinned target identity, hooking after layout, exact text plus per-glyph geometry, host-side re-validation |
| `docs/coordinate-contract.md` | Pinned OwOCR/GSM evidence, exact native and overlay field names, wire placement, provenance boundary, fixtures, and downstream implementation/test plan |

## Shape of the design

- **Frida** injects one small JavaScript agent that resolves addresses, installs
  `Interceptor.attach` hooks, and performs bounds-checked reads. A **Python** host owns
  everything else. The agent never decodes text — it ships raw bytes plus an encoding label, so
  no codec, charset table, or control-code walker lives inside the game.
- A second acquisition path needs no injection at all: for engines that keep their glyph state in
  known arrays, the host reads them directly with `ReadProcessMemory`.
- **Profiles are data.** One directory per game holding a `profile.toml` that declares target
  identity, a SHA-256 build pin, hook descriptors, encoding, and line-assembly policy. Identity
  is fail-closed: hash the executable, resolve exactly one profile or refuse.
- **AGTH/Textractor H-codes** are parsed host-side into the same internal descriptor a profile
  declares, so the tool works on games nobody has written a profile for.
- Egress preserves 0xDC00/agent's four-field WebSocket prefix. Exact native geometry lives in the
  additive `beehook` object, while a top-level `dict_from_ocr` compatibility payload lets GSM's
  existing generic WebSocket listener bypass OCR without modification.

First target: **MAGES STEINS;GATE** (Steam, 32-bit), which the GameSentenceMiner analysis already
documents down to signatures, data RVAs, and control-code semantics.

## Install and run

Requires **Python 3.11+**. The host core is platform-neutral and installs with no compiled
dependencies; `frida` is an optional extra pulled in only for the Windows injection path.

```bash
# From a built wheel (see "Building" below) or, once published, from an index
pip install beehook            # host core only
pip install "beehook[frida]"   # add the Windows acquisition runtime (Windows only)

# From a source checkout
pip install -e ".[dev]"        # editable install + pytest
```

The single entry point is the `beehook` console script:

```bash
beehook --version
beehook doctor       # JSON capability/environment report (frida, platform, schema)
beehook synthetic    # run a deterministic, platform-neutral end-to-end target (no game needed)
beehook synthetic --scenario partial_read   # exercise a representative failure path
beehook attach --exe Game.exe                # Windows: attach to a running target
beehook attach --exe Game.exe --spawn        # Windows: spawn, then attach
beehook hook --hcode "/HQN@0x401000"         # ad-hoc AGTH/Textractor H-code, no profile
```

`beehook doctor` never fails closed silently: on a non-Windows host it reports
`"windows_acquisition": false` with an explanatory diagnostic rather than pretending the
capability exists. Use `doctor` + `synthetic` to validate an install anywhere; the `attach`/`hook`
acquisition commands require Windows + Frida.

### Building

```bash
python -m build            # produces dist/beehook-0.1.0-py3-none-any.whl and .tar.gz
```

The optional per-line audio helper has a small native component under
`native/beehook-audio/` (Windows WASAPI process-loopback capture). It is built separately with
CMake and is not required for text or coordinates:

```bash
cmake -S native/beehook-audio -B native/beehook-audio/build && cmake --build native/beehook-audio/build
ctest --test-dir native/beehook-audio/build --output-on-failure
```

## GSM (GameSentenceMiner) integration

beehook is the **WebSocket server**; GSM (or any client) connects to it over loopback. Every
committed line is broadcast as a single JSON frame that preserves 0xDC00/agent's four-field
prefix, so GSM's existing generic WebSocket listener ingests it **without any OCR and without
modification**:

1. Start beehook against your target (or `beehook synthetic` to try the flow with no game). It
   binds `127.0.0.1` on an OS-assigned port by default — never a wildcard or a routable address.
2. Point GSM's WebSocket text source at `ws://127.0.0.1:<port>`.
3. Each frame carries the exact sentence in `sentence`, a top-level `dict_from_ocr` payload
   (`schema: "gsm_overlay_coords_v1"`) that GSM's overlay path consumes directly, and an additive
   `beehook.geometry` object with the lossless native rectangles. When the engine exposes
   post-layout glyph rectangles, an overlay can position words exactly over the game's text with
   no OCR at all.

The wire shape, field vocabulary, provenance boundary, and golden fixtures are frozen in
`docs/coordinate-contract.md`. The bind-is-loopback-only, wildcard-refused, and
restart-after-close behaviors are covered by executed tests (`tests/test_egress_transport.py`),
and an executable GSM-style consumer validates the coordinate round trip end to end
(`tests/integration/test_gsm_websocket_contract.py`).

### The coordinate contract, in one paragraph

beehook emits geometry in **engine-logical source space** (e.g. a 1280×720 logical canvas),
independent of the client's physical window size or DPI scale. A native 1280×720 @ 1.0× client and
a 1920×1080 @ 1.5× client both project into the *same* logical rectangles, so an overlay never has
to guess a scale factor. Debug-overlay SVGs proving this at both sizes are checked in under
`docs/fixtures/overlay-debug/` and regenerated deterministically by
`python -m tests.generate_overlay_artifacts`.

## Authoring a profile

Profiles are **data**, one directory per game, resolved fail-closed by executable identity. The
format is deliberately repo-shaped so it can become a shared, CI-validated collection later; today
it is local-only. Two ranks are searched, rank 1 winning:

| Rank | Location | Purpose |
|---|---|---|
| 1 | `%APPDATA%/beehook/profiles/<id>/` | Your own profiles; always wins |
| 2 | `profiles/<id>/` inside the installed package | Ships with the tool |

A profile directory (see `profiles/mages-steins-gate-steam/` for the reference):

```text
profiles/<id>/
  profile.toml     schema, identity, SHA-256 build pin, hook descriptors, encoding, assembly
  decoder.py       optional — a pure host-side codes→text walk for engines that need one
  charset.txt      optional — the flat code→character table the decoder indexes
  NOTICE.md        attribution for any table/charset lifted from an upstream project
```

Key `profile.toml` rules, each fail-closed:

- `schema = 1` — a profile is loaded only if `schema ≤ SCHEMA_MAX` for the build, else refused
  naming both numbers.
- `[target]` declares `arch` (`ia32`/`x64`), `module`, `executable_names`, and `known_sha256`.
  Identity is exact: the executable is hashed and resolves to exactly one profile or is refused. A
  fixed RVA is only legal alongside a `known_sha256` pin.
- `[[hook]]` descriptors carry a `resolve` block (`signature` pattern, `export`, or hash-pinned
  `rva`), length mode, encoding, and an `[hook.assembly]` policy (`passthrough`/`debounce`/
  `accumulate`). AGTH/Textractor H-codes parse into the same internal descriptor, so a game with
  no profile still works via `beehook hook --hcode …`.
- `encoding` selects the host-side decoder: `cp932`, `utf-16-le`, `table:charset.txt`, or
  `decoder:decoder.py`. A `decoder.py` is one pure function returning text plus optional per-glyph
  text keyed on **engine glyph index**; a raised exception is caught, logged once, and drops the
  line — it can never take the session down.

## Support matrix

| Runs on | Text/coordinates | Windows acquisition (`attach`/`hook`) | Optional audio |
|---|---|---|---|
| Linux / macOS | ✅ host core, synthetic target, GSM egress, coordinate/overlay tooling | ❌ refused with a clear `PlatformError` | ❌ native helper is Windows-only |
| Windows x64 | ✅ | ✅ with `frida` installed; hooks x64 targets | ✅ (WASAPI process loopback) |
| Windows x86 (32-bit target) | ✅ | ✅ with a 32-bit-capable Frida; MAGES STEINS;GATE is a 32-bit target | ✅ |

The Windows injection path needs `pip install "beehook[frida]"` and a Frida runtime whose
bitness matches the target (a 32-bit game needs 32-bit Frida). External process reads use the
**minimal** rights `PROCESS_QUERY_INFORMATION | PROCESS_VM_READ` — no write, no `VM_OPERATION`, no
`ALL_ACCESS` — and inject no code on the reader path.

## Troubleshooting

- **`Windows acquisition is unavailable on this platform`** — expected off Windows; the host core,
  `synthetic`, and egress still work. Run `beehook doctor` to see the full capability report.
- **Profile refused / "ambiguous identity"** — the installed executable's SHA-256 does not match
  the profile's `known_sha256`, or two processes share the target name. Re-hash the executable and
  update the pin, or disambiguate by PID.
- **Frida attach fails on a 32-bit game** — install a 32-bit-capable Frida; bitness must match the
  target.
- **GSM sees no text** — confirm GSM points at `ws://127.0.0.1:<port>` with the port beehook
  logged (default is OS-assigned), and that a firewall is not blocking loopback.
- **`beehook profiles`** currently reports "not implemented in this build yet" — the resolver
  ranks above are wired, but the listing subcommand is a declared stub, not a bug.

## Scope, deliberately

Windows PC visual novels. Not emulators, not Unity or Unreal, not browser-engine games, not
Android. That is what removes trap breakpoints, an exception handler, JIT block hooking, and a
managed-runtime reflection layer from the design — the single largest simplification in it.

This is process-local instrumentation of software on your own machine, for translation,
accessibility, and language learning. It is not built for and should not be pointed at
anti-cheat-protected or multiplayer titles.

## Security and anti-cheat warning

**Read this before pointing beehook at any game.**

- **Never use beehook with anti-cheat-protected or multiplayer games.** The Windows acquisition
  path opens a handle to another process and, on the Frida path, injects a JavaScript agent into
  the target. Kernel- or user-mode anti-cheat (EAC, BattlEye, VAC, nProtect, and similar) treats
  exactly this as tampering: it can flag, suspend, or **permanently ban** your account, and can
  crash or corrupt the game. beehook has no allowlist that can make this safe — the only safe
  answer is single-player, offline, non-anti-cheat titles you own.
- **Injection is intrusive by nature.** The Frida path executes code inside the game; a profile's
  optional `decoder.py` executes arbitrary Python **in your own host process**. That is a far
  smaller blast radius than code in the game, but a `decoder.py` from a stranger is not
  reviewable without running it — treat third-party profiles with the same caution as any
  third-party code.
- **The reader path is deliberately minimal.** External `ReadProcessMemory` reads use only
  `PROCESS_QUERY_INFORMATION | PROCESS_VM_READ` and never write to or execute in the target.
  Prefer a reader-based profile over injection where an engine allows it.
- **Bugs degrade, never escalate.** A decode or audio failure drops the line with a diagnostic and
  never mutates or suppresses correct text; it must never take the session — or the game — down.

## Attribution, license, and provenance

The analysed projects are credited above and linked. Textractor and 0xDC00/agent's script corpus
are GPL, and the pinned OwOCR revision is GPL-3.0; the design documents describe mechanisms and
compatibility interfaces so beehook can be implemented independently rather than copying their
source. The GSM compatibility field names (`gsm_overlay_coords_v1`, `gsm_text_geometry_v1`) are an
interoperability interface reimplemented from the written contract in `docs/coordinate-contract.md`
and its golden fixtures — **not** copied from any GPL implementation.

**beehook itself currently ships no `LICENSE`.** This is intentional and unresolved at this
revision: choosing a license is a required provenance decision the repository must make before any
GPL (or other third-party) source is copied in, and before external contributions are accepted.
Until then, public visibility of the analysed sources is **not** permission to copy their
implementation code. Any charset, glyph, or compound table added later carries its upstream
licence and must ship the corresponding `NOTICE.md` alongside it (see
`profiles/mages-steins-gate-steam/NOTICE.md`, which credits sc3tools/MIT for the reference
charset). This is engineering provenance guidance, not legal advice.

