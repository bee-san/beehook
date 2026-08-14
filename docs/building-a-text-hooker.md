# Building a Text Hooker: Implementation Guide

Companion to [`textractor-architecture.md`](textractor-architecture.md), which
describes how Textractor works. This document is the *how to build your own*
version: the decisions you have to make, the order to build in, the exact
mechanisms that are load-bearing, and the mistakes that are expensive to
discover late.

Everything here is derived from Textractor at
`df5b830d1757a66aa162f8081e99d42c9bd50488`, plus the reasoning about why each
piece is shaped the way it is.

## Scope and licensing

**Textractor is GPL-3.0.** That matters concretely:

- Reading it to learn the technique is fine.
- Copying code — including the trampoline byte arrays, the `HookParam` struct
  layout, or `engine.cc` signatures — makes your project a derivative work and
  requires you to release your source under GPL-3.0.
- If you want a permissive licence for your own tool, implement from the
  *description* in these docs and from first principles, not from the source.
  The Win32 APIs, MinHook (BSD-2), and the AGTH hook-code grammar are not
  Textractor's to licence.

The AGTH hook-code format is a de facto community standard. Supporting it is
worth far more than any format you invent, because it makes decades of
community-shared hook codes work with your tool on day one.

Scope check: this is about extracting text from software running on your own
machine, for translation, accessibility, and language learning. It is
process-local instrumentation of your own processes. It is not designed for and
should not be pointed at anti-cheat-protected or multiplayer titles — a
`LoadLibrary` inject plus prologue patching is exactly what those systems detect
and ban for, and there is no version of this that is safe to run against them.

## Decide these four things first

Everything downstream follows from these.

### 1. Interception layer

| Approach | Text quality | Effort | Fragility |
|---|---|---|---|
| **Prologue patching (Textractor)** | Best available — real arguments | High | Per-engine signatures rot |
| **API hooking only** (GDI/DirectWrite/Uniscribe) | Per-glyph, noisy | Low | Stable; poor structure |
| **Polling memory** (`/R` codes) | Good when it works | Low | Misses fast changes; no context |
| **Scripting-runtime hooks** (Mono, V8, CPython) | Excellent, structured | Medium | Per-runtime, not per-game |
| **OCR the framebuffer** | Lossy, slow, costs money | Medium | Robust to everything |

The right answer for a new tool in 2026 is usually **runtime hooks first, API
hooks as fallback, prologue patching only where you need it**. The reason is
distribution of targets: modern games are overwhelmingly Unity (Mono/IL2CPP),
Unreal, Ren'Py, RPG Maker (V8/NW.js), or Electron. Five runtime integrations
cover more shipping software than 122 bespoke engine signatures do, and they do
not rot with every game patch — they rot with runtime major versions, which is a
far slower clock.

Textractor's 22,000-line `engine.cc` exists because it inherited a 2013 corpus
targeting bespoke Japanese VN engines. Do not start there.

### 2. Architecture split

Two processes (injected DLL + host UI) or one?

Go **two processes**, like Textractor. Reasons:

- The injected code runs inside the game's render path. It must not allocate, do
  I/O beyond one write, or link a UI framework.
- A crash in your UI should not kill the game, and vice versa.
- Bitness: a 32-bit host cannot inject a 64-bit target or vice versa. You will
  ship two builds of the DLL regardless; keeping the host separate means you can
  ship one host that spawns the right helper, or two hosts, without duplicating
  the UI.
- Debuggability: you can attach a debugger to the host without freezing the game.

The cost is IPC, which is a day of work.

### 3. Bitness strategy

You need `texthook32.dll` and `texthook64.dll`, no way around it —
`CreateRemoteThread` targeting `LoadLibraryW` requires matching architecture.

Options for the host:

- **Two hosts** (Textractor's choice: `builds/Release_x86`, `builds/Release_x64`).
  Simple, but the user has to know which to run, and this is the single most
  common support question Textractor gets.
- **One 64-bit host + a 32-bit broker process.** The host owns the UI and the
  pipe server; a small 32-bit helper does injection into 32-bit targets. More
  code, much better UX. Recommended if you can afford it.

Detect the target's bitness with `IsWow64Process2` (preferred over
`IsWow64Process`; it also reports ARM64 emulation, which you will encounter on
Windows-on-ARM) before doing anything else, and route accordingly.

### 4. Text encoding baseline

Textractor's default codepage is Shift-JIS (932) because of its VN heritage.
Decide yours deliberately:

- Internally, work in **UTF-16** on Windows (`wchar_t`), because that is what
  every Win32 text API and your UI toolkit want.
- Store the codepage **per hook**, not globally. Different hooks in one process
  genuinely have different encodings (a UTF-8 script engine plus an ANSI GDI
  fallback).
- Support UTF-8, UTF-16LE, and at least one legacy codepage. Do not attempt
  content-based encoding detection on 12-character fragments; it does not work.

## Build order

Build in this order. Each step is independently testable, and each one is
useless until the previous one works.

```text
1. Inject a DLL that pops a MessageBox              -> proves injection
2. Pipe: DLL sends "hello" + PID, host prints it    -> proves IPC
3. Hook one known API (TextOutW) with MinHook,      -> proves interception
   send the string over the pipe
4. HookParam struct + generic extraction            -> proves the abstraction
5. Hook code parser                                 -> proves shareability
6. TextThread reassembly + flush timer              -> proves output is readable
7. Runtime integrations (Mono, V8, ...)             -> proves it's useful
8. Hook search                                      -> proves it's general
9. Extensions                                       -> proves it's extensible
```

Do not skip to 4. The generic extraction path is impossible to debug if you are
not already certain the pipe and the hook both work.

## Step 1: Injection

```c
// Host side. Error handling omitted; you need all of it.
HANDLE process = OpenProcess(
    PROCESS_CREATE_THREAD | PROCESS_QUERY_INFORMATION |
    PROCESS_VM_OPERATION | PROCESS_VM_WRITE | PROCESS_VM_READ,
    FALSE, pid);

// Bitness check BEFORE anything else.
USHORT processMachine = 0, nativeMachine = 0;
IsWow64Process2(process, &processMachine, &nativeMachine);
// processMachine == IMAGE_FILE_MACHINE_UNKNOWN  -> target is native (64-bit on x64 host)
// processMachine == IMAGE_FILE_MACHINE_I386     -> target is 32-bit under WOW64

SIZE_T size = (wcslen(dllPath) + 1) * sizeof(wchar_t);
LPVOID remote = VirtualAllocEx(process, NULL, size, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
WriteProcessMemory(process, remote, dllPath, size, NULL);

HANDLE thread = CreateRemoteThread(process, NULL, 0,
    (LPTHREAD_START_ROUTINE)LoadLibraryW, remote, 0, NULL);
WaitForSingleObject(thread, INFINITE);
VirtualFreeEx(process, remote, 0, MEM_RELEASE);
```

Note Textractor uses `PROCESS_ALL_ACCESS`; the narrower set above is what you
actually need and is more likely to succeed against a partially hardened target.

**Things that will bite you:**

- **`LoadLibraryW`'s address must be valid in the target.** It is, because
  `kernel32.dll` loads at the same base in every process in a session. This is
  the one ASLR guarantee you get, and the whole technique depends on it. It does
  *not* hold across WOW64 boundaries, which is the real reason bitness must match.
- **Double injection.** Guard with a named mutex `YourTool_<pid>` created in
  `DllMain`; if `GetLastError() == ERROR_ALREADY_EXISTS`, `return FALSE` from
  `DllMain` to abort the load. Textractor does exactly this
  (`texthook/main.cc:125-126`). Without it, two hook sets fight over the same
  addresses.
- **`ERROR_ACCESS_DENIED` from `CreateRemoteThread`** almost always means
  bitness mismatch, not permissions. Report it as such — Textractor hardcodes
  this interpretation and it is right.
- **Elevation.** A non-elevated host cannot inject into an elevated game. Detect
  and tell the user, rather than failing opaquely.
- **The absolute path must be correct.** `LoadLibraryW` in the target resolves
  relative paths against the *target's* CWD. Always pass a full path.

**In `DllMain`:**

```c
case DLL_PROCESS_ATTACH:
    DisableThreadLibraryCalls(hModule);   // you do not want per-thread notifications
    // Create shared section, init MinHook, spawn your pipe thread.
    // CreateThread, NOT std::thread — std::thread deadlocks under the loader lock.
    CloseHandle(CreateThread(NULL, 0, PipeThread, NULL, 0, NULL));
    break;
```

Do essentially nothing else in `DllMain`. No `LoadLibrary`, no synchronization
with other threads, no COM. You are holding the loader lock. Textractor's
comment "Using std::thread here = deadlock" is not folklore — `std::thread`'s
implementation touches the CRT's thread-local machinery, which can re-enter the
loader.

## Step 2: IPC

### Transport choice

Named pipes in message mode are the right default. They give you framing for
free, `PIPE_UNLIMITED_INSTANCES` handles multiple attached games, and they work
across integrity levels if you set the security descriptor.

Two pipes, one per direction. Do not try to make one duplex pipe work — you will
end up serializing your command path behind your text path.

```c
// Host
hookPipe = CreateNamedPipeW(L"\\\\.\\pipe\\YourTool_FromGame",
    PIPE_ACCESS_INBOUND, PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE,
    PIPE_UNLIMITED_INSTANCES, 0, BUFFER_SIZE, MAXDWORD, &sa);
hostPipe = CreateNamedPipeW(L"\\\\.\\pipe\\YourTool_ToGame",
    PIPE_ACCESS_OUTBOUND, PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE,
    PIPE_UNLIMITED_INSTANCES, BUFFER_SIZE, 0, MAXDWORD, &sa);
```

**The handshake pattern that works** (Textractor's, and it is worth copying the
shape):

1. Host creates both pipes, then signals a named event
   (`YourTool_PipeAvailable`).
2. Host calls `ConnectNamedPipe` on the inbound pipe.
3. DLL takes a named mutex (`YourTool_Connecting`) so that two
   simultaneously-injected games serialize.
4. DLL waits on the event, then `CreateFileW`s both pipes.
5. DLL sets `PIPE_READMODE_MESSAGE` on its read handle. **This is required and
   easy to forget** — the client side does not inherit message mode.
6. DLL writes its PID as the first message.
7. Host reads the PID, records the connection, and **immediately creates a new
   pipe pair** so the next game can connect.

Step 7 is what makes multi-attach work. Get it right early; retrofitting it is
annoying.

### Security descriptor

Textractor uses a null DACL so that a non-elevated tool can talk to an elevated
game. That works, and it also means any process on the machine can drive your
hooks — which, since a hook command contains an arbitrary address to patch, is
effectively "any local process can patch arbitrary memory in any attached game
via your tool".

Do better. Build a DACL granting your own user SID, and if you need
cross-integrity-level access, set a low-integrity SACL label rather than opening
the DACL to everyone:

```c
// Grant only the current user; label low integrity so a low-IL game can connect.
// "D:(A;;GA;;;<your-user-sid>)S:(ML;;NW;;;LW)"
ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, SDDL_REVISION_1, &sd, NULL);
```

If you skip this, document it as a known limitation. Do not skip it silently.

### Framing

Tag every message. Textractor's text frames are untagged and identified by
`default:` in a switch, relying on PIDs never colliding with enum values 0–3
(see the architecture doc). It works, but it is an unenforced invariant for no
benefit — a 4-byte tag on a 50 KB buffer costs nothing.

```c
enum MessageType : uint32_t {
    MSG_TEXT = 0x1000, MSG_LOG, MSG_HOOK_INSERTED, MSG_HOOK_REMOVED, MSG_HOOK_FOUND,
    CMD_INSERT_HOOK = 0x2000, CMD_REMOVE_HOOK, CMD_SEARCH, CMD_DETACH,
};
struct MessageHeader { uint32_t type; uint32_t payloadBytes; };
```

Pick a buffer size and enforce it on both sides. Textractor uses 50,000 bytes
and clamps extracted text to `PIPE_BUFFER_SIZE - sizeof(ThreadParam)`. Any
length arriving from the game is untrusted; clamp before you `memcpy`.

### Shared memory for hook metadata

Textractor maps a named section holding the hook table so the host can read a
hook's flags and codepage without a round trip. Copy this idea — it removes a
request/response from your text path — but note the constraint that comes with it:

**If your trampolines live in the shared section, it must be
`PAGE_EXECUTE_READWRITE` and mapped `FILE_MAP_EXECUTE`.** That is a W^X
violation and will be flagged by exploit-mitigation tooling and some AV.

The cleaner split, which you should prefer:

- Shared section: hook **metadata** only, `PAGE_READWRITE`, mapped read-only by
  the host.
- Trampolines: separate `VirtualAlloc` with `PAGE_EXECUTE_READ` after you finish
  writing them (write as RW, then `VirtualProtect` to RX, then
  `FlushInstructionCache`).

This costs one allocation and buys you W^X compliance.

## Step 3: The hook

Use **MinHook** (BSD-2, `TsudaKageyu/minhook`). Do not write your own prologue
relocator. MinHook already solves:

- Decoding the first ≥5 bytes of instructions so you do not split one.
- Relocating relative jumps and calls that you displaced.
- Allocating trampolines within ±2 GB on x64 so a 5-byte `jmp rel32` reaches.
- Hot-patching safely while other threads are executing (`MH_QueueEnableHook` +
  `MH_ApplyQueued` suspends threads and fixes up their instruction pointers).

That last point is the one people underestimate. Patching a function that a
thread is currently executing inside, without suspending it and checking its
`RIP`, corrupts the process. MinHook does this; a naive `WriteProcessMemory`
does not.

Alternatives: **Detours** (MIT since 2016, Microsoft, more mature, heavier),
**PolyHook 2** (MIT, C++17, uses Zydis, good x64 support). Any of the three is
fine. Rolling your own is a multi-week detour that ends with you reimplementing
one of them.

```c
MH_Initialize();
MH_CreateHook(targetAddress, myTrampoline, &originalFunction);
MH_EnableHook(targetAddress);
```

### The trampoline

You need a stub that captures machine state, calls your C++ handler, restores
state exactly, and jumps to `originalFunction`. This is the one place you cannot
avoid assembly, because you must not perturb a single register or flag.

The shape (see the architecture doc for Textractor's annotated version):

```asm
; x86
pushfd
pushad                       ; 0x20 bytes of registers
pushfd                       ; total pushed = 0x28
lea  eax, [esp+0x28]         ; eax = esp as it was at function entry
push eax                     ; argument: the stack base
mov  ecx, <this>             ; thiscall: hook object pointer
mov  ebx, <&Handler>
call ebx
popfd
popad
popfd
push <originalFunction>
ret                          ; absolute jump
```

**Critical details:**

- **Save flags.** If your handler executes a comparison and you do not restore
  `EFLAGS`, you will change the behaviour of the instruction after your hook.
  This produces bugs that look like random game logic corruption.
- **On x64, save XMM registers you touch.** The x64 ABI passes floats in
  `xmm0-3` and treats `xmm0-5` as volatile. Textractor saves `xmm4`/`xmm5`
  explicitly. If your handler is C++ and touches any float — including
  implicitly, via a library call — and you have not saved them, you will corrupt
  the game's math.
- **On x64, align the stack to 16 bytes before `call`.** The ABI requires it and
  SSE instructions in your handler will fault otherwise. Save the old `rsp` in a
  register you have already pushed (`rbx`), `and rsp, -16`, call, restore.
- **On x64, `jmp qword ptr [rip+0]` with the address inline**, not `push`/`ret`
  — you cannot push a 64-bit immediate.
- **Bake per-hook state into the stub as an immediate.** One stub per hook, with
  `this` patched in, avoids needing a lookup table keyed on return address.
  Textractor stores the 40/140-byte stub inside the hook object itself.

Generate the stub by `memcpy`ing a template array and patching the immediates at
known offsets. Keep the offsets as named constants next to the array; they will
drift if you edit the bytes and forget.

### What the "stack base" gives you

This is the concept that makes the whole data-driven design work. After the
stub's pushes, `stackBase` = the stack pointer as it was at function entry.
Therefore, with one signed offset field:

**x86:**
```text
stackBase + 0x00  = return address
stackBase + 0x04  = arg1, +0x08 = arg2, ...
stackBase - 0x08  = saved eax
stackBase - 0x0c  = saved ecx
stackBase - 0x20  = saved esi
```

**x64** (17 pushes = 0x88, plus 0x20 for XMM = 0xa8):
```text
stackBase - 0x20  = saved rcx  (arg1)
stackBase - 0x28  = saved rdx  (arg2)
stackBase - 0x50  = saved r8   (arg3)
stackBase - 0x58  = saved r9   (arg4)
stackBase + 0x08  = first stack slot
```

Positive offsets read arguments; negative offsets read registers. Verify these
numbers against your own stub by hooking a function with known arguments and
dumping the whole frame — do not trust the arithmetic, including the arithmetic
above.

Document your offsets, because they become part of your hook-code format and you
can never change them without breaking every code users have shared.

## Step 4: The hook descriptor

This is the design decision that determines whether your tool is extensible or a
pile of special cases. Make the recipe for finding a string into **data**.

```c
struct HookDescriptor {
    uint64_t address;         // absolute, or relative to module/export
    int32_t  dataOffset;      // where the pointer is, relative to stackBase
    int32_t  dataIndex;       // extra dereference on that pointer
    int32_t  splitOffset;     // where the context discriminator is
    int32_t  splitIndex;      // extra dereference on that
    uint32_t padding;         // bytes to skip past a string-object header
    int16_t  lengthArgIndex;  // 0 = strlen, 1 = single char, N = arg N holds length
    int32_t  nullTerminators; // consecutive NULs required to terminate
    uint32_t codepage;
    uint32_t flags;           // see below
    wchar_t  module[128];
    char     function[128];
    char     name[64];
};
```

Flags you will need (Textractor's set, which is close to minimal):

```text
USING_STRING     target has a length, not a single char
USING_UNICODE    UTF-16
USING_UTF8       force codepage = CP_UTF8
BIG_ENDIAN       byte-swap a 2-byte char
DATA_INDIRECT    dereference again at +dataIndex
USING_SPLIT      populate the context discriminator
SPLIT_INDIRECT   dereference the split value
MODULE_OFFSET    address is relative to a module base
FUNCTION_OFFSET  address is relative to an export
NO_CONTEXT       force context = 0 (merge all call sites)
FULL_STRING      each call is a complete line; append newline
HEX_DUMP         render bytes as hex (debugging aid, ship it)
DIRECT_READ      poll memory instead of patching
HOOK_EMPTY       install the patch but emit nothing
AUTO_DETECTED    exclude from the user's saved-hooks file
KNOWN_UNSTABLE   suppress repeated fault reports
```

`padding` is the field people leave out and then need. Managed strings put a
header before the characters: `MonoString` is `{vtable, sync, length, chars...}`
so characters start at +8 with the length at +4. V8 needs 23 or 11 depending on
version. IL2CPP differs again. Without `padding`, every one of those needs custom
code.

`HOOK_EMPTY` looks pointless and is not — see the bootstrap trick below.

### Extraction

```c
void OnHook(HookDescriptor* hd, uintptr_t stackBase) {
    __try {
        uintptr_t context = *(uintptr_t*)stackBase;      // return address = call site
        uintptr_t context2 = 0;
        if (hd->flags & USING_SPLIT) {
            context2 = *(uintptr_t*)(stackBase + hd->splitOffset);
            if (hd->flags & SPLIT_INDIRECT)
                context2 = *(uintptr_t*)(context2 + hd->splitIndex);
        }

        uintptr_t data = *(uintptr_t*)(stackBase + hd->dataOffset);
        if (hd->flags & DATA_INDIRECT) data = *(uintptr_t*)(data + hd->dataIndex);
        data += hd->padding;

        int len = ComputeLength(hd, stackBase, data);
        if (len <= 0) return;
        if (len > MAX_TEXT) len = MAX_TEXT;                // clamp untrusted length

        if (hd->flags & NO_CONTEXT) context = 0;
        SendText(hd->address, context, context2, (void*)data, len);
    }
    __except (EXCEPTION_EXECUTE_HANDLER) {
        ReportOnce(hd);   // once per hook, or you flood the pipe
    }
}
```

**Wrap everything in SEH.** Not try/catch — Structured Exception Handling. Every
pointer here came from a `HookDescriptor` that may be a user's guess typed into a
text box. An access violation is the *expected* outcome of a wrong hook code, and
it must not crash the game. This is non-negotiable and it is why the injected side
of Textractor is written in a C++ dialect that avoids anything needing unwinding.

Note the interaction: MSVC will not let you use SEH (`__try`) and C++ objects
requiring destructors in the same function. Keep the SEH block minimal and push
the C++ into a separate `noexcept` function it calls.

**Length resolution**, in priority order:

1. Custom function pointer (engine-specific), e.g. V8's "read int32 at
   `data - 4`, reject if outside `(0, MAX)`".
2. `lengthArgIndex >= 2` — length is an argument at
   `*(stackBase + lengthArgIndex * sizeof(void*))`, doubled for UTF-16. Treat
   `-1` as "fall through to strlen".
3. `lengthArgIndex == 0` — `strlen`/`wcslen`, or scan for `nullTerminators`
   consecutive zero bytes if that field is set.
4. `lengthArgIndex == 1` — single character: 2 bytes for UTF-16, else 1–2 bytes
   per `IsDBCSLeadByteEx(codepage, byte)`.

**Buffer:** use a `thread_local` buffer for the message. Multiple game threads
will be inside your handler simultaneously. Do not allocate — you are in the
render path.

**Removal:** you need a barrier so you do not free a trampoline a thread is
executing. Textractor uses an interlocked `useCount` incremented at handler
entry, decremented at exit, then `MH_DisableHook`, `while (useCount != 0);`,
`MH_RemoveHook`. A spin is acceptable here because removal is rare; a lock on
the hot path is not.

## Step 5: Hook codes

Support the AGTH/Textractor grammar. This is the single highest-leverage
compatibility decision you can make.

```text
/H{A|B|W|H|S|Q|V|M}[F][null_length<][N][codepage#][padding+]
   data_offset[*deref1][:split_offset[*deref2]]@addr[:module[:function]]

/R{S|Q|V|M}[null_length<][codepage#]@addr
```

| Letter | Meaning |
|---|---|
| `A` | single char, big-endian, `lengthArgIndex = 1` |
| `B` | single char, `lengthArgIndex = 1` |
| `W` | single wide char |
| `H` | single wide char, hex dump |
| `S` | string |
| `Q` | UTF-16 string |
| `V` | UTF-8 string |
| `M` | UTF-16 string, hex dump |

Modifiers: `F` = full string (complete line per call), `N` = no context,
`<` = null-terminator count, `#` = codepage, `+` = padding, `*` = dereference,
`:` = split offset, `@` = address, then optional `:module:function`.

**Two compatibility traps:**

1. **The AGTH register skew.** AGTH's register offsets are 4 bytes off from the
   ITH/Textractor convention. Textractor compensates on parse with
   `if (offset < 0) offset -= 4;` (and the inverse on generate). Whether *you*
   need this depends on your stub's push layout. Determine it empirically: take
   a known-good published hook code for a game you have, and adjust until it
   extracts correctly. Then never change your stub's push order.
2. **Legacy suffixes.** Real-world codes carry trailing options like
   `/HQN936#-c*C:C@4AA:gdi.dll:GetTextOutA /KF`. Strip a leading `/` and
   everything from the second `/` onward.

**Make addresses portable.** An absolute address is useless after a restart.
When generating a code, `VirtualQueryEx` the address, resolve the owning module
via `GetModuleFileNameExW` on `info.AllocationBase`, and emit
`@<offset>:<module>.dll`. Without this, saved hooks break under ASLR and users
will report it as "hooks don't persist".

Write round-trip tests. Parse-then-generate must be idempotent for every code you
support, and malformed codes must be rejected rather than silently producing
`offset = 0`.

## Step 6: Sentence assembly

**This is where perceived quality is won or lost.** Interception is a solved
problem; turning a stream of per-glyph callbacks into readable lines is not.

### Thread identity

Key every text stream on `(pid, hookAddress, context, context2)`, where
`context` defaults to the return address — the identity of the *call site*. One
text function called from the dialogue path, the name plate, and the backlog
produces three streams the user can choose between. This is the feature that
makes a hooker usable on a real game, and it costs you one field.

Provide `NO_CONTEXT` for functions where the caller is uninformative, and a
"merge everything" mode for when the split is too aggressive.

### Reassembly

```text
Push(bytes, length):
  1. DBCS pairing: if length == 1 and a lead byte is pending, combine.
     If this byte is itself a lead byte (IsDBCSLeadByteEx), stash and emit nothing.
  2. Decode to UTF-16 (MultiByteToWideChar with the hook's codepage), or memcpy
     if already UTF-16, or hex-format if HEX_DUMP.
  3. If FULL_STRING, append newline.
  4. Optional repetition filtering (below).
  5. Record lastPushTime.

Flush (timer, every ~10ms):
  emit if buffer.size() > maxBufferSize (default ~3000)
     or now - lastPushTime > flushDelay (default ~500ms)
```

Step 1 is mandatory for legacy-codepage per-glyph hooks. Without it, every
two-byte Japanese character arrives as two separate mojibake bytes.

**The flush delay is your sentence boundary for most hooks.** Make it a
user-visible setting; there is no value that works for every game. Games with
typewriter text need a longer delay, games with rapid dialogue need shorter.

### Repetition filtering

Many engines re-render the entire accumulated line on every new character, so you
receive `A`, `AB`, `ABC`, `ABCD`… Textractor's `RemoveRepetition` handles this by
looking for a suffix of length > 6 repeated **three** times consecutively; three
copies means the line has stopped growing, so it truncates to one copy and emits
immediately. The return value is used as a "line complete" signal, not just as
cleanup.

Implement something like this and make it optional — it has false positives on
legitimately repetitive text.

### Backpressure

Cap your scrollback (Textractor: 10 MB default, trimmed on every flush). A
per-glyph hook on a long game will otherwise consume memory until it dies. This
was a real bug in Textractor with an issue number attached.

## Step 7: Finding hooks automatically

This is what separates a tool from a toy. Four tiers, cheapest first.

### Tier 1: Scripting runtime hooks (do these first)

Highest value per line of code. Each covers thousands of titles.

**Mono / Unity.** Hook the exported `mono_string_*` functions:
`mono_string_to_utf8`, `mono_string_to_utf16`, `mono_string_new`,
`mono_string_new_utf16`, `mono_string_intern`, and friends. `MonoString` is:

```c
struct MonoString { MonoObject object; int32_t length; uint16_t chars[]; };
// object = { MonoVTable* vtable; MonoThreadsSync* sync; }
// so on x86: length at +8, chars at +12.  On x64: length at +16, chars at +20.
```

Extract with `data = string->chars; len = string->length * 2`.

For JIT'd methods, you need the **bootstrap trick**, because `mono_domain_get`
returns nothing before the runtime initializes and JIT'd code does not exist at
inject time:

1. Install hooks on the exported `mono_string_*` APIs with `HOOK_EMPTY` set, so
   they patch but emit nothing.
2. Store a one-shot callback in an atomic global.
3. Your handler consumes that callback exactly once
   (`callback.exchange(nullptr)`), on the first call to any hooked Mono API — at
   which point the runtime is guaranteed live.
4. In the callback: scan `PAGE_EXECUTE_READWRITE` memory for a function prologue
   (`55 8b ec` on x86), ask `mono_jit_info_table_find` whether each candidate is
   real JIT'd code, get its name via `mono_pmip`, and hook the ones whose names
   look like string methods.

That is the entire technique for Unity, and it generalizes: any runtime that
JIT-compiles needs an in-process trigger rather than an inject-time scan.

**IL2CPP** (`GameAssembly.dll`) is precompiled, so there is no JIT to reflect.
Textractor gives up and just configures the hook search
(`boundaryModule = GameAssembly.dll`, `padding = 12` on x86 / `20` on x64). You
can do better: IL2CPP ships metadata (`global-metadata.dat`) and
`il2cpp_string_*` exports exist in many builds. Worth investigating if Unity
coverage matters to you.

**V8 / NW.js / Electron** (RPG Maker MV/MZ, many indie titles). Hook the mangled
export `v8::String::Write` — x86
`?Write@String@v8@@QBEHPAGHHH@Z`, x64 `?Write@String@v8@@QEBAHPEAGHHH@Z` — and
newer builds' `String::WriteToFlat`. Length is an int32 just before the character
data; `padding` is 23 or 11 depending on version. Search `node.dll`, `nw.dll`,
and the main module.

**CPython / Ren'Py.** Hook `PyUnicodeUCS2_Format` in `python2X.dll` or
`libpython2.X.dll`, first argument, `DATA_INDIRECT` with index 0x18. Probe minor
versions 0–8 in a loop. Modern Ren'Py is Python 3, so you will need to find the
equivalent (`PyUnicode_*`, and note PEP 393's compact representations mean the
character data location depends on the string's kind field — read
`PyASCIIObject`/`PyCompactUnicodeObject` properly rather than guessing an offset).

### Tier 2: Text-rendering API hooks (the fallback)

When nothing is recognized, hook the OS text APIs. Textractor covers:

- `gdi32`: `TextOutA/W`, `ExtTextOutA/W`, `GetTextExtentPoint32A/W`,
  `GetTextExtentExPointA/W`, `GetCharacterPlacementA/W`, `GetGlyphIndicesA/W`,
  `GetGlyphOutlineA/W`, `GetCharABCWidths*`, `GetCharWidth*`
- `user32`: `DrawTextA/W`, `DrawTextExA/W`, `TabbedTextOutA/W`,
  `GetTabbedTextExtentA/W`
- `gdiplus`: `GdipDrawString`, `GdipMeasureString`, `GdipAddPathString`,
  `GdipDrawDriverString`, `GdipMeasureCharacterRanges`

For a modern tool, add **DirectWrite** (`IDWriteTextLayout`,
`ID2D1RenderTarget::DrawText`/`DrawTextLayout`) and **Uniscribe**
(`ScriptStringAnalyse`, `ScriptTextOut`). DirectWrite in particular is where most
current Windows text rendering actually happens, and Textractor does not cover it
at all — that is a genuine gap you can beat it on.

Use the `hDC` (or render target pointer) as the split value, so text drawn to
different surfaces lands in different streams.

Expect per-glyph output with `lengthArgIndex = 1`. This tier is why sentence
assembly matters.

### Tier 3: Find the caller, not the callee

The technique that turns per-glyph GDI noise into whole lines: hook the *game's*
function that calls the text API, rather than the API.

```text
1. Scan the main module for `ff 15 <ptr>` (call dword ptr [IAT slot])
   where *ptr == GetGlyphOutlineW
2. Count matches; engines are identified by which occurrence to take (1st, 2nd, ...)
3. Walk backwards up to ~0x1000 bytes for a function prologue signature
   (55 8b ec = push ebp; mov ebp,esp / 53 56 57 = push ebx,esi,edi)
4. Hook that address instead
```

`engine.cc` is hundreds of variations on this theme. Each is tied to a specific
engine and often a specific build. This is the tier that rots. Only invest here
for engines you personally care about, and keep the disassembly listing in a
comment like Textractor does — future you will need it.

A related trick worth knowing: to hook a **vtable method with no export**,
construct the object. Textractor gets `ID3DXFont::DrawText` by scanning
`D3DXCreateFontIndirectA` for the second `call rel32` (the constructor), calling
it on a stack buffer to populate the vtable, then reading slots 14 and 15.

### Tier 4: Brute-force search

Hook every function-looking address, watch what strings flow through, report
plausible ones.

```text
1. Enumerate candidate addresses:
     - PE export directory of a chosen module, or
     - scan for prologue bytes (x86: 55 8b ec; x64: cc cc 48 89 with offset +2)
       within [minAddress, maxAddress]
2. Exclude addresses inside your own DLL
3. One trampoline per address; MH_CreateHook + MH_QueueEnableHook for all,
   then MH_ApplyQueued once (batched = one thread suspension, not N)
4. Sleep ~30s while the user advances the game's text
5. Queue-disable all, ApplyQueued, sleep 1s, remove all
6. Report records
```

The search handler has a constraint that dictates its entire implementation:

> **You cannot call any external function**, because you may have hooked it, and
> calling it would re-enter your handler infinitely.

So no `IsBadReadPtr`, no `memcpy`, no CRT. You need:

- **A hand-rolled bad-pointer check.** Probe inside SEH with a direct
  dereference, cache results in a direct-mapped table keyed on `address >> 12`.
  Critically: if you catch `EXCEPTION_GUARD_PAGE`, **restore `PAGE_GUARD`** with
  `VirtualProtect` — otherwise you break the target's stack-growth mechanism.
- **Interlocked intrinsics only** for counters (`_InterlockedIncrement`).
- **Manual byte loops** instead of `memcpy`/`strlen`.

For each hooked call, walk every saved register slot and the first ~10 stack
slots, with and without the configured `padding`, and try to read a string at
each. Then filter:

- Length window: accept only `12 < length < 500`.
- Dedup: hash `(slotIndex, address, a couple of characters)` into a large
  direct-mapped cache; skip repeats. Textractor uses 749,993 entries.
- Garbage rejection: count strings per checksum; if more than ~25 collide,
  the site is emitting boilerplate — skip it.

Filter again host-side with a user-editable regex. Default to a CJK range
(`[\x{3000}-\x{a000}]{4,}`) or a Latin range depending on target language.

**Warn the user before running this.** Tens of thousands of trampolines in a live
process is genuinely destabilizing, and honesty here buys you goodwill when it
crashes.

### The safe search: find known text

Ask the user for text they can see on screen. Encode it three ways (UTF-8,
selected codepage, UTF-16), search all `PAGE_READWRITE` memory for each, and
generate a **polling** (`DIRECT_READ`) hook for every hit. Skip addresses near
your own search buffer so you do not hook your own stack.

No code is patched, so this cannot destabilize anything. It is the right default
for a first-time user, and it is what Textractor's "Search for specific text"
does.

### Polling hooks

For `DIRECT_READ`, spawn a thread per hook:

```c
while (WaitForSingleObject(stopEvent, 500) == WAIT_TIMEOUT)
    if (memcmp(snapshot, location, lastLen) != 0)
        if (int len = ComputeLength(...)) { snapshot it; Emit(...); }
```

Limitations to document: no context value, misses anything that appears and
disappears within one interval, and re-emits on prefix changes. In exchange it
cannot crash the game.

## Step 8: Extensions

One exported function is enough:

```c
extern "C" __declspec(dllexport)
wchar_t* OnNewSentence(wchar_t* sentence, const InfoEntry* info);
```

Contract, which you must document precisely because plugin authors will get it
wrong:

- UTF-16, allocated with `HeapAlloc` on the process heap. To grow it,
  `HeapReAlloc` and **return the new pointer**.
- Writing a leading NUL discards the sentence and stops the chain.
- May run concurrently with itself; must be thread-safe.
- Will not run concurrently with `DllMain`.

Ship a shim so authors implement `bool ProcessSentence(std::wstring&, Info)` and
never see the raw buffer. Textractor's `extensionimpl.cpp` is 33 lines and worth
reading for the shape.

**Metadata ABI.** Pass a null-terminated array of `{const char* name, int64_t value}`
looked up by string comparison. It is crude and it is correct: it is stable across
compilers, C++ ABI versions, and languages, which is exactly what a plugin
boundary needs. Include function pointers (cast to `int64_t`) for callbacks like
"inject text into another stream".

Provide at least: current-stream flag, stream id, pid, hook address, hook name,
and an "add text" callback.

**Ordering matters and must be user-controlled.** Dedup and filtering before
translation (do not pay to translate garbage); clipboard capture before
translation (the user wants the original). Persist the order.

**Marshal to your UI thread** before touching host state from an extension
callback — the object a plugin references may not outlive the call.

One deployment nicety: Textractor renames `.dll` to `.xdll` and greps the file
for `"OnNewSentence"` before `LoadLibrary`, so a non-extension DLL is rejected
without ever being mapped and run. Cheap and worth copying.

## Testing

You cannot unit-test injection, so build these instead:

1. **A synthetic target.** A small app that calls `TextOutW`, `DrawTextW`,
   `GdipDrawString`, and a custom function with a known signature, on a timer,
   with known strings. This is your regression suite for the extraction path and
   it costs an hour.
2. **Round-trip tests for hook codes.** Parse → generate → parse must be stable;
   malformed input must be rejected. Textractor does this with an in-source
   `TEST` macro that spawns a thread at static-init in debug builds.
3. **Encoding fixtures.** Known byte sequences in Shift-JIS, UTF-8, UTF-16,
   including DBCS pairs split across two single-byte pushes, through the
   reassembly path.
4. **A fault-injection hook.** A descriptor with a deliberately wrong offset,
   asserting your SEH catches it, the game survives, and you report once rather
   than flooding.
5. **Multi-attach.** Two instances of the synthetic target at once, verifying
   pipe re-arming and per-process records.

## Mistakes that are expensive to fix later

Ordered by how much rework they cause.

1. **Not saving flags or XMM registers in the trampoline.** Produces
   nondeterministic corruption in the target, attributed to everything except
   your stub. Get this right before writing anything else.
2. **Committing to a stack-base layout without documenting it.** Your offset
   convention becomes part of your hook-code format. Changing the stub's push
   order later invalidates every code your users have shared.
3. **Not clamping lengths from the target.** A wrong hook yields a garbage length
   and you `memcpy` gigabytes into a 50 KB buffer.
4. **No SEH in the handler.** The first wrong hook code a user types crashes
   their game, and they conclude your tool is broken.
5. **Storing codepage globally instead of per hook.** Discovered when the first
   game with a UTF-8 script engine and an ANSI GDI fallback appears.
6. **Skipping the context/split value.** You will ship a tool that interleaves
   dialogue, name plates, and menu text into one stream, and retrofitting stream
   identity means changing your wire format and UI simultaneously.
7. **Not re-arming the pipe after connect.** Multi-attach silently does not work
   and the fix touches your whole connection lifecycle.
8. **Calling external functions from a brute-force-search handler.** Infinite
   recursion that manifests as an immediate hang under a debugger and is
   confusing until you know.
9. **Executable shared memory.** Works, but trips mitigations and AV. Split
   metadata (RW) from trampolines (RX) up front.
10. **Unbounded scrollback.** Fine in testing, kills long sessions.
11. **`std::thread` in `DllMain`.** Deadlock, intermittent, hard to attribute.
12. **Assuming `IsWow64Process` is enough.** Use `IsWow64Process2` so ARM64
    hosts and emulated targets are handled.

## What to build differently from Textractor

If you are starting now, these are the places where a new tool should not follow:

- **Cover DirectWrite and Direct2D.** Textractor's API tier stops at GDI/GDI+.
  Most current Windows text rendering is DirectWrite. This is the largest
  concrete coverage gap.
- **Treat x64 as primary.** Textractor's engine corpus is 32-bit only —
  `engine.cc` is not even compiled into the x64 binary. New targets are 64-bit.
- **Invest in runtime hooks, not engine signatures.** Five runtimes beat 122
  signatures for anything shipped after ~2015, and they do not rot per-patch.
- **Tag your text frames** rather than relying on PID values not colliding with
  enum values.
- **Restrict your IPC DACL** rather than opening it to every local process.
- **Split W^X.** Metadata section read-write, trampolines separately allocated
  and flipped to read-execute.
- **Handle IL2CPP properly.** Textractor punts to hook search. Metadata-driven
  extraction is achievable and would be a real differentiator for Unity titles.
- **Consider a modern IPC and UI.** A local WebSocket or gRPC channel and any UI
  stack you like, rather than Qt5 and raw pipes — though keep the *injected* side
  as dependency-free as Textractor's, because that constraint is real.

## Reference: what to read in Textractor

If Barry wants to read the original, this is the efficient order. Roughly 1,500
lines total gets you the whole design; the remaining 22,000 are engine
signatures.

| Concern | File | Lines |
|---|---|---|
| IPC structs and flags | `include/types.h`, `include/const.h` | ~150 |
| Object names | `include/defs.h` | 30 |
| Injection, pipe server, process records | `host/host.cpp` | 259 |
| Sentence assembly | `host/textthread.cpp` | 118 |
| Hook code codec | `host/hookcode.cpp` | 304 |
| DLL entry, pipe client, command dispatch | `texthook/main.cc` | 167 |
| **Trampoline and extraction** | `texthook/texthook.cc` | 331 |
| Brute-force search | `texthook/hookfinder.cc` | 286 |
| Engine detection entry point | `texthook/engine/match.cc` | 85 |
| API hook definitions | `texthook/engine/native/pchooks.cc` | 307 |
| x64 engine detection (readable, small) | `texthook/engine/match64.cc` | 243 |
| Extension ABI | `extensions/extension.h`, `extensions/extensionimpl.cpp` | 55 |
| Extension host | `GUI/extenwindow.cpp` | 177 |
| Mono bootstrap | `texthook/engine/engine.cc:16986-17108` | ~120 |

Start with `texthook/texthook.cc`. It is the whole idea in one file.
