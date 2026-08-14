# Textractor Architecture Analysis

Repository: [`Artikash/Textractor`](https://github.com/Artikash/Textractor)

Commit analyzed: `df5b830d1757a66aa162f8081e99d42c9bd50488`
("revert the dumbest change I ever made", 2023-08-26)

Analyzed: 2026-08-14

## Executive summary

Textractor extracts in-game text by injecting a DLL into the game process,
patching the entry points of functions that handle text, and streaming the
arguments of those calls back to a host process over a named pipe.

It is a *hooking* extractor, not an OCR or draw-call extractor. It never reads
the framebuffer. Every emitted character came from a real function argument in
the game's own address space.

The design is:

```text
GUI / CLI host process
  -> CreateRemoteThread(LoadLibraryW, "texthook.dll")   [injection]
  -> named pipe pair + per-process shared memory section [IPC]
  -> engine autodetection or user /H hook code           [what to hook]
  -> MinHook + hand-written asm trampoline per hook      [interception]
  -> ThreadParam-tagged raw bytes over the pipe          [transport]
  -> per-(pid,addr,ctx,ctx2) TextThread reassembly       [sentence assembly]
  -> codepage decode, repetition filtering, flush timer  [normalization]
  -> ordered chain of extension DLLs                     [transformation]
  -> Qt text view                                        [display]
```

Four properties dominate the design and explain most of the code:

1. **The hook descriptor is data, not code.** A `HookParam` struct fully
   describes how to find a string on the stack. This is what makes hook codes
   (`/HQN936#-c*C:C@4AA:gdi.dll`) shareable text strings, and what lets the
   ~200 built-in engine hooks and the user's manual hooks run through one code
   path.
2. **Trampolines live in shared memory.** The `TextHook` objects — including
   their executable trampoline bytes — are allocated in a named
   `PAGE_EXECUTE_READWRITE` section, so the host can read hook metadata
   directly out of the game process without a round trip.
3. **Text is a stream, not a message.** A hook typically fires per-glyph or
   per-fragment. Sentence boundaries are reconstructed host-side from a
   time-based flush plus a "context" value derived from the call site.
4. **Everything downstream is a pipeline of DLLs.** The host does minimal
   processing; translation, filtering, clipboard, and overlays are all
   extensions implementing a single exported function.

## Repository layout

| Path | Role | Size |
|---|---|---|
| `texthook/` | The injected DLL: hooking, engine detection, hook search | ~24k lines |
| `texthook/engine/engine.cc` | Per-engine signature scans and hook definitions | 22,075 lines |
| `texthook/engine/match32.cc` / `match64.cc` | Architecture-specific detection dispatch | 851 / 243 |
| `host/` | Injection, pipe server, text thread assembly, hook codes | ~800 lines |
| `GUI/` | Qt5 front end, extension dispatch, hook search UX | ~1.1k lines |
| `extensions/` | 20 bundled extension DLLs, also the reference examples | ~2.5k lines |
| `include/` | Shared IPC structs (`types.h`), constants, helpers | ~400 lines |
| `text.cpp` | Every translatable UI string, selected at compile time | 1,417 lines |

Both x86 and x64 are first-class build targets, selected by
`CMAKE_SIZEOF_VOID_P` (`CMakeLists.txt:21-27`), producing
`builds/<config>_x86` and `builds/<config>_x64`. A 32-bit host can only inject
into 32-bit games and vice versa; the mismatch is detected and reported
(`host/host.cpp:203-213`).

`engine.h` declares 122 engine-specific hook installers. `engine.cc` contains
roughly 200 `NewHook()` call sites. The x86 detection path (`match32.cc`) is
where nearly all of that lives; the x64 path (`match64.cc`) supports only
PPSSPP, V8, precompiled Unity, Ren'Py, Mono, D3DX, and the generic GDI hooks.

This asymmetry is structural, not incidental: `texthook/CMakeLists.txt:12-40`
compiles `engine/engine.cc`, `util/disasm/disasm.cc`, and
`util/memdbg/memsearch.cc` **only in the 32-bit build**. The entire
engine-signature corpus and its disassembly helpers do not exist in the x64
binary. 64-bit games get autodetection for the seven cases in `match64.cc`, then
GDI, then hook search.

`texthook.dll` links MinHook (a git submodule,
`TsudaKageyu/minhook`) statically, and in release builds uses `/MT` with
`/NODEFAULTLIB:MSVCRT` so the injected DLL does not depend on the game's CRT
choice.

## Injection

`Host::InjectProcess` (`host/host.cpp:192-221`) is textbook `LoadLibrary`
injection:

1. Create/open a named mutex `VNR_HOOKMAN_<pid>`. If it already existed, the
   process is already injected — bail out.
2. `OpenProcess(PROCESS_ALL_ACCESS)`.
3. On x64 hosts, `IsWow64Process` — refuse 32-bit targets and tell the user to
   run the 32-bit build.
4. `VirtualAllocEx` a buffer, `WriteProcessMemory` the full path to
   `texthook.dll` into it.
5. `CreateRemoteThread(process, ..., LoadLibraryW, remoteData)` and wait.
6. `VirtualFreeEx`.

`ERROR_ACCESS_DENIED` from `CreateRemoteThread` is specifically interpreted as
"you need the 64-bit build" — the documented failure mode for a 32-bit process
injecting into a 64-bit one.

There is no manual mapping, no thread hijacking, no signature obfuscation. The
DLL name is on disk next to the executable and the remote thread starts at
`LoadLibraryW`. Anti-cheat-protected games are out of scope by construction.

The GUI also offers **launch-then-inject** (`GUI/mainwindow.cpp:204-243`),
optionally through [Locale-Emulator](https://github.com/xupefei/Locale-Emulator)'s
`LeCreateProcess` so Shift-JIS games run correctly without changing the system
locale. It reproduces Locale-Emulator's argument block inline (ANSI/OEM
codepage 932, `LANG_JAPANESE`, `SHIFTJIS_CHARSET`) rather than linking a
header.

Auto-attach polls every 10 seconds (`GUI/mainwindow.cpp:690`) and injects any
running process whose path appears in `SavedGames.txt` or `SavedHooks.txt`.

## DLL initialization

`DllMain` (`texthook/main.cc:119-147`) on `DLL_PROCESS_ATTACH`:

```text
1. Create mutex VNR_HOOKMAN_<pid>; abort load if it already exists (double-inject guard)
2. DisableThreadLibraryCalls
3. CreateFileMappingW(INVALID_HANDLE_VALUE, PAGE_EXECUTE_READWRITE,
                      HOOK_SECTION_SIZE, L"VNR_SECTION_<pid>")
4. MapViewOfFile(FILE_MAP_ALL_ACCESS | FILE_MAP_EXECUTE) -> TextHook[2500]
5. memset the hook array to zero
6. MH_Initialize()  (MinHook)
7. CreateThread(Pipe)
```

Step 3-4 is the load-bearing trick. `MAX_HOOK = 2500` and
`HOOK_BUFFER_SIZE = 2500 * sizeof(TextHook)`; the section is allocated at twice
that (`texthook/texthook.h:54`). The mapping is **executable** because each
`TextHook` embeds its own trampoline bytes (`BYTE trampoline[x64 ? 140 : 40]`,
`texthook/texthook.h:50`), and those bytes are executed in place.

`CreateThread` is used instead of `std::thread` with an explicit comment that
`std::thread` deadlocks here — correct, since `DllMain` holds the loader lock.

## IPC

### Objects

All names are in `include/defs.h`:

```text
pipe (dll -> host):  \\.\pipe\TEXTRACTOR_HOOK
pipe (host -> dll):  \\.\pipe\TEXTRACTOR_HOST
section:             VNR_SECTION_<pid>
mutexes:             VNR_HOOKMAN_<pid>, TEXTRACTOR_CONNECTING_PIPES
event:               TEXTRACTOR_PIPE_AVAILABLE
```

The `VNR_` prefixes are inherited from ITH/VNR, Textractor's ancestors.

Every kernel object is created with a null DACL
(`SetSecurityDescriptorDacl(&sd, TRUE, NULL, FALSE)`, `include/types.h:16-22`),
commented as "allows non-admin processes to access kernel objects made by admin
processes". This is a deliberate, documented trade: it also means any process on
the machine can open the pipes and the hook section. For a local text-extraction
tool the practical impact is low, but it is a real widening of the trust
boundary — a co-resident process can inject hook commands into any attached
game, or read the hook table.

### Connection handshake

The host runs an accept loop that re-arms itself (`host/host.cpp:79-147`):

```text
Host                                          DLL (Pipe thread)
----                                          -----------------
CreateNamedPipeW(HOOK_PIPE, INBOUND)
CreateNamedPipeW(HOST_PIPE, OUTBOUND)
SetEvent(PIPE_AVAILABLE_EVENT)
ConnectNamedPipe(hookPipe)                    lock(CONNECTING_MUTEX)
                                              WaitForSingleObject(PIPE_AVAILABLE_EVENT)
                                              CreateFileW(HOST_PIPE)
                                              CreateFileW(HOOK_PIPE)
                                              SetNamedPipeHandleState(MESSAGE mode)
ReadFile(hookPipe, &processId)   <----------   WriteFile(hookPipe, GetCurrentProcessId())
processRecordsByIds[pid] = {...}
OnConnect(pid)
CreatePipe()   // recurse: arm next pair       Engine::Hijack()
while ReadFile(hookPipe) { dispatch }          while ReadFile(hostPipe) { dispatch }
```

`CONNECTING_MUTEX` serializes the DLL side so two simultaneously-injected games
cannot both claim the same pipe instance. Because the host recreates the pipe
pair immediately after each successful connect, and both pipes are
`PIPE_UNLIMITED_INSTANCES`, arbitrarily many games can be attached at once. The
first message a DLL sends is its own PID, which is how the host associates the
pipe instance with a process record.

Both pipes are message-mode with `PIPE_BUFFER_SIZE = 50000` bytes.

### Shared memory channel

The host opens `VNR_SECTION_<pid>` read-only and maps it as
`const TextHook(&)[MAX_HOOK]` (`host/host.cpp:21-24`), guarded by the
`VNR_HOOKMAN_<pid>` mutex which the DLL also takes when mutating hook entries
(`texthook/texthook.cc:104-110`, `277-286`).

This channel exists for exactly one query: `ProcessRecord::GetHook(addr)` —
a linear scan for the `HookParam` belonging to a hook address
(`host/host.cpp:31-37`). When a text message arrives for a previously unseen
`ThreadParam`, the host needs the hook's `type`, `codepage`, and `name` to
interpret the bytes, and reads them straight out of the game's memory rather
than asking over the pipe. Passing the `HookParam` inline in every text message
would waste most of the 50 KB budget on a struct that rarely changes.

### Wire protocol

Both directions are tagged unions discriminated by the leading 4 bytes
(`include/const.h:10-12`, `include/types.h:76-117`).

Host to DLL:

| Tag | Struct | Payload |
|---|---|---|
| `HOST_COMMAND_NEW_HOOK` | `InsertHookCmd` | `HookParam` |
| `HOST_COMMAND_REMOVE_HOOK` | `RemoveHookCmd` | `uint64_t address` |
| `HOST_COMMAND_FIND_HOOK` | `FindHookCmd` | `SearchParam` |
| `HOST_COMMAND_DETACH` | bare enum | — |

`HOST_COMMAND_MODIFY_HOOK` and `HOST_COMMAND_HIJACK_PROCESS` are declared but
never sent or handled; likewise `HOST_NOTIFICATION_NEWHOOK`. They are vestigial.

DLL to host:

| Tag | Struct | Payload |
|---|---|---|
| `HOST_NOTIFICATION_TEXT` | `ConsoleOutputNotif` | `char message[500]` |
| `HOST_NOTIFICATION_FOUND_HOOK` | `HookFoundNotif` | `HookParam` + 500 wide chars |
| `HOST_NOTIFICATION_RMVHOOK` | `HookRemovedNotif` | `uint64_t address` |
| *(untagged)* | `ThreadParam` + raw bytes | extracted text |

Extracted text has **no tag**. It is matched by the `default:` arm of the
host's switch (`host/host.cpp:127-140`), and the leading 4 bytes are reinterpreted
as `ThreadParam::processId`. The notification enum values are 0–3, so a text
message from a process whose PID is 0–3 would be misparsed. In practice PID 0 is
the idle process and 4 is `System`, so this is safe — but it is an implicit
invariant, not an enforced one. The host's comment on the adjacent failure path
("probably garbage data in pipe, try again") shows the author was aware the
untagged path is the fragile one.

The `HookFoundNotif::text` field is declared `wchar_t[500]` but explicitly
documented as *not necessarily UTF-16* — it is a raw byte buffer that happens to
be typed wide so `wcsncpy_s` can be used on it (`include/types.h:109`). The
host then tries to decode it three ways (as UTF-16, as the hook's codepage, as
UTF-8) and reports whichever interpretations yield more than `STRING = 12`
characters (`host/host.cpp:102-113`).

## The hook descriptor

`HookParam` (`include/types.h:25-49`) is the central abstraction — a
declarative recipe for locating a string relative to a stack frame.

```c
struct HookParam
{
    uint64_t address;         // absolute, or relative to module/function
    int offset,               // where the data pointer sits, relative to entry stack
        index,                // extra dereference on the data pointer
        split,                // where the context discriminator sits
        split_index,          // extra dereference on the split value
        null_length;          // how many consecutive NULs terminate the string
    wchar_t module[120];
    char    function[120];
    DWORD   type;             // HookParamType bitfield
    UINT    codepage;
    short   length_offset;    // which argument holds the length
    uintptr_t padding;        // bytes to skip past a string object header
    DWORD   user_value;

    void (*text_fun)(...);    // fully custom extraction
    bool (*filter_fun)(...);  // reject this text
    bool (*hook_fun)(...);    // arbitrary side effect
    int  (*length_fun)(...);  // custom length computation
    char name[60];
};
```

The `type` bitfield (`include/const.h:14-34`) carries both interpretation and
policy:

| Flag | Meaning |
|---|---|
| `USING_STRING` | The target is a string with a length, not a single character |
| `USING_UNICODE` | UTF-16 rather than a byte encoding |
| `USING_UTF8` | Forces `codepage = CP_UTF8` at insert time |
| `BIG_ENDIAN` | Byte-swap a two-byte character |
| `DATA_INDIRECT` | Dereference the data pointer once more, at `+index` |
| `USING_SPLIT` / `SPLIT_INDIRECT` | Populate `ctx2` from `split` (and dereference) |
| `MODULE_OFFSET` / `FUNCTION_OFFSET` | `address` is relative to a module or export |
| `NO_CONTEXT` | Force `ctx = 0`, merging all call sites into one thread |
| `FIXING_SPLIT` | Force `ctx = 0` and `ctx2 = 0x10001`, fusing everything |
| `DIRECT_READ` | Poll a memory address instead of patching code |
| `FULL_STRING` | Each call delivers a complete line; append `\n` |
| `HEX_DUMP` | Render bytes as hex instead of decoding |
| `HOOK_EMPTY` | Install the patch but emit nothing (used to bootstrap dynamic hooks) |
| `HOOK_ENGINE` | Marks a hook as auto-detected, so it is excluded from `SavedHooks.txt` |
| `KNOWN_UNSTABLE` | Suppress the one-shot error report if this hook faults |

The four function pointers are only usable by built-in engine hooks — they are
raw code addresses inside `texthook.dll`, so they cannot be expressed in a hook
code. `HookCode::Generate` marks their presence with an `X` character that has
"no AGTH equivalent" and cannot be parsed back (`host/hookcode.cpp:242`).

## Hook installation and the trampoline

`TextHook::InsertHookCode` (`texthook/texthook.cc:210-233`):

1. If `MODULE_OFFSET`, resolve `GetModuleHandleW(hp.module)` and add the base;
   if `FUNCTION_OFFSET`, resolve `GetProcAddress` too. Missing module or export
   is a clean failure.
2. `VirtualProtect(location, 10, PAGE_EXECUTE_READWRITE)`.
3. `MH_CreateHook(location, trampoline, &original)` — MinHook relocates the
   overwritten prologue instructions and hands back `original`, the address to
   call to resume the real function. If the address is already hooked
   (`MH_ERROR_ALREADY_CREATED`), the existing hook is removed and it retries.
4. Patch three immediates into a template stub, copy it into the object's own
   `trampoline` array, and `MH_EnableHook`.

The stub is hand-written machine code (`texthook/texthook.cc:23-94`). The x86
version, annotated:

```asm
9c                    pushfd
60                    pushad                  ; 0x20 bytes
9c                    pushfd                  ; total pushed = 0x28
8d 44 24 28           lea eax,[esp+0x28]      ; eax = esp as it was at function entry
50                    push eax                ; -> arg: dwDatabase
b9 <this>             mov ecx,@this           ; thiscall: ecx = the TextHook*
bb <&TextHook::Send>  mov ebx,@TextHook::Send
ff d3                 call ebx
9d                    popfd
61                    popad
9d                    popfd
68 <original>         push @original
c3                    ret                     ; absolute jmp to the relocated prologue
```

`this` is baked in as an immediate because the trampoline is one-per-hook and
lives inside the `TextHook` object. `&TextHook::Send` is taken as a raw address,
which works because `Send` is non-virtual and uses the platform's `this`-in-
register convention.

The x64 stub does the same job with more ceremony: it pushes rflags and all 16
GP registers, reserves 0x20 bytes to save `xmm4`/`xmm5`, aligns `rsp` to 16
bytes (saving the old value in `rbx`), passes `this` in `rcx` and the entry
`rsp` in `rdx`, and finally `jmp qword ptr [rip]` to the original.

### Why offsets look the way they do

This stub layout is the reason `HookParam::offset` has the encoding it does.
With `dwDataBase` = the stack pointer at function entry:

**x86** — `pushfd`+`pushad`+`pushfd` = 0x28 bytes, so `lea eax,[esp+0x28]`
recovers the entry `esp`. Therefore:

```text
offset  0x00  = return address (hook is at function entry)
offset  0x04  = arg1,  0x08 = arg2, ...      (pchooks.cc: s_arg1 = 4*1, ...)
offset -0x08  = saved eax
offset -0x0c  = saved ecx
offset -0x20  = saved esi
offset -0x28  = the second pushfd
```

`regof(name, esp_base)` is defined as `*(DWORD*)(esp_base + pusha_##name##_off - 4)`
(`engine.cc:52`), and `pusha_eax_off = -0x4`, so `regof(eax)` reads
`dwDataBase - 0x8` — exactly the slot `pushad` wrote. Negative offsets read
registers; positive offsets read arguments. One field, two address spaces.

**x64** — 17 pushes (0x88) plus `sub rsp,0x20` = 0xa8, hence
`lea rdx,[rsp+0xa8]`. Working down from the entry `rsp`:

```text
-0x20 = saved rcx   ->  s_arg1
-0x28 = saved rdx   ->  s_arg2
-0x50 = saved r8    ->  s_arg3
-0x58 = saved r9    ->  s_arg4
+0x08 = first stack slot -> s_arg5
```

Those are precisely the constants in `pchooks.cc:58-67`. On x64 the first four
"arguments" are register spill slots inside the stub's own frame, so the same
`offset` field transparently handles register and stack arguments.

## Extraction: `TextHook::Send`

`Send` (`texthook/texthook.cc:117-208`) runs on the game's thread, inside the
hooked call, with all registers preserved. It is wrapped in SEH from top to
bottom, because every pointer it touches is attacker-grade untrusted data from
the perspective of the extractor.

```text
_InterlockedIncrement(useCount)               // removal barrier

if (trigger_fun) { one-shot dynamic-hook bootstrap; see Mono, below }

if (HOOK_EMPTY) return                        // patch installed purely for the trigger

if (text_fun)
    text_fun(stack, &hp, 0, &data, &split, &len)   // engine takes over entirely
else
    if      (FIXING_SPLIT)   split = 0x10001
    else if (USING_SPLIT)  { split = *(stack + hp.split)
                             if (SPLIT_INDIRECT) split = *(split + hp.split_index) }
    data = *(stack + hp.offset)
    if (DATA_INDIRECT)     data = *(data + hp.index)
    data += hp.padding
    len = GetLength(stack, data)

if (len <= 0) return
clamp len to PIPE_BUFFER_SIZE - sizeof(ThreadParam)

if (length_offset == 1) { mask to 1-2 bytes, byteswap if BIG_ENDIAN }  // single char
else                      memcpy(pbData, (void*)data, len)            // string

if (filter_fun && !filter_fun(...)) return
if (NO_CONTEXT | FIXING_SPLIT) ctx = 0

TextOutput({ pid, address, ctx, ctx2 }, buffer, len)
_InterlockedDecrement(useCount)
```

`padding` exists because managed and engine string types put a header before the
characters. The V8 hook uses `padding = 23` and `padding = 11` for two different
`v8::String` layouts (`match64.cc:159,175`); precompiled Unity uses 12 on x86 and
20 on x64 (`match32.cc:79`, `match64.cc:229`).

`GetLength` (`texthook/texthook.cc:288-319`) resolves length four ways, in
priority order:

1. `length_fun` — custom. The V8 hook reads a 32-bit length at `data - 4`
   and rejects anything outside `(0, PIPE_BUFFER_SIZE)`.
2. `length_offset >= 2` — the length is itself an argument at
   `*(stack + length_offset)`, doubled for UTF-16. A value of `-1` falls
   through to strlen.
3. `length_offset == 0` — `HookStrlen`: either a plain `strlen`/`wcslen`, or, if
   `null_length` is set, scan until `null_length` consecutive zero bytes.
4. `length_offset == 1` — a single character: 2 bytes for UTF-16, or 1-2 bytes
   determined by `IsDBCSLeadByteEx(codepage, byte)`.

Case 4 is how per-glyph hooks like `GetGlyphOutlineA` work: each call yields one
character, and reassembly into words is entirely the host's problem.

The removal path is a spin barrier rather than a lock:
`MH_DisableHook`, then `while (useCount != 0);`, then `MH_RemoveHook`
(`texthook/texthook.cc:262-267`). This avoids taking a lock on the hot path, at
the cost of a busy-wait during the rare removal.

Errors are reported once per hook (`if (!err && !(hp.type & KNOWN_UNSTABLE))`),
which matters because a badly-specified hook on a per-glyph function would
otherwise flood the pipe with fault messages.

## `DIRECT_READ`: polling instead of patching

`/R` hook codes set `DIRECT_READ`, and take a completely different path
(`texthook/texthook.cc:235-260`): no patching at all. A dedicated thread polls
the address every 500 ms, and emits whenever the bytes differ from the last
snapshot:

```c
while (WaitForSingleObject(readerEvent, 500) == WAIT_TIMEOUT)
    if (memcmp(pbData, location, dataLen) != 0)
        if (int currentLen = HookStrlen((BYTE*)location))
            { snapshot; TextOutput({pid, address, 0, 0}, buffer, dataLen); }
```

This is the fallback for engines that keep the current line in a stable global
buffer. It cannot produce context values (`ctx` and `ctx2` are always 0), it
misses any text that appears and disappears within one 500 ms window, and it
will re-emit if the buffer is rewritten with identical content preceded by a
different prefix. In exchange it is nearly impossible to crash the game with,
which is why the *text search* feature (below) generates only `/R` codes.

## Hook codes

`host/hookcode.cpp` is a bidirectional codec between `HookParam` and the
AGTH-compatible textual grammar. It is the only part of the hook descriptor that
users see.

```text
/H{A|B|W|H|S|Q|V|M}[F][null_length<][N][codepage#][padding+]
   data_offset[*deref1][:split_offset[*deref2]]@addr[:module[:function]]

/R{S|Q|V|M}[null_length<][codepage#]@addr
```

Letter selection encodes width, string-ness, and dump mode
(`host/hookcode.cpp:56-88`):

| Letter | Meaning |
|---|---|
| `A` | single char, `BIG_ENDIAN`, `length_offset = 1` |
| `B` | single char, `length_offset = 1` |
| `W` | single wide char |
| `H` | single wide char, hex dump |
| `S` | string (`USING_STRING`) |
| `Q` | UTF-16 string |
| `V` | UTF-8 string |
| `M` | UTF-16 string, hex dump |

Parsing is a sequence of anchored `std::wregex` matches that consume from the
front of the string, which makes the grammar's optionality easy to follow but
means offsets are parsed with `std::stoi(HCode, &size, 16)` and silently become
0 on garbage.

Two compatibility details are worth noting:

- **The AGTH register offset skew.** `ParseHCode` ends with
  `if (hp.offset < 0) hp.offset -= 4;` and the same for `split`
  (`host/hookcode.cpp:178-180`), with the comment "ITH has registers offset by 4
  vs AGTH". `GenerateHCode` reverses it. This is exactly the `-4` in the
  `regof` macro surfacing at the user-facing boundary: an AGTH code written for
  `eax` at `-4` lands on the `pushad` slot at `dwDataBase - 0x8`.
- **Legacy suffix stripping.** `Parse` drops a leading `/` and everything from
  the second `/` onward, so AGTH codes with trailing options like
  `/HQN936#-c*C:C@4AA:gdi.dll /KF` parse cleanly
  (`host/hookcode.cpp:279-281`).

`Generate` also tries to make absolute addresses portable: it `VirtualQueryEx`s
the address in the target process, resolves the owning module, and rewrites the
code as `@offset:module.dll` (`host/hookcode.cpp:256-266`). Without this, saved
hooks would break under ASLR.

There is a small in-source test suite gated on `_DEBUG` via the `TEST` macro
(`include/common.h:159-163`, `host/hookcode.cpp:292-303`) asserting round-trips
and rejections. It runs on a spawned thread at static-init time.

## Engine autodetection

`Engine::Hijack()` (`texthook/engine/match.cc:36-73`) runs once, on the pipe
thread immediately after connecting, wrapped in a function-local static
initializer so it can never run twice. It:

1. Caches the process path and name.
2. Reads `TextractorConfig.txt` from the game's directory, if present. A
   leading `engine:` line names a specific engine (or `none` to disable
   detection entirely); the remainder is a tab-separated list of hook name
   fragments used by `ShouldMonoHook`.
3. Determines `[processStartAddress, processStopAddress)` by walking
   `VirtualQuery` from the main module base until protection drops to
   `PAGE_NOACCESS`, and installs that as the default hook-search range.
4. Warns if the mapped region is under 0x40000 bytes — "possibly a dummy",
   i.e. a launcher stub rather than the real game.
5. Calls `DetermineEngineType()`, which wraps `UnsafeDetermineEngineType()` in
   SEH; a fault during detection is caught and reported rather than crashing
   the game.
6. **If nothing matched**, installs `PcHooks::hookOtherPcFunctions()` — the
   low-quality catch-all (`lstrlen`, `MultiByteToWideChar`, `CharNext`,
   `SysAllocString`, …).

`UnsafeDetermineEngineType` is a long if-else cascade over cheap fingerprints,
ordered most-specific first. The predicates come in four kinds:

- **Files on disk** — `Util::CheckFile(L"*.xp3")` for KiriKiri,
  `L"*.py"` for Ren'Py, `L"PPSSPP*.exe"`, `L"pcsx2*.exe"`, `L"Dolphin.exe"`.
  `CheckFile` checks both the CWD and the executable's directory
  (`util.cc:206-226`).
- **Resource strings** — `Util::SearchResourceString(L"TVP(KIRIKIRI)")` scans
  the PE `.rsrc` directory for a UTF-16 needle (`util.cc:282-303`).
- **Loaded modules** — `GetModuleHandleW(L"mono.dll")`,
  `L"GameAssembly.dll"`, `L"Engine.dll"` + `L"BugTrapU.dll"`.
- **Exported symbols** — the V8 check greps for the mangled
  `?Write@String@v8@@QBEHPAGHHH@Z`.

The detection is layered, not exclusive. Falling through to the GDI hooks
(`PcHooks::hookGDIFunctions`, 22 exports across `gdi32`/`user32`, plus 7 GDI+
functions) is the normal outcome for an unrecognized engine — it will produce
*something*, usually per-glyph and noisy.

### Four representative techniques

**Signature scan back from a call site.** `FindKiriKiriHook`
(`engine.cc:504-585`) locates the game's own text routine rather than the API it
calls. It scans the main module for `ff 15` (`call dword ptr [mem]`) whose target
IAT slot holds `GetGlyphOutlineW`, counts occurrences to pick the *n*-th, then
walks *backwards* up to 0x1000 bytes looking for a function prologue signature
(`55 8b ec` for KiriKiri1, `53 56 57` for KiriKiri2) to find the enclosing
function's entry. Hooking the caller instead of the callee is what turns
per-glyph GDI noise into whole-line text. `engine.cc` contains dozens of
variations on this, most with the original disassembly listing preserved in the
comments.

**Constructing an object to steal its vtable.** `hookD3DXFunctions`
(`pchooks.cc:165-210`) needs `ID3DXFont::DrawText`, which is a vtable slot with
no export. It takes `D3DXCreateFontIndirectA`, scans its first 100 bytes for the
*second* `e8` (`call rel32`) — the `D3DXFont` constructor — computes the target,
calls it on a stack buffer to populate the vtable, then reads slots 14 and 15 as
the `DrawTextA`/`DrawTextW` addresses. The union used to cast a raw address to a
pointer-to-member function is named `fuckTheTypeSystem`.

**Adapting the search to an emulator's JIT.** `FindPPSSPP`
(`match64.cc:19-52`) fingerprints PPSSPP's emulated PSP RAM by looking for a
mapped `PAGE_READWRITE` region of exactly `0x1f00000` bytes, then reconfigures
the *default hook search parameters*: the byte pattern becomes PPSSPP 1.8.0's
compiled form of a MIPS `jal`, `padding` becomes the guest-to-host address bias
(`probe - 0x8000000`), and a `hookPostProcessor` teaches every found hook that
PPSSPP keeps its return-address stack at `[r14-8]` so `ctx2` can be derived from
it. Nothing is hooked here — the search space is retargeted so the generic hook
finder works on guest code.

**Bootstrapping through the hook itself.** Mono/Unity JIT-compiles methods, so
their addresses do not exist until they run, and `mono_domain_get` returns
nothing before the runtime initializes. `InsertMonoHook` (`engine.cc:16986-17044`)
solves the ordering problem by installing hooks on the exported `mono_string_*`
APIs — with `HOOK_EMPTY` if a config file is present, so they emit nothing — and
storing a lambda in the global `std::atomic trigger_fun`. `TextHook::Send`
consumes it exactly once, on the first call to any hooked Mono API
(`texthook.cc:123-124`), at which point the runtime is guaranteed live. The
lambda then:

1. Resolves `mono_domain_get`, `mono_jit_info_table_find`, `mono_pmip`.
2. Scans all `PAGE_EXECUTE_READWRITE` memory for the prologue `55 8b ec`.
3. For each candidate, asks Mono whether it is real JIT'd code
   (`mono_jit_info_table_find`) and what its name is (`mono_pmip`).
4. If `ShouldMonoHook(name)` accepts it, installs a hook with a `text_fun` that
   reads `MonoString` directly: `chars` at offset 8, `length` at offset 4
   (`mono/monoobject.h:41-45`), i.e. `*data = string->chars; *len = string->length * 2`.

`ShouldMonoHook` (`match.cc:75-84`) defaults to any name containing `string:`
but not `string:mem`; with a config file it matches the user's tab-separated
fragments. Without a config, hooks are marked `KNOWN_UNSTABLE` and the console
says so — brute-forcing every JIT'd string method is functional but expensive.

## Hook search

When detection produces nothing usable, the user can search. Two very different
mechanisms share the UI.

### `SearchForHooks` — mass instrumentation

`texthook/hookfinder.cc:195-258`. The idea is to hook *everything that looks
like a function*, watch what strings flow through, and report the ones that look
like game text.

```text
1. Allocate maxRecords (default 100,000) HookRecords, halving on bad_alloc
2. Choose addresses:
     exportModule set  -> parse the PE export directory (GetFunctions)
     otherwise         -> Util::SearchMemory for the prologue pattern
                          (x86: 55 8b ec  /  x64: cc cc 48 89, +2)
                          within [minAddress, maxAddress]
3. Exclude any address inside texthook.dll itself
4. VirtualAlloc one trampoline per address; MH_CreateHook + MH_QueueEnableHook
5. MH_ApplyQueued  (one atomic batch)
6. Sleep(searchTime), default 30s, while the user advances the game's text
7. MH_QueueDisableHook all; ApplyQueued; Sleep(1000); MH_RemoveHook all
8. Convert every record to a HookParam and NotifyHookFound
```

The search-mode `Send` (`hookfinder.cc:135-175`) is the interesting part. For
each hooked call it walks stack slots from `-registers` to `+10` — i.e. every
saved register *and* the first ten stack arguments — and for each, with and
without the configured `padding`, treats the value as a UTF-16 pointer and tries
to measure a string.

It carries an explicit constraint that shapes the whole function:

> it is unsafe to call ANY external functions from this, as they may have been
> hooked (if called the hook would call this function making an infinite loop)

So it cannot call `IsBadReadPtr`, `memcpy`, or anything else. It reimplements
`IsBadReadPtr` with a hand-rolled page cache keyed on `address >> 12`
(`hookfinder.cc:109-133`), probing with SEH and specifically re-arming
`PAGE_GUARD` if it trips a guard page — otherwise the search would break
stack-growth semantics in the game. Only compiler intrinsics like
`_InterlockedIncrement` are used for synchronization.

Three heuristics keep the result set finite:

- **Length window** — accept only `STRING (12) < length < 499`.
- **Signature dedup** — a 749,993-entry direct-mapped cache keyed on
  `(stack slot << 56) | ((str[2]+str[3]) << 48) | address`, discarding repeat
  findings of the same string shape at the same site.
- **Sum-based garbage rejection** — a per-checksum counter; if more than 25
  strings hash to the same sum, the site is assumed to be emitting boilerplate
  and is skipped. The comment is candid: "can't store all the strings, so use
  sum as heuristic instead".

If the record array fills, it doubles `spDefault.maxRecords` and tells the user
to retry.

Results are filtered again host-side by a user-editable regex, defaulting to
`[\x{3000}-\x{a000}]{4,}` for CJK or `[\x{0020}-\x{1000}]{4,}` otherwise
(`GUI/mainwindow.cpp:387`). The results list is clickable — clicking a row
prefills the Add Hook dialog with that hook code.

The GUI shows an explicit instability warning before starting, which is honest:
this installs tens of thousands of trampolines into a live process.

### `SearchForText` — find where a known string lives

`hookfinder.cc:260-286`. The user types text they can see on screen. It is
encoded three ways (UTF-8, the selected codepage, UTF-16), each is searched for
in all `PAGE_READWRITE` memory, and every hit becomes a `DIRECT_READ` hook.
Addresses within 20,000 bytes of the search buffer itself are skipped so the
tool does not hook its own stack.

This is the safe search: no code is patched, so it cannot destabilize the game.

## Host-side sentence assembly

A `TextThread` (`host/textthread.{h,cpp}`) exists per unique `ThreadParam`:

```c
struct ThreadParam { DWORD processId; uint64_t addr, ctx, ctx2; };
```

`ctx` defaults to the first value on the stack — for a hook at a function entry,
the **return address**, i.e. the identity of the *call site*. This is the key
idea behind thread separation: one text-rendering function called from the
dialogue path, the name-plate path, and the backlog path produces three distinct
`TextThread`s that the user can choose between. `ctx2` is a second discriminator
that engine-specific code fills in however it likes (the Mono hook walks a
pointer chain until a read fails and uses that; PPSSPP uses the guest return
address).

`NO_CONTEXT` collapses `ctx` to 0 for functions where the caller is
uninformative; `FIXING_SPLIT` collapses both, "fuse all threads, and prevent
floating" (`texthook.cc:141`).

The host also creates two synthetic threads with reserved parameters —
`console{0,-1,-1,-1}` and `clipboard{0,0,-1,-1}` (`host/host.h:26`) — so log
output and clipboard capture flow through the same display and extension
pipeline as game text. Clipboard capture is a `WH_GETMESSAGE` hook watching for
`WM_CLIPBOARDUPDATE`, with a three-attempt retry loop because another process
may hold the clipboard (`host/host.cpp:167-189`).

### Push path

`TextThread::Push` (`host/textthread.cpp:38-84`), per pipe message:

1. **DBCS pairing.** If exactly one byte arrived and a lead byte is pending,
   combine them. If it is itself a lead byte per
   `IsDBCSLeadByteEx(codepage, b)`, stash it and emit nothing. This is what
   makes per-glyph Shift-JIS hooks work at all.
2. **Decode** — hex dump, or UTF-16 memcpy, or `MultiByteToWideChar` with the
   hook's codepage falling back to the global default (Shift-JIS).
3. If `FULL_STRING`, append `\n`.
4. **Repetition filtering** (optional). `RemoveRepetition`
   (`host/textthread.cpp:7-14`) looks for a suffix of length *L* > 6 repeated
   three times consecutively; if found, it truncates the buffer to a single copy
   and recurses. Three repetitions is the tell that a game re-renders the whole
   accumulated line on every new character, so the third copy means the line is
   complete — the function's return value is used as an "emit now" signal, not
   just a cleanup. It also learns the set of characters involved and blanks any
   later buffer composed entirely of them.

### Flush path

`Flush` runs on a `CreateTimerQueueTimer` every 10 ms (`textthread.cpp:23-26`)
and emits the buffer when either:

- `buffer.size() > maxBufferSize` (default 3000), or
- `GetTickCount64() - lastPushTime > flushDelay` (default 500 ms).

So the *actual* sentence boundary for most hooks is "500 ms of silence". This is
the single most consequential design decision in the host: it is why the flush
delay is a user-visible setting, and why a game that renders text with pauses
between glyphs produces split lines.

`Flush` also trims `storage` (the scrollback) to `maxHistorySize`, default 10 MB,
with a linked issue explaining the unbounded-growth bug that motivated it.

## Extensions

An extension is a DLL exporting one function
(`extensions/extensionimpl.cpp:16-33`):

```c
extern "C" __declspec(dllexport)
wchar_t* OnNewSentence(wchar_t* sentence, const InfoForExtension* sentenceInfo);
```

The contract, documented in the source:

- `sentence` is UTF-16, allocated with `HeapAlloc` on the process heap. To grow
  it, `HeapReAlloc` and **return the new pointer**.
- Writing a leading NUL destroys the sentence; the chain stops and nothing is
  displayed.
- `OnNewSentence` may run concurrently with itself and must be thread-safe. It
  will not run concurrently with `DllMain`.

`extensionimpl.cpp` is a shim that hides all of that: authors implement
`bool ProcessSentence(std::wstring&, SentenceInfo)` and call `Skip()` — which
throws `SKIP{}`, caught by the shim — to discard.

### Loading and ordering

`GUI/extenwindow.cpp:34-54`. Extensions are copied next to the executable, then
**renamed `.dll` → `.xdll`** and loaded from the copy. Before `LoadLibraryW`,
the file's bytes are searched for the literal `"OnNewSentence"` — a cheap
pre-flight so that a DLL which is not an extension is rejected without being
mapped and run.

Order is user-controlled by drag-and-drop and persisted to
`SavedExtensions.txt` as a `>`-delimited list. The default chain is:

```text
Remove Repeated Characters > Regex Filter > Copy to Clipboard
  > Google Translate > Extra Window > Extra Newlines
```

Order is semantically significant: dedup and filtering run before translation
(so you do not pay to translate garbage), and clipboard capture runs before
translation (so the clipboard receives the original text).

`DispatchSentenceToExtensions` (`extenwindow.cpp:116-126`) allocates the heap
buffer, walks the chain under a reader lock, and short-circuits the moment any
extension returns an empty string.

### `SentenceInfo`

Metadata is passed as a `{const char* name, int64_t value}` array terminated by
a null name, looked up by string comparison (`extensions/extension.h:9-18`). An
unknown key does `*(int*)0xDEAD = 0`, chosen deliberately because it "gives
better error message than alternatives".

Twenty-odd entries are provided (`GUI/mainwindow.cpp:110-139`), notably:

| Key | Use |
|---|---|
| `current select` | Whether this thread is the one the user is viewing |
| `text number`, `text handle` | Thread identity |
| `process id`, `hook address`, `text name` | Provenance |
| `add sentence`, `add text` | Function pointers to inject text into any thread |
| `get selected process id` | Function pointer |

Passing function pointers as `int64_t` in a stringly-typed array is crude, but it
is a stable ABI across compilers and language runtimes, which is what an
extension boundary actually needs. Both callbacks marshal onto the Qt main
thread via `QMetaObject::invokeMethod` before touching thread state, with a
comment explaining why: "pointer from `Host::GetThread` may not stay valid unless
on main thread".

The `Thread Linker` extension (`extensions/threadlinker.cpp`) shows what this
enables — it consumes `add text`/`add sentence` to merge one thread's output into
another and returns `false` so nothing is displayed for itself. `Lua`
(`extensions/lua.cpp`) goes further and declares the Lua C API by hand rather
than including its headers, exposing sentences to user scripts.

## GUI and CLI

Both front ends are thin. `Host::Start` takes five callbacks — process connect
/ disconnect, thread create / destroy, and sentence output
(`host/host.h:10`) — and everything else is host state.

The CLI (`host/CLI/main.cpp`, 40 lines) sets stdio to UTF-16, prints each
sentence prefixed with its full identity tuple and regenerated hook code, and
accepts `attach`/`detach`/`<hookcode> -P<pid>` on stdin. The whole extraction
engine is usable as a subprocess in about a page of code.

The GUI adds process/thread combo boxes, hook add/remove/save, search UX,
settings, and one non-obvious feature: **saved thread restoration**. `SaveHooks`
writes the selected thread as `|ctx:ctx2:hookcode` alongside the process's hook
codes (`GUI/mainwindow.cpp:331-332`). On reconnect, `ThreadAdded` compares each
new thread against the saved tuple — matching `ctx2` and the hook code exactly,
but only the **low 16 bits** of `ctx` (`GUI/mainwindow.cpp:578`) — and
auto-selects it. Masking `ctx` is a deliberate concession to ASLR: the call
site's return address moves with the module base, but its offset within a 64 KB
allocation granule does not.

Hooks marked `HOOK_ENGINE` are excluded from `SavedHooks.txt`
(`GUI/mainwindow.cpp:327`), since autodetection will find them again next time.

## Threading and safety model

| Context | Concurrency | Protection |
|---|---|---|
| `TextHook::Send` | Any/all game threads, inside hooked calls | SEH; `thread_local` 50 KB buffer; `useCount` interlocked |
| `hookfinder::Send` | Any/all game threads | SEH; no external calls at all; interlocked counters only |
| DLL pipe thread | One per injected process | Owns command dispatch |
| `TextHook::Read` | One per `DIRECT_READ` hook | SEH; clears the hook on fault |
| Host pipe reader | One per attached process | `Synchronized<>` maps |
| `TextThread::Flush` | Timer queue, per thread, every 10 ms | `bufferMutex`, `Synchronized` queue |
| Extension chain | Concurrent with itself | `reader_writer_lock` on the list; extensions must self-protect |
| Qt UI | Main thread only | `QMetaObject::invokeMethod` marshalling |

The recurring pattern in injected code is *SEH plus no assumptions*: any pointer
derived from a `HookParam` may be wrong (a hook code is a user guess), so every
dereference sits inside `__try`. `include/types.h` and `main.h` provide
`ITH_WITH_SEH` for this. The hook-search `Send` goes further and treats the
entire Win32 API as unavailable, because it may have hooked it.

Shared state uses two small utilities from `include/common.h`: `AutoHandle<>`
(a `unique_ptr` over `HANDLE` with a pluggable closer, and an `operator&` that
asserts the handle is empty) and `Synchronized<T>` (mutex + `operator->`
returning a lock-holding proxy, so `map->at(x)` is implicitly a critical
section).

## Notable constraints

**Sentence boundaries are heuristic.** For any hook without `FULL_STRING`, the
line break comes from a 500 ms timeout. Slow typewriter effects fragment; fast
consecutive lines merge. `RemoveRepetition` patches the most common case (games
that re-render the accumulated line) but is opt-in and requires a suffix
repeated exactly three times with length > 6.

**Encoding is a guess with three chances.** The hook's codepage, else the global
default (Shift-JIS). For search results the host tries UTF-16 / codepage / UTF-8
and reports whichever yields more than 12 characters. Nothing detects encoding
from content.

**`ctx` identity is address-dependent.** Thread identity includes a raw return
address. Restoration masks to 16 bits to survive ASLR, which is a heuristic —
two call sites 0x10000 apart with the same low bits would collide, and a saved
selection can in principle attach to the wrong thread.

**The untagged text message.** Text frames are identified by *not* matching
notification tags 0–3, relying on PIDs never being 0–3. True on Windows, but
unenforced.

**Null DACLs on all IPC objects.** Any local process can open the pipes and the
hook section, meaning it can inject hook commands (arbitrary
`HookParam.address`, i.e. arbitrary patching) into any attached game, or read
the hook table. This is an intentional trade for admin/non-admin
interoperability, but it is the widest part of the trust boundary.

**Hook search is genuinely destabilizing.** Tens of thousands of trampolines,
stack-walking with guard-page manipulation, and a 30-second window with hooks
live. The UI warns about this; the warning is accurate.

**Detection is fingerprint-based and ages.** `CheckFile`, resource strings, and
byte signatures are all tied to specific engine versions. `engine.cc` is full of
comments naming the exact game and build a signature was derived from, and
several installers are commented out with notes that they crash newer versions.

**Two independent x64 gaps.** The x64 detection path covers seven cases versus
the x86 path's ~120, and `texthook.h:12` flags that the `trigger_fun` frame/stack
parameters "have the wrong values on x64" — so the dynamic-hook bootstrap passes
garbage there (harmless for Mono, which ignores both).

**GDI fallback is per-glyph and lossy.** When nothing matches, hooks land on
`GetGlyphOutlineA`/`TextOutA`/`ExtTextOutA` and friends. Those deliver one
character per call with `length_offset = 1`, so word and line structure is
reconstructed entirely from the DBCS pairing and flush timer.

## Overall assessment

The architecture is well-matched to its problem. Two decisions carry most of the
weight:

*Making the hook a data structure* means one interception path serves
autodetected engine hooks, hand-written hook codes, brute-force search results,
and emulator-guest addresses; and it makes hook knowledge shareable as a short
string, which is why an ecosystem of community hook codes exists at all.

*Putting the trampolines in shared memory* collapses what would otherwise be a
request/response protocol into a mutex-guarded array read, and keeps
`TextHook::Send` — which runs inside the game's render path — free of any
allocation or IPC beyond a single `WriteFile`.

The costs are equally clear. Sentence segmentation is a timeout, so it is
tunable rather than correct. Encoding and thread identity are heuristics.
`engine.cc` is 22,000 lines of version-specific reverse engineering that decays
as engines are updated, and the x64 side of that corpus barely exists. The IPC
surface is deliberately unauthenticated.

For comparison with geometry-aware extractors such as the MAGES hook analyzed in
[`mages-ocrless-hook-analysis.md`](mages-ocrless-hook-analysis.md): Textractor
optimizes for *breadth* — one generic mechanism, thousands of games, no
per-build pinning, and no positional data. The MAGES approach optimizes for
*fidelity* on one exact executable — hash-pinned, glyph rectangles, decoded
character tables. They are opposite points on the same trade curve, and the
per-glyph GDI fallback described above is precisely the failure mode that
per-engine layout hooks exist to avoid.
