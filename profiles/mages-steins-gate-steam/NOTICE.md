# NOTICE — third-party resources in this profile

## charset.txt / compound.map

The MAGES/SC3 character table and compound-glyph mappings are derived from
Committee of Zero's **sc3tools** (<https://github.com/CommitteeOfZero/sc3tools>),
which is distributed under the **MIT License**. The upstream copyright notice and
license text travel with any copy of that data:

```
MIT License

Copyright (c) Committee of Zero

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Placeholder status

The `charset.txt` currently shipped in this directory is a **documented
placeholder**, not the full 2895-entry sc3tools table. It covers only the ASCII
and a small illustrative range so the profile loads and the decoder walk is
exercisable. Before any live use against STEINS;GATE, replace it with the full
sc3tools table (2895 entries) with the 34 game-specific overrides resolved into
plain indices, plus the 22-entry `compound.map`. See `EVIDENCE.md`.

## Character-variant overrides

The 34 slot-specific display-character corrections that GSM ships as
`charset_overrides.json` originate from the installed
`PC_Steam_MAGES_Steins;Gate.js` Agent script. When adopted here they must be
resolved into `charset.txt` at author time (SC3 file-format convention:
`index = code - 0x8000`), never applied at runtime, and kept distinct from the
upstream table because some source glyphs are legitimate characters in other
slots.

External MAGES implementations (`impacto`, `steinsgate_textractor`) were consulted
as engine-format references only; no implementation code is copied into beehook.
