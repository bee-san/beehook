# EVIDENCE — mages-steins-gate-steam

Provenance and live-validation status for this profile. The point of this file
is the failure mode both source documents name: a wrong read address "produces
plausible garbage text, which is worse because it looks like it works." No
automated check can distinguish an untested profile from a correct one, so
recorded live evidence is the only signal there is.

## Live validation status

**EXECUTED: NO.** No proprietary STEINS;GATE executable, no Windows host, and no
running game process are available in this environment. Every value below is
transcribed from `docs/mages-ocrless-hook-analysis.md` (the pinned RE handoff),
NOT independently re-derived here. `[meta].status` is therefore `unverified` and
must stay so until a future operator validates the exact pinned Steam build live
on Windows and records every requirement below:

- Confirm the installed `Game.exe` matches the pinned SHA-256 and record the
  game version, date, operator, and beehook version or commit.
- Read the count/codes, metrics, positions, and render-scale RVAs from that
  running process; establish the array write order needed by the reader's
  consistency check.
- Compare decoded dialogue with the visible game for plain, speaker, ruby,
  wrapped, choice, backlog, phone-mail, and menu text, including repeated lines
  and measurement passes.
- Compare emitted glyph and line rectangles with the visible game at 1280x720
  and 1920x1080.
- Add the tested scenes and client sizes to a `[[meta.verified_on]]` entry in
  `profile.toml`, with its required `date`, `by`, and exact `sha256` fields.

No current beehook CLI command performs this validation or writes that evidence.

The non-invasive Win32 smoke harness is opt-in and requires an operator-selected
process; it does not imply profile validation:

```text
set BEEHOOK_WINDOWS_PID=<pid>
set BEEHOOK_WINDOWS_MODULE=Game.exe
pytest tests/integration/test_windows_live.py -v
```

| Check | Status | Note |
|---|---|---|
| Installed copy hashes to the pinned SHA-256 | NOT EXECUTED | needs the real Steam build |
| Count/codes RVAs resolve and read for the pinned hash | NOT EXECUTED | needs Windows + running game |
| Array write order (count before/after contents) | NOT EXECUTED | decides whether the reader seqlock is sound (plan M6 bite) — the one thing that cannot be settled on Linux |
| Measurement pass writes these arrays / idle window absorbs it | NOT EXECUTED | reader has no hook argument to filter on |
| Decoded dialogue matches on screen (plain / speaker / ruby) | NOT EXECUTED | run fixtures first, game second |
| Geometry alignment at 1280x720 and 1920x1080 | NOT EXECUTED | 1080p is the run that proves anything (scale != 1.0) |

## Pinned identity (from the RE handoff, unverified here)

| Property | Value |
|---|---|
| Game | STEINS;GATE, Steam for Windows, app `412830` |
| Executable | `Game.exe` |
| Architecture | x86 / `ia32` |
| File version | `1.0.0.1` |
| SHA-256 | `cbbc5dab18edc344d05c01d4d08819fbc0a68a78741956831752986009b69e16` |

## Data arrays (per-build, hash-pinned; observed RVAs, this build only)

| Array | Element | Stride | RVA |
|---|---|---|---|
| glyph count | `uint32` | — | `0x12F51B4` |
| character / control codes | `uint16` | 2 (`+2i`) | `0x12F51B8` |
| glyph metrics | four `int32` | 16 | `0x12F8098` (width `+0x08`, height `+0x0C`) |
| glyph positions | `int32 x`, `int32 y` (**signed**) | 8 | `0x12FFD98` |
| render scale X / Y | `float32` | — | `0x121DC28` / `0x121DC2C` |

Engine capacity: 2000 glyphs. Clamp every read.

The metric record is read `+0x08` (effective advance) for width and `+0x0C` for
height (advance boxes, which tile without gaps); `+0x00` is base ink width and is
what a `width_source = "ink"` selection would use.

## Charset / compound provenance

sc3tools (MIT). See `NOTICE.md`. `charset.txt` and `compound.map` currently ship
as documented placeholders and must be replaced with the full 2895-entry table
(34 overrides resolved into plain indices at author time) and 22-entry compound
map before live use.

## Reader-path limitations (belong in [meta].known_issues, not a heuristic)

- Two identical consecutive lines are indistinguishable: the arrays do not change
  between them, so a legitimate repeat reads as no event at all. The Frida hook
  path (Card 5 / M11) sees the call and does not have this problem.
- The measurement-vs-displayed discriminator is a function argument the poller
  cannot see. The substitute is geometric (a measurement pass positions near the
  origin) and weaker; it must be proven live across choices, backlog, phone-mail,
  and menus, not dialogue alone.
