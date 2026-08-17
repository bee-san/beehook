# Coordinate contract and implementation handoff

This document freezes beehook's coordinate boundary against the current upstream implementations. It is design-only: no upstream source is copied into beehook.

## Pinned evidence

Inspected 2026-08-16:

| Repository | Revision | Evidence | License/provenance |
|---|---|---|---|
| [`bee-san/beehook`](https://github.com/bee-san/beehook) | `c7cd8d0575265df2a2d45b8f04ca32753959adb5` (`main`, default) | `plans/beehook.md`; repository root | No `LICENSE` exists at this revision.[1] Public source is not permission to copy third-party implementation code. |
| [`AuroraWright/owocr`](https://github.com/AuroraWright/owocr) | `0339f3412bf68c2385e88b59f4c59e4e1c2fe946` (`master`, default) | `owocr/ocr.py:33-119`; `owocr/run.py:2855-2857` | Root `LICENSE`: GPL-3.0.[7] Inspect concepts and public data shape only; do not copy implementation code into beehook.[2][6] |
| [`bpwhelan/GameSentenceMiner`](https://github.com/bpwhelan/GameSentenceMiner) | `d0ba388863b26f19ab5b58fbd8217d654317abb8` (`main`, default) | `electron-src/main/ui/text_geometry.ts:1-242`, `electron-src/main/main.ts:3128-3156`, `GameSentenceMiner/gametext.py:655-677`, `GameSentenceMiner/util/overlay/get_overlay_coords.py:811-866` | Inspect the compatibility interface and independently implement it. No dependency source is reused by this design-only change.[3][4][5] |

The compatibility field names below are an interoperability interface. They are reimplemented from this written contract and golden fixture, not copied from GPL implementation code. If beehook later adopts a license compatible with copying GPL code, that must be an explicit repository decision made before any such copy. This is engineering provenance guidance, not legal advice.

## OwOCR is not the wire contract

OwOCR's generic result is a Python dataclass hierarchy.[2]

```text
OcrResult
  image_properties: ImageProperties
  engine_capabilities: EngineCapabilities
  paragraphs: Paragraph[]
    bounding_box: BoundingBox
    lines: Line[]
      bounding_box: BoundingBox
      words: Word[]
        text, bounding_box, separator?, symbols?: Symbol[]
```

`BoundingBox` uses normalized floating-point `center_x`, `center_y`, `width`, `height`, and optional `rotation_z`; `ImageProperties` carries image dimensions and optional screen/window placement.[2] OwOCR's JSON output is `dataclasses.asdict(OcrResult)`.[6]

beehook must not pretend its engine-logical integer rectangles are that hierarchy. GSM's `dict_from_ocr` name is an ingress metadata slot, not a requirement that its value be an OwOCR `OcrResult`. GSM deliberately accepts a separate precomputed value with `schema: "gsm_overlay_coords_v1"` in that slot.

## Frozen wire decision

Emit both forms in the same WebSocket line frame:

1. `beehook.geometry`: the native, lossless geometry object. For zero translation drift it is exactly the public `gsm_text_geometry_v1` field vocabulary, but independently produced by beehook.
2. Top-level `dict_from_ocr`: the derived `gsm_overlay_coords_v1` compatibility payload.

```jsonc
{
  "process_path": "D:\\games\\Game.exe",
  "id": "Game.exe",
  "sentence": "【Ａキタ。】",
  "type": "copyText",
  "dict_from_ocr": { "$ref": "../docs/fixtures/gsm-overlay-coords-v1.json" },
  "beehook": {
    "v": 1,
    "seq": 1,
    "geometry": { "$ref": "../docs/fixtures/gsm-text-geometry-v1.json" }
  }
}
```

Why both:

- GSM's generic WebSocket listener already reads `data["dict_from_ocr"]` and passes it unchanged to the overlay pipeline (`gametext.py:655-677`). This is the no-GSM-change path.[5]
- GSM's own built-in engine hook similarly derives `dict_from_ocr` from native `textGeometry` before submitting text (`main.ts:3142-3156`).[3]
- Nesting the compatibility value only below `beehook` would require a GSM change and would silently fall back to OCR today.
- Keeping native geometry avoids throwing away engine indexes, logical bounds, and line-to-glyph ranges. Consumers that do not understand either optional key continue to use `sentence`.

This supersedes the old invariant that `beehook` is the only additive top-level key. The stable compatibility prefix is now `{process_path,id,sentence,type}`; consumers must ignore additional keys. `dict_from_ocr` is reserved compatibility metadata and all beehook-specific non-compatibility fields still live below `beehook`.

## Native geometry: `gsm_text_geometry_v1`

Exact field spellings and types:

```json
{
  "schema": "gsm_text_geometry_v1",
  "coordinateSpace": {
    "kind": "engine-logical",
    "width": 1280,
    "height": 720
  },
  "bounds": { "x": 100, "y": 200, "width": 80, "height": 30 },
  "lines": [
    {
      "bounds": { "x": 100, "y": 200, "width": 80, "height": 30 },
      "glyphStart": 0,
      "glyphEnd": 3
    }
  ],
  "glyphs": [
    { "engineIndex": 2, "text": "Ａ", "x": 100, "y": 200, "width": 20, "height": 30 },
    { "engineIndex": 3, "text": "キタ", "x": 120, "y": 200, "width": 40, "height": 30 },
    { "engineIndex": 4, "text": "。", "x": 160, "y": 200, "width": 20, "height": 30 }
  ],
  "producer": {
    "kind": "engine-hook",
    "version": 1,
    "integrationId": "mages-steins-gate-steam"
  }
}
```

Corrections to the earlier plan:

- schema is `gsm_text_geometry_v1`, not `beehook_text_geometry_v1`;
- `coordinateSpace`, `engineIndex`, `glyphStart`, `glyphEnd`, `integrationId`, `width`, and `height` are camelCase/current names;
- `lines[]` has bounds and a half-open glyph range, not line text;
- there is no `exact` field in the current contract;
- glyph text is optional in the generic interface, but beehook emits it whenever it has an exact engine-glyph mapping;
- `glyphStart`/`glyphEnd` index `glyphs[]`, never Python/JavaScript string positions and never the authoritative `sentence`.

Sanitization limits mirrored as compatibility requirements from the current consumer: at most 2,000 glyphs/lines; coordinate-space dimensions `1..16384`; integer coordinates within `-32768..32768`; positive rectangle dimensions; glyph dimensions at most 4096; glyph text length `1..32` when present; `integrationId` length `1..128`.

## Overlay compatibility: `gsm_overlay_coords_v1`

The exact output is frozen in `docs/fixtures/gsm-overlay-coords-v1.json`:

- `coordinate_space.mode` is exactly `source_content`;
- `source_width` and `source_height` are positive engine-logical dimensions;
- every line has non-empty `text`, a `bounding_rect`, and non-empty `words`;
- every word has non-empty `text` and a `bounding_rect`;
- axis-aligned rectangles are four explicit clockwise corners: top-left `(x1,y1)`, top-right `(x2,y2)`, bottom-right `(x3,y3)`, bottom-left `(x4,y4)`;
- `producer` is `{kind:"engine-hook", version:1, integrationId:"<non-empty profile id>"}`;
- `bypass_ocr` is the boolean `true`.

GSM's forced-bypass trust check is all-or-nothing: schema, `bypass_ocr`, producer kind/version, and non-empty `integrationId` must all match.[4] Separately, usable `source_content` projection requires positive source dimensions and valid line/word rectangles.[3] Missing or malformed metadata can therefore look like a slow OCR fallback rather than a transport failure.

The envelope `sentence` remains authoritative. Overlay line text is the concatenation of exact visible glyph texts and can omit controls, inserted speaker brackets, spaces, or ruby readings. Never manufacture boxes to make its length match `sentence`.

When exact glyph text/boxes are unavailable, do not claim glyph precision. A line-level source may emit one word whose text and rectangle equal the exact line. Estimated proportional glyph slicing is out of scope for v1 because neither frozen GSM schema has an `exact` discriminator.

## Data flow and module ownership

```text
reader/Frida snapshot
  -> GeometrySnapshot (validated engine indexes + signed integer measurements)
  -> geometry.native_geometry(...)
       -> NativeTextGeometry (`gsm_text_geometry_v1`)
  -> gsm_compat.overlay_adapter(...)
       -> OverlayCoordinates (`gsm_overlay_coords_v1`)
  -> egress.line_frame(...)
       -> sentence + top-level dict_from_ocr + beehook.geometry
```

No adapter reads target memory. Snapshot acquisition, validation, decoding, geometry construction, adaptation, and egress are separate stages. A geometry failure appends a diagnostic and emits the text frame without either geometry key.

## Exact implementation and test plan

### Card 1: package, profiles, decoding, assembly

Create:

- `pyproject.toml`
- `src/beehook/__init__.py`, `__main__.py`, `cli.py`
- `src/beehook/model.py`: immutable decoded-line, diagnostic, stream-id, glyph-measurement models; no GSM serialization here
- `src/beehook/hookspec.py`, `profile.py`, `decode.py`, `assemble.py`
- `tests/test_profile.py`, `test_decode.py`, `test_assemble.py`
- `tests/fixtures/profiles/` and fake-clock fixtures

Linux CI: all parser, bounds, path-containment, hash-selection, decode, assembly, queue, and deterministic-clock tests. Windows: CLI smoke and executable identity integration only.

### Card 2: Windows MAGES reader and SC3 profile

Create:

- `src/beehook/platform/base.py`: process/memory/window protocols
- `src/beehook/platform/windows.py`: minimal-rights process handle, module/window lookup, region query, exact-length reads
- `src/beehook/reader.py`: bounded poll loop and one-pass snapshot transaction
- `profiles/mages-steins-gate-steam/profile.toml`, `decoder.py`, `charset.txt`, `NOTICE.md`, `EVIDENCE.md`
- `tests/fakes/memory.py`, `tests/test_reader.py`, `tests/test_mages_decoder.py`
- `tests/windows/test_reader_integration.py`

Linux CI: scripted torn reads, retry limit, short read, stale/unreadable region, target exit, oversized-count refusal, signed positions, invalid scales, controls/ruby/compound mapping, and text-only fallback. Windows only: x86 target from x64 host, real `VirtualQueryEx`/`ReadProcessMemory`, window/client lookup, pinned game acceptance. Never mark proprietary-game acceptance executed without that exact build.

### Card 3: native geometry and compatibility adapter

Create:

- `src/beehook/geometry.py`: sanitize measurements, union bounds, vertical-centre line grouping, native DTO construction
- `src/beehook/gsm_compat.py`: the only module that knows `gsm_text_geometry_v1`, `gsm_overlay_coords_v1`, and their exact casing
- `src/beehook/schema/gsm_text_geometry_v1.json`, `gsm_overlay_coords_v1.json`
- `tests/test_geometry.py`, `tests/test_gsm_compat.py`
- `tests/fixtures/gsm-text-geometry-v1.json`, `gsm-overlay-coords-v1.json`
- `tests/windows/render_geometry_debug.py`: opt-in diagnostic artifact, not production UI

Linux CI: golden equality against both docs fixtures; clockwise corner ordering; union and half-open ranges; compound glyph text; controls with no boxes; non-finite/non-integer/zero-area/over-limit rejection; scales `1.0`, `1.5`, `0.75`; native-to-overlay determinism; each trust marker removed in turn. Windows only: draw debug rectangles against the exact game at native and non-native client sizes and record evidence.

### Card 4: egress integration

Create:

- `src/beehook/egress.py`
- `tests/test_egress.py`
- `tests/integration/test_gsm_websocket_contract.py`

The golden frame must contain both top-level `dict_from_ocr` and `beehook.geometry`. The integration test should run a tiny independent consumer that follows GSM's `gametext.py:655-677` behavior: parse `sentence`, extract top-level `dict_from_ocr`, validate forced-bypass markers, and ignore `beehook`. Also test a four-field Agent-style consumer ignoring both additions. This test is platform-neutral and runs on Linux CI. Final Windows acceptance points a pinned GSM build at beehook and proves OCR initialization is not called.

### Card 5: Frida hook path and hardening

Create/modify:

- `agent/agent.js`, `src/beehook/session.py`, `hookspec.py`, `profile.py`
- `tests/test_agent_messages.py`, `tests/test_fault_matrix.py`
- `tests/windows/test_frida_synth.py`

Linux CI: sanitize captured message fixtures, malformed geometry degradation, bounded queues, and egress goldens. Windows only: x86/x64 synthetic target, real attach/readiness/signature uniqueness, same-event text/geometry pairing, detach/target-exit, and blocked-injection degradation to the reader path.

## Release gates and ordering

1. Freeze provenance and fixtures (this document) before production code.
2. Land platform-neutral models/profile/decode/assembly.
3. Land Windows abstractions plus fake-memory reader before proprietary profile claims.
4. Land native geometry and adapter together; neither ships without golden contract tests.
5. Land egress with both keys and Linux consumer-contract integration.
6. Verify Windows synthetic target.
7. Verify the exact proprietary game at two client sizes and record `EXECUTED YES/PARTIAL/NO` per check.
8. Verify pinned GSM end to end with OCR construction instrumented; only then claim zero-change OCR bypass.

Every card runs `python -m pytest`, its focused tests, and `git diff --check`. Platform skips are explicit: a skipped Windows suite is not evidence of live compatibility.

## Decision gates

- Repository license: unresolved because beehook has no `LICENSE`; resolve before accepting copied code or external contributions. Independent implementation from this interface description can proceed.
- Tier-1 estimated geometry: deferred until a versioned schema can communicate precision; v1 emits only exact glyph boxes or one exact line box.
- Consumer evolution: if GSM renames this interface, add a new adapter/schema rather than mutating v1 field meaning.

## Sources

[1] https://github.com/bee-san/beehook/tree/c7cd8d0575265df2a2d45b8f04ca32753959adb5 — bee-san/beehook at c7cd8d0
[2] https://github.com/AuroraWright/owocr/blob/0339f3412bf68c2385e88b59f4c59e4e1c2fe946/owocr/ocr.py — OwOCR generic result hierarchy at 0339f34
[3] https://github.com/bpwhelan/GameSentenceMiner/blob/d0ba388863b26f19ab5b58fbd8217d654317abb8/electron-src/main/ui/text_geometry.ts — GSM text geometry contract at d0ba388
[4] https://github.com/bpwhelan/GameSentenceMiner/blob/d0ba388863b26f19ab5b58fbd8217d654317abb8/GameSentenceMiner/util/overlay/get_overlay_coords.py — GSM overlay bypass contract at d0ba388
[5] https://github.com/bpwhelan/GameSentenceMiner/blob/d0ba388863b26f19ab5b58fbd8217d654317abb8/GameSentenceMiner/gametext.py — GSM generic WebSocket intake at d0ba388
[6] https://github.com/AuroraWright/owocr/blob/0339f3412bf68c2385e88b59f4c59e4e1c2fe946/owocr/run.py — OwOCR JSON output at 0339f34
[7] https://github.com/AuroraWright/owocr/blob/0339f3412bf68c2385e88b59f4c59e4e1c2fe946/LICENSE — OwOCR GPL-3.0 license at 0339f34
