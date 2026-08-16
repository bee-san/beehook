"""External Win32 process identity, memory, module, and window access.

Imports are safe on non-Windows hosts. Constructors bind Win32 lazily and fail
closed elsewhere; no code is injected into the target process.
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from typing import Iterable

from .base import Arch, ClientRect, ModuleInfo, PlatformError, TargetInfo

__all__ = [
    "WindowsProcessMemory",
    "WindowsExecutableIdentity",
    "WindowsWindowMetrics",
]

_PROCESS_QUERY_INFORMATION = 0x0400
_PROCESS_VM_READ = 0x0010
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_OPEN_RIGHTS = _PROCESS_QUERY_INFORMATION | _PROCESS_VM_READ

_MEM_COMMIT = 0x1000
_PAGE_NOACCESS = 0x01
_PAGE_GUARD = 0x100
_READABLE_PROTECTIONS = frozenset({0x02, 0x04, 0x20, 0x40, 0x80})
_LIST_MODULES_ALL = 0x03
_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = -1


def _require_windows(what: str) -> None:
    if not sys.platform.startswith("win"):
        raise PlatformError(
            f"{what} requires a Windows host; this process is running on {sys.platform!r}"
        )


def _select_unique_process(processes: Iterable[tuple[int, str]], name: str) -> int:
    """Select one exact case-insensitive process name or fail closed."""
    matches = [pid for pid, candidate in processes if candidate.casefold() == name.casefold()]
    if not matches:
        raise PlatformError(f"process {name!r} was not found")
    if len(matches) != 1:
        raise PlatformError(
            f"ambiguous process identity for {name!r}: matched {len(matches)} processes"
        )
    return matches[0]


class _Win32:
    """Lazily bound ctypes surface; instantiated only on Windows."""

    def __init__(self) -> None:  # pragma: no cover - exercised by Windows harness
        _require_windows("Win32 API")
        import ctypes
        from ctypes import wintypes

        self.ctypes = ctypes
        self.wintypes = wintypes
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.psapi = ctypes.WinDLL("psapi", use_last_error=True)
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self._bind_functions()

    def _bind_functions(self) -> None:  # pragma: no cover - Windows-only
        c = self.ctypes
        w = self.wintypes
        pointer = c.c_void_p

        self.kernel32.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        self.kernel32.OpenProcess.restype = w.HANDLE
        self.kernel32.CloseHandle.argtypes = [w.HANDLE]
        self.kernel32.CloseHandle.restype = w.BOOL
        self.kernel32.IsWow64Process.argtypes = [w.HANDLE, c.POINTER(w.BOOL)]
        self.kernel32.IsWow64Process.restype = w.BOOL
        self.kernel32.VirtualQueryEx.argtypes = [w.HANDLE, pointer, pointer, c.c_size_t]
        self.kernel32.VirtualQueryEx.restype = c.c_size_t
        self.kernel32.ReadProcessMemory.argtypes = [
            w.HANDLE,
            pointer,
            pointer,
            c.c_size_t,
            c.POINTER(c.c_size_t),
        ]
        self.kernel32.ReadProcessMemory.restype = w.BOOL
        self.kernel32.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
        self.kernel32.CreateToolhelp32Snapshot.restype = w.HANDLE
        self.kernel32.Process32FirstW.argtypes = [w.HANDLE, pointer]
        self.kernel32.Process32FirstW.restype = w.BOOL
        self.kernel32.Process32NextW.argtypes = [w.HANDLE, pointer]
        self.kernel32.Process32NextW.restype = w.BOOL
        self.kernel32.QueryFullProcessImageNameW.argtypes = [
            w.HANDLE,
            w.DWORD,
            w.LPWSTR,
            c.POINTER(w.DWORD),
        ]
        self.kernel32.QueryFullProcessImageNameW.restype = w.BOOL

        self.psapi.EnumProcessModulesEx.argtypes = [
            w.HANDLE,
            c.POINTER(w.HMODULE),
            w.DWORD,
            c.POINTER(w.DWORD),
            w.DWORD,
        ]
        self.psapi.EnumProcessModulesEx.restype = w.BOOL
        self.psapi.GetModuleFileNameExW.argtypes = [
            w.HANDLE,
            w.HMODULE,
            w.LPWSTR,
            w.DWORD,
        ]
        self.psapi.GetModuleFileNameExW.restype = w.DWORD
        self.psapi.GetModuleInformation.argtypes = [w.HANDLE, w.HMODULE, pointer, w.DWORD]
        self.psapi.GetModuleInformation.restype = w.BOOL

        self.user32.EnumWindows.argtypes = [self.WNDENUMPROC, w.LPARAM]
        self.user32.EnumWindows.restype = w.BOOL
        self.user32.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
        self.user32.GetWindowThreadProcessId.restype = w.DWORD
        self.user32.IsWindowVisible.argtypes = [w.HWND]
        self.user32.IsWindowVisible.restype = w.BOOL
        self.user32.GetClientRect.argtypes = [w.HWND, pointer]
        self.user32.GetClientRect.restype = w.BOOL

    def error(self, operation: str) -> PlatformError:  # pragma: no cover - Windows-only
        code = self.ctypes.get_last_error()
        return PlatformError(f"{operation} failed with Win32 error {code}: {self.ctypes.FormatError(code)}")

    def open_process(self, pid: int, rights: int) -> int:  # pragma: no cover - Windows-only
        handle = self.kernel32.OpenProcess(rights, False, pid)
        if not handle:
            raise self.error("OpenProcess")
        return handle

    def close_handle(self, handle: int | None) -> None:  # pragma: no cover - Windows-only
        if handle:
            self.kernel32.CloseHandle(handle)

    def process_arch(self, handle: int) -> Arch:  # pragma: no cover - Windows-only
        wow64 = self.wintypes.BOOL()
        if not self.kernel32.IsWow64Process(handle, self.ctypes.byref(wow64)):
            raise self.error("IsWow64Process")
        if wow64.value:
            return "ia32"
        return "x64" if self.ctypes.sizeof(self.ctypes.c_void_p) == 8 else "ia32"


class WindowsProcessMemory:
    """Exact external reads using QUERY_INFORMATION | VM_READ and no write rights."""

    def __init__(self, *, pid: int) -> None:
        _require_windows("WindowsProcessMemory")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise PlatformError("pid must be a positive integer")
        self._pid = pid
        self.pid = pid
        self._api = _Win32()
        self._handle = self._api.open_process(pid, _OPEN_RIGHTS)
        self._closed = False

    def close(self) -> None:  # pragma: no cover - Windows-only
        if not self._closed:
            self._api.close_handle(self._handle)
            self._closed = True

    def __enter__(self) -> "WindowsProcessMemory":  # pragma: no cover - Windows-only
        return self

    def __exit__(self, *_args: object) -> None:  # pragma: no cover - Windows-only
        self.close()

    def __del__(self) -> None:  # pragma: no cover - best effort
        try:
            self.close()
        except Exception:
            pass

    def _require_open(self) -> None:  # pragma: no cover - Windows-only
        if self._closed:
            raise PlatformError("process memory handle is closed")

    def module(self, name: str) -> ModuleInfo:  # pragma: no cover - Windows-only
        self._require_open()
        c = self._api.ctypes
        w = self._api.wintypes

        class MODULEINFO(c.Structure):
            _fields_ = [
                ("lpBaseOfDll", c.c_void_p),
                ("SizeOfImage", w.DWORD),
                ("EntryPoint", c.c_void_p),
            ]

        capacity = 256
        while capacity <= 4096:
            modules = (w.HMODULE * capacity)()
            needed = w.DWORD()
            ok = self._api.psapi.EnumProcessModulesEx(
                self._handle,
                modules,
                c.sizeof(modules),
                c.byref(needed),
                _LIST_MODULES_ALL,
            )
            if not ok:
                raise self._api.error("EnumProcessModulesEx")
            count = needed.value // c.sizeof(w.HMODULE)
            if count <= capacity:
                break
            capacity = count
        else:
            raise PlatformError("module enumeration returned an implausible module count")

        for handle in modules[:count]:
            buffer = c.create_unicode_buffer(32768)
            if not self._api.psapi.GetModuleFileNameExW(
                self._handle, handle, buffer, len(buffer)
            ):
                continue
            if Path(buffer.value).name.casefold() != name.casefold():
                continue
            info = MODULEINFO()
            if not self._api.psapi.GetModuleInformation(
                self._handle, handle, c.byref(info), c.sizeof(info)
            ):
                raise self._api.error("GetModuleInformation")
            return ModuleInfo(
                name=Path(buffer.value).name,
                base=int(info.lpBaseOfDll),
                size=int(info.SizeOfImage),
                arch=self._api.process_arch(self._handle),
            )
        raise PlatformError(f"module {name!r} was not found in pid {self._pid}")

    def target_info(self) -> TargetInfo:  # pragma: no cover - Windows-only
        """Identify the process through this exact open handle (no PID reuse gap)."""
        self._require_open()
        return _target_info_for_handle(self._api, self._pid, self._handle)

    def is_readable(self, address: int, size: int) -> bool:  # pragma: no cover - Windows-only
        self._require_open()
        if (
            isinstance(address, bool)
            or isinstance(size, bool)
            or not isinstance(address, int)
            or not isinstance(size, int)
            or address < 0
            or size < 0
        ):
            return False
        if size == 0:
            return True

        c = self._api.ctypes
        w = self._api.wintypes

        class MEMORY_BASIC_INFORMATION(c.Structure):
            _fields_ = [
                ("BaseAddress", c.c_void_p),
                ("AllocationBase", c.c_void_p),
                ("AllocationProtect", w.DWORD),
                ("PartitionId", w.WORD),
                ("RegionSize", c.c_size_t),
                ("State", w.DWORD),
                ("Protect", w.DWORD),
                ("Type", w.DWORD),
            ]

        end = address + size
        if end <= address:
            return False
        cursor = address
        while cursor < end:
            mbi = MEMORY_BASIC_INFORMATION()
            returned = self._api.kernel32.VirtualQueryEx(
                self._handle, c.c_void_p(cursor), c.byref(mbi), c.sizeof(mbi)
            )
            if returned != c.sizeof(mbi):
                return False
            protection = int(mbi.Protect)
            base_protection = protection & 0xFF
            if (
                mbi.State != _MEM_COMMIT
                or protection & (_PAGE_GUARD | _PAGE_NOACCESS)
                or base_protection not in _READABLE_PROTECTIONS
            ):
                return False
            region_end = int(mbi.BaseAddress) + int(mbi.RegionSize)
            if region_end <= cursor:
                return False
            cursor = min(region_end, end)
        return True

    def read(self, address: int, size: int) -> bytes:  # pragma: no cover - Windows-only
        self._require_open()
        if not self.is_readable(address, size):
            raise PlatformError(
                f"address range 0x{address:x}+{size} is not committed/readable"
            )
        if size == 0:
            return b""
        c = self._api.ctypes
        buffer = (c.c_ubyte * size)()
        read_count = c.c_size_t()
        ok = self._api.kernel32.ReadProcessMemory(
            self._handle,
            c.c_void_p(address),
            c.byref(buffer),
            size,
            c.byref(read_count),
        )
        if not ok:
            raise self._api.error("ReadProcessMemory")
        if read_count.value != size:
            raise PlatformError(
                f"short ReadProcessMemory: expected {size} bytes, got {read_count.value}"
            )
        return bytes(buffer)


class WindowsExecutableIdentity:
    """Resolve a unique process and hash its on-disk executable bytes."""

    def __init__(self) -> None:
        _require_windows("WindowsExecutableIdentity")
        self._api = _Win32()

    def _processes(self) -> tuple[tuple[int, str], ...]:  # pragma: no cover - Windows-only
        c = self._api.ctypes
        w = self._api.wintypes

        class PROCESSENTRY32W(c.Structure):
            _fields_ = [
                ("dwSize", w.DWORD),
                ("cntUsage", w.DWORD),
                ("th32ProcessID", w.DWORD),
                ("th32DefaultHeapID", c.c_size_t),
                ("th32ModuleID", w.DWORD),
                ("cntThreads", w.DWORD),
                ("th32ParentProcessID", w.DWORD),
                ("pcPriClassBase", c.c_long),
                ("dwFlags", w.DWORD),
                ("szExeFile", w.WCHAR * 260),
            ]

        snapshot = self._api.kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if snapshot in (_INVALID_HANDLE_VALUE, c.c_void_p(-1).value):
            raise self._api.error("CreateToolhelp32Snapshot")
        entries: list[tuple[int, str]] = []
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = c.sizeof(entry)
            if not self._api.kernel32.Process32FirstW(snapshot, c.byref(entry)):
                raise self._api.error("Process32FirstW")
            while True:
                entries.append((int(entry.th32ProcessID), entry.szExeFile))
                if not self._api.kernel32.Process32NextW(snapshot, c.byref(entry)):
                    break
        finally:
            self._api.close_handle(snapshot)
        return tuple(entries)

    def resolve(
        self, *, pid: int | None = None, name: str | None = None
    ) -> TargetInfo:  # pragma: no cover - Windows-only
        if (pid is None) == (name is None):
            raise PlatformError("resolve requires exactly one of pid or name")
        if name is not None:
            if not name or Path(name).name != name:
                raise PlatformError("process name must be a non-empty leaf filename")
            pid = _select_unique_process(self._processes(), name)
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise PlatformError("pid must be a positive integer")

        handle = self._api.open_process(pid, _PROCESS_QUERY_LIMITED_INFORMATION)
        try:
            return _target_info_for_handle(self._api, pid, handle)
        finally:
            self._api.close_handle(handle)


class WindowsWindowMetrics:
    """Return the largest visible positive client rect owned by a process."""

    def __init__(self) -> None:
        _require_windows("WindowsWindowMetrics")
        self._api = _Win32()

    def client_rect(self, *, pid: int) -> ClientRect:  # pragma: no cover - Windows-only
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise PlatformError("pid must be a positive integer")
        c = self._api.ctypes
        w = self._api.wintypes

        class RECT(c.Structure):
            _fields_ = [("left", c.c_long), ("top", c.c_long), ("right", c.c_long), ("bottom", c.c_long)]

        candidates: list[ClientRect] = []
        @self._api.WNDENUMPROC
        def visit(hwnd: int, _lparam: int) -> bool:
            owner = w.DWORD()
            self._api.user32.GetWindowThreadProcessId(hwnd, c.byref(owner))
            if owner.value != pid or not self._api.user32.IsWindowVisible(hwnd):
                return True
            rect = RECT()
            if self._api.user32.GetClientRect(hwnd, c.byref(rect)):
                width = int(rect.right - rect.left)
                height = int(rect.bottom - rect.top)
                if width > 0 and height > 0:
                    candidates.append(ClientRect(width, height))
            return True

        if not self._api.user32.EnumWindows(visit, 0):
            raise self._api.error("EnumWindows")
        if not candidates:
            raise PlatformError(f"no visible positive client rect for pid {pid}")
        return max(candidates, key=lambda rect: rect.width * rect.height)


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _target_info_for_handle(api: _Win32, pid: int, handle: int) -> TargetInfo:
    """Resolve path/hash/arch from one already-open process handle."""
    c = api.ctypes
    capacity = 32768
    buffer = c.create_unicode_buffer(capacity)
    length = api.wintypes.DWORD(capacity)
    if not api.kernel32.QueryFullProcessImageNameW(handle, 0, buffer, c.byref(length)):
        raise api.error("QueryFullProcessImageNameW")
    path = os.path.realpath(buffer.value)
    try:
        digest = _sha256_file(path)
    except OSError as exc:
        raise PlatformError(f"cannot hash target executable {path!r}: {exc}") from exc
    return TargetInfo(pid, path, Path(path).name, api.process_arch(handle), digest)
