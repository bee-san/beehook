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

## Scope, deliberately

Windows PC visual novels. Not emulators, not Unity or Unreal, not browser-engine games, not
Android. That is what removes trap breakpoints, an exception handler, JIT block hooking, and a
managed-runtime reflection layer from the design — the single largest simplification in it.

This is process-local instrumentation of software on your own machine, for translation,
accessibility, and language learning. It is not built for and should not be pointed at
anti-cheat-protected or multiplayer titles.

## Attribution

The analysed projects are credited above and linked. Textractor and 0xDC00/agent's script corpus
are GPL, and the pinned OwOCR revision is GPL-3.0; the design documents describe mechanisms and
compatibility interfaces so beehook can be implemented independently rather than copying their
source. beehook itself currently has no `LICENSE`; choosing one is a required provenance decision
before copied code or external contributions are accepted. Any charset or glyph table added later
carries its upstream licence and must ship the corresponding notice alongside it.
