# beehook

[![Discord](https://img.shields.io/discord/754001738184392704?logo=discord&label=Discord)](https://characterdictionary.tokyo/discord)

A host-side core for an OCRless text hooker for Windows visual novels. Live target acquisition is
not implemented in this build.

In the intended live workflow, "OCRless" means every character comes from a real value in the
game's own address space — a function argument, an engine string buffer, or an already-laid-out
glyph array — and never from a screenshot. The text can therefore be exact, available before the
frame is drawn, and require no OCR engine, API key, or GPU. Where an engine exposes post-layout
glyph rectangles, the core can serialize them so an overlay can position words without OCR. Each
committed line may eventually carry a captured voice clip; the current CLI does not acquire live
lines or wire audio into line commits.

**Status:** the installable Python 3.11+ host-side core includes the packaged MAGES profile,
strict two-rank profile loading and selection, bounded decoding and line assembly, sanitized
diagnostics, deterministic synthetic targets, GSM-compatible frame assembly, AGTH/Textractor
H-code parsing, and the descriptor-driven Frida agent (`src/beehook/agent/agent.js`) with its
host-side config compiler. The working CLI commands are `doctor` and `synthetic`.
`attach`, `hook`, and `profiles` are declared stubs that exit with status 3.

`beehook synthetic` exercises the platform-neutral identity, profile, read, decode, assembly,
geometry, and frame-building code, then prints one finite JSON report and exits. It does not bind
a port or start a WebSocket server. There is no live host coordinator yet that joins an agent or
reader to assembly, geometry, egress, and audio, and the audio modules/native helper are not wired
into CLI line commits.

The agent's resolution, unique-signature gate, bounds-checked reads, length modes, stream
identity, and install/remove/detach lifecycle are covered by a Node `--test` suite driving the
agent against a *synthetic* Frida address space (`tests/agent/`), surfaced through `pytest` on the
Linux, macOS, and Windows CI runners via `tests/test_agent_js.py`. **This is not live Windows
target execution.** The agent has **not** been run under real Frida/QuickJS against a real Windows
x86 or x64 target in this project, and no `attach`/`spawn` against a live process has been
performed or verified. The synthetic harness can catch bounds, uniqueness, and lifecycle logic
regressions, but a green suite does not prove that injection succeeds on Windows. The
`attach`/`spawn` process lifecycle wiring on the Windows platform boundary (`profiles`, live
`attach`, `hook`) remains unimplemented at the CLI boundary, not merely unverified.

## Layout

| Path | What it is |
|---|---|
| `plans/beehook.md` | The design and build plan. Twelve parts, about 3,000 lines. Start here. |
| `docs/` | Prior-art analyses plus the pinned coordinate contract and fixtures. |
| `src/beehook/` | Installable platform-neutral host core and CLI. |
| `tests/` | Cross-platform unit, boundary, deterministic-clock, synthetic-target, and CLI coverage. |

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

- The intended **Frida** path injects one small JavaScript agent that resolves addresses, installs
  `Interceptor.attach` hooks, and performs bounds-checked reads. A **Python** host owns
  everything else. The agent never decodes text — it ships raw bytes plus an encoding label, so
  no codec, charset table, or control-code walker lives inside the game. The agent and host-side
  compiler exist, but no CLI coordinator currently attaches them to a target.
- A reader component can use `ReadProcessMemory` for engines that keep glyph state in known
  arrays. It is not connected to a live CLI workflow.
- **Profiles are data.** One directory per game holding a `profile.toml` that declares target
  identity, a SHA-256 build pin, hook descriptors, encoding, and line-assembly policy. Identity
  is fail-closed: hash the executable, resolve exactly one profile or refuse.
- **AGTH/Textractor H-codes** parse host-side into the same internal descriptor a profile
  declares. The parser exists; the `beehook hook` command that would use it is still a stub.
- Pure egress frame assembly preserves 0xDC00/agent's four-field prefix. Exact native geometry
  lives in the additive `beehook` object, while a top-level `dict_from_ocr` compatibility payload
  matches GSM's generic WebSocket intake contract. The transport class exists and is tested
  independently, but no CLI command starts it.

First target: **MAGES STEINS;GATE** (Steam, 32-bit), which the GameSentenceMiner analysis already
documents down to signatures, data RVAs, and control-code semantics.

## Install and run

Requires **Python 3.11+**. The host core is platform-neutral and installs with no compiled
dependencies; `frida` is an optional extra reserved for the future Windows injection path. It
does not enable any current CLI stub.

```bash
# From a built wheel (see "Building" below) or, once published, from an index
pip install beehook            # host core only
pip install "beehook[frida]"   # optional dependency; does not enable the stubbed CLI commands

# From a source checkout
pip install -e ".[dev]"        # editable install + pytest
```

The single entry point is the `beehook` console script:

```bash
beehook --version
beehook doctor       # JSON capability/environment report (frida, platform, schema)
beehook synthetic    # print one deterministic report with a GSM-compatible frame, then exit
beehook synthetic --scenario partial_read   # exercise a representative failure path
beehook attach --exe Game.exe                # stub: prints not implemented and exits 3
beehook hook --hcode "/HQN@0x401000"         # stub: prints not implemented and exits 3
beehook profiles                              # stub: prints not implemented and exits 3
```

`beehook doctor` never fails closed silently: on a non-Windows host it reports
`"windows_acquisition": false` with an explanatory diagnostic rather than pretending the
capability exists. It also reports acquisition as unavailable on Windows because the coordinator
is not implemented. Use `doctor` and `synthetic` to validate an install anywhere.

### Building

```bash
python -m build            # produces dist/beehook-0.1.0-py3-none-any.whl and .tar.gz
```

The experimental audio subsystem has a native component under `native/beehook-audio/` for Windows
WASAPI process-loopback capture. It is built separately with CMake, is not included in the wheel,
and is not connected to the CLI or line-commit path:

```bash
cmake -S native/beehook-audio -B native/beehook-audio/build -DBUILD_TESTING=ON
cmake --build native/beehook-audio/build --config Release
ctest --test-dir native/beehook-audio/build -C Release --output-on-failure
```

The native helper requires Windows build **20348 or newer**. It captures the target process tree
by default; `--tree` is the only supported tree mode. `--no-tree` and `--include-render` are
rejected until their semantics are implemented. Building the helper does not make audio an
available beehook CLI feature.

CI runs the editable Python package and full synthetic/unit suite on Ubuntu, macOS, and Windows.
That Windows lane does not attach to a process, inject Frida, run a proprietary game, or exercise
live WASAPI capture. The separate Windows CMake/CTest job compiles the native helper and runs its
portable argument-contract test; it is build evidence, not real-game or audio-device verification.

## GSM (GameSentenceMiner) integration

The current CLI does **not** provide a WebSocket endpoint for GSM. The available compatibility
check is finite and offline:

1. Run `beehook synthetic`. It prints exactly one JSON document and exits.
2. Inspect the report's `frame` field. It contains the four Agent-compatible fields, top-level
   `dict_from_ocr` (`gsm_overlay_coords_v1`), and lossless `beehook.geometry`
   (`gsm_text_geometry_v1`) derived from deterministic glyph measurements.
3. Do not point GSM at a beehook URL yet. A live coordinator still needs to connect acquisition,
   assembly, geometry, and `EgressServer`; `synthetic` deliberately starts no blocking server.

The wire shape, field vocabulary, provenance boundary, and golden fixtures are frozen in
`docs/coordinate-contract.md`. The bind-is-loopback-only, wildcard-refused, and
restart-after-close behaviors of the standalone transport class are covered by
`tests/test_egress_transport.py`. An executable GSM-style fake consumer validates both transport
frames and the frame printed by `synthetic`; these are component/integration tests, not a live
game workflow.

### The coordinate contract, in one paragraph

The geometry serializer uses **engine-logical source space** (e.g. a 1280×720 logical canvas),
independent of the client's physical window size or DPI scale. A native 1280×720 @ 1.0× client and
a 1920×1080 @ 1.5× client project into the *same* logical rectangles. Debug-overlay SVGs proving
the transform at both sizes are checked in under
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

`beehook.profile.profile_search_roots()` returns this order, and
`beehook.profile.packaged_profiles_root()` resolves the wheel-owned fallback.

A profile directory (see `profiles/mages-steins-gate-steam/` for the reference):

```text
profiles/<id>/
  profile.toml     schema, identity, SHA-256 build pin, hook descriptors, encoding, assembly
  decoder.py       optional — a pure host-side codes→text walk for engines that need one
  charset.txt      optional — the flat code→character table the decoder indexes
  compound.map     optional — compound-glyph expansion data
  NOTICE.md        attribution for any table/charset lifted from an upstream project
  EVIDENCE.md      live-verification status and provenance notes
```

Key `profile.toml` rules, each fail-closed:

- `schema = 1` — a profile is loaded only if `schema ≤ SCHEMA_MAX` for the build, else refused
  naming both numbers.
- `[target]` declares `arch` (`ia32`/`x64`), `module`, `executable_names`, and `known_sha256`.
  Identity is exact: the executable is hashed and resolves to exactly one profile or is refused. A
  fixed RVA is only legal alongside a `known_sha256` pin.
- `[[hook]]` descriptors carry a `resolve` block (`signature` pattern, `export`, or hash-pinned
  `rva`), length mode, encoding, and an `[hook.assembly]` policy (`passthrough`/`debounce`/
  `accumulate`). AGTH/Textractor H-codes parse into the same internal descriptor, but the CLI
  `hook` workflow is not implemented.
- `encoding` selects the host-side decoder: `cp932`, `utf-16-le`, `table:charset.txt`, or
  `decoder:decoder.py`. A `decoder.py` is one pure function returning text plus optional per-glyph
  text keyed on **engine glyph index**; a raised exception is caught, logged once, and drops the
  line — it can never take the session down.

## Support matrix

| Runs on | Available CLI | Windows acquisition (`attach`/`hook`) | Audio |
|---|---|---|---|
| Linux / macOS | `doctor`, `synthetic`; platform-neutral libraries | Not available; commands exit 3 | Not available |
| Windows x64 host | Same finite CLI surface | Not ready; commands exit 3 and no live coordinator exists | Helper source only; not CLI-wired |
| Windows host with x86 target | Same finite CLI surface | 32-bit profile/agent definitions exist, but live acquisition is not implemented or verified | Helper source only; not CLI-wired |

Installing the optional `frida` dependency does not change this matrix. The reader component is
written to request only `PROCESS_QUERY_INFORMATION | PROCESS_VM_READ`, with no write,
`VM_OPERATION`, or `ALL_ACCESS`, but no CLI command currently opens that path. The audio helper
has the separate Windows build 20348 floor described above.

## Troubleshooting

- **`Windows acquisition is unavailable/not implemented`** — expected on every platform in this
  build. Run `beehook doctor` for the capability report; use `synthetic` for the finite frame test.
- **Profile refused / "ambiguous identity"** — the installed executable's SHA-256 does not match
  the profile's `known_sha256`, or two processes share the target name. Re-hash the executable and
  update the pin, or disambiguate by PID.
- **GSM sees no beehook endpoint** — expected. No CLI command currently starts `EgressServer`;
  `synthetic` prints a frame to stdout and exits.
- **`beehook profiles`** currently reports "not implemented in this build yet" — the resolver
  hierarchy and packaged profile API exist, but the listing subcommand is a declared stub.

## Scope, deliberately

Windows PC visual novels. Not emulators, not Unity or Unreal, not browser-engine games, not
Android. That is what removes trap breakpoints, an exception handler, JIT block hooking, and a
managed-runtime reflection layer from the design — the single largest simplification in it.

This is process-local instrumentation of software on your own machine, for translation,
accessibility, and language learning. It is not built for and should not be pointed at
anti-cheat-protected or multiplayer titles.

## Security and anti-cheat warning

**Read this before pointing beehook at any game.**

- **Never use beehook's acquisition components with anti-cheat-protected or multiplayer games.**
  When integrated or called directly, the Windows reader opens another process and the Frida path
  injects a JavaScript agent. Anti-cheat software can treat this as tampering and may suspend or
  **permanently ban** an account. The current CLI stubs do not make future acquisition safe.
- **Injection and profile code are intrusive.** A future Frida coordinator would execute code
  inside the game; a profile's optional `decoder.py` already represents arbitrary Python code in
  the host process when that profile is loaded. Treat third-party profiles as executable code.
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
