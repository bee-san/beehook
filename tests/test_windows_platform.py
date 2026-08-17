"""The Windows acquisition layer imports safely on Linux and fails closed.

The acquisition path is Windows-only, but the platform-neutral core must be able
to import ``beehook.platform.windows`` on Linux CI without a Windows API or Frida
present (pyproject keeps that optional). So construction — not import — is where a
non-Windows host is refused, and it is refused with a clear ``PlatformError``.
"""

from __future__ import annotations

import ctypes
import hashlib
import importlib
from ctypes import wintypes

import pytest

from beehook.platform.base import PlatformError


def test_windows_module_imports_on_any_platform() -> None:
    module = importlib.import_module("beehook.platform.windows")
    # The concrete classes are present as importable symbols even off-Windows.
    for name in ("WindowsProcessMemory", "WindowsExecutableIdentity", "WindowsWindowMetrics"):
        assert hasattr(module, name)


def test_windows_classes_declare_the_platform_protocols() -> None:
    module = importlib.import_module("beehook.platform.windows")
    # Protocol conformance is structural; assert the methods exist on the class.
    assert hasattr(module.WindowsProcessMemory, "read")
    assert hasattr(module.WindowsProcessMemory, "is_readable")
    assert hasattr(module.WindowsProcessMemory, "module")
    assert hasattr(module.WindowsExecutableIdentity, "resolve")
    assert hasattr(module.WindowsWindowMetrics, "client_rect")


def test_constructing_a_windows_reader_off_windows_is_refused(monkeypatch) -> None:
    module = importlib.import_module("beehook.platform.windows")
    # Force the non-Windows branch regardless of the host actually running.
    monkeypatch.setattr(module.sys, "platform", "linux", raising=False)
    with pytest.raises(PlatformError, match="Windows"):
        module.WindowsProcessMemory(pid=4242)
    with pytest.raises(PlatformError, match="Windows"):
        module.WindowsExecutableIdentity()
    with pytest.raises(PlatformError, match="Windows"):
        module.WindowsWindowMetrics()


def test_windows_reader_uses_minimal_process_rights() -> None:
    module = importlib.import_module("beehook.platform.windows")
    # PROCESS_QUERY_INFORMATION (0x0400) | PROCESS_VM_READ (0x0010) and nothing
    # else — no VM_WRITE, no VM_OPERATION, no ALL_ACCESS (plan M6).
    assert module._PROCESS_QUERY_INFORMATION == 0x0400
    assert module._PROCESS_VM_READ == 0x0010
    assert module._OPEN_RIGHTS == (0x0400 | 0x0010)


def test_process_name_resolution_refuses_ambiguous_identity() -> None:
    module = importlib.import_module("beehook.platform.windows")
    with pytest.raises(PlatformError, match="ambiguous"):
        module._select_unique_process(((10, "Game.exe"), (20, "game.EXE")), "Game.exe")


def test_process_name_resolution_is_case_insensitive_and_exact() -> None:
    module = importlib.import_module("beehook.platform.windows")
    assert module._select_unique_process(
        ((10, "Other.exe"), (20, "GAME.exe")), "game.EXE"
    ) == 20


class _ProcessEnumerationApi:
    def __init__(self, *, terminal_error: int) -> None:
        self.ctypes = ctypes
        self.wintypes = wintypes
        self._last_error = 0
        self._terminal_error = terminal_error
        self.closed: list[int] = []
        self.kernel32 = self.Kernel32(self)

    class Kernel32:
        def __init__(self, owner: "_ProcessEnumerationApi") -> None:
            self.owner = owner

        def CreateToolhelp32Snapshot(self, _flags: int, _pid: int) -> int:
            return 77

        def Process32FirstW(self, _snapshot: int, entry_pointer: object) -> bool:
            entry = entry_pointer._obj
            entry.th32ProcessID = 4242
            entry.szExeFile = "Game.exe"
            return True

        def Process32NextW(self, _snapshot: int, _entry_pointer: object) -> bool:
            self.owner._last_error = self.owner._terminal_error
            return False

    def clear_last_error(self) -> None:
        self._last_error = 0

    def last_error(self) -> int:
        return self._last_error

    def error(self, operation: str) -> PlatformError:
        return PlatformError(
            f"{operation} failed with Win32 error {self._last_error}"
        )

    def close_handle(self, handle: int) -> None:
        self.closed.append(handle)


def _identity_with_api(api: object) -> object:
    module = importlib.import_module("beehook.platform.windows")
    identity = object.__new__(module.WindowsExecutableIdentity)
    identity._api = api
    return identity


def test_process_enumeration_treats_no_more_files_as_clean_end() -> None:
    module = importlib.import_module("beehook.platform.windows")
    api = _ProcessEnumerationApi(terminal_error=module._ERROR_NO_MORE_FILES)

    assert _identity_with_api(api)._processes() == ((4242, "Game.exe"),)
    assert api.closed == [77]


def test_process_enumeration_raises_on_nonterminal_next_error() -> None:
    api = _ProcessEnumerationApi(terminal_error=5)

    with pytest.raises(
        PlatformError,
        match=r"Process32NextW failed with Win32 error 5",
    ):
        _identity_with_api(api)._processes()

    assert api.closed == [77]


class _Ctypes32:
    c_void_p = ctypes.c_void_p
    c_ushort = ctypes.c_ushort

    @staticmethod
    def byref(value: object) -> object:
        return ctypes.byref(value)

    @staticmethod
    def sizeof(value: object) -> int:
        if value is ctypes.c_void_p:
            return 4
        return ctypes.sizeof(value)


class _ArchitectureApi:
    def __init__(
        self,
        *,
        preferred: bool,
        target_wow64: bool,
        host_wow64: bool,
    ) -> None:
        self.ctypes = _Ctypes32()
        self.wintypes = wintypes
        self.kernel32 = self.Kernel32(target_wow64, host_wow64)
        self._is_wow64_process2 = (
            self.kernel32.IsWow64Process2 if preferred else None
        )

    class Kernel32:
        def __init__(self, target_wow64: bool, host_wow64: bool) -> None:
            self.target_wow64 = target_wow64
            self.host_wow64 = host_wow64

        def IsWow64Process2(
            self,
            _handle: int,
            process_machine: object,
            native_machine: object,
        ) -> bool:
            process_machine._obj.value = 0
            native_machine._obj.value = 0x8664
            return True

        def IsWow64Process(self, handle: int, result: object) -> bool:
            result._obj.value = (
                self.host_wow64 if handle == -1 else self.target_wow64
            )
            return True

        def GetCurrentProcess(self) -> int:
            return -1

    @staticmethod
    def error(operation: str) -> PlatformError:
        return PlatformError(f"{operation} failed")


def test_is_wow64_process2_classifies_native_x64_from_32bit_python() -> None:
    module = importlib.import_module("beehook.platform.windows")
    api = _ArchitectureApi(
        preferred=True,
        target_wow64=False,
        host_wow64=True,
    )

    assert module._Win32.process_arch(api, 99) == "x64"


def test_wow64_fallback_compares_host_and_target_state() -> None:
    module = importlib.import_module("beehook.platform.windows")
    api = _ArchitectureApi(
        preferred=False,
        target_wow64=False,
        host_wow64=True,
    )

    assert module._Win32.process_arch(api, 99) == "x64"


class _ExecutableIdentityApi:
    def __init__(
        self,
        module: object,
        *,
        replacement: bool = False,
        reparse: bool = False,
        truncated: bool = False,
        changed_process_path: bool = False,
        changed_final_path: bool = False,
    ) -> None:
        self.module = module
        attributes = (
            module._FILE_ATTRIBUTE_REPARSE_POINT if reparse else 0x80
        )
        self.held_identity = module._FileIdentity(7, 100, 4, 11, attributes)
        current_index = 200 if replacement else 100
        self.current_identity = module._FileIdentity(
            7,
            current_index,
            4,
            11,
            0x80,
        )
        self.process_paths = [
            r"C:\Games\Game.exe",
            r"C:\Games\Other.exe"
            if changed_process_path
            else r"C:\Games\Game.exe",
        ]
        self.file_handles = [101, 102]
        self.closed: list[int] = []
        self.offsets = {101: 0, 102: 0}
        self.contents = {101: b"ga" if truncated else b"game", 102: b"game"}
        self.final_calls: dict[int, int] = {}
        self.changed_final_path = changed_final_path

    def process_image_path(self, _process_handle: int) -> str:
        return self.process_paths.pop(0)

    def open_executable(self, path: str) -> int:
        assert path in (r"C:\Games\Game.exe", r"C:\Games\Other.exe")
        return self.file_handles.pop(0)

    def file_info(self, handle: int) -> object:
        return self.held_identity if handle == 101 else self.current_identity

    def final_path(self, handle: int) -> str:
        calls = self.final_calls.get(handle, 0)
        self.final_calls[handle] = calls + 1
        if self.changed_final_path and handle == 101 and calls > 0:
            return r"\\?\C:\Games\Other.exe"
        return r"\\?\C:\Games\Game.exe"

    def read_file(self, handle: int, size: int) -> bytes:
        offset = self.offsets[handle]
        data = self.contents[handle][offset : offset + size]
        self.offsets[handle] += len(data)
        return data

    @staticmethod
    def process_arch(_handle: int) -> str:
        return "x64"

    def close_handle(self, handle: int) -> None:
        self.closed.append(handle)


def test_executable_identity_uses_read_only_reparse_safe_open_flags() -> None:
    module = importlib.import_module("beehook.platform.windows")

    assert module._EXECUTABLE_ACCESS == module._GENERIC_READ
    assert module._EXECUTABLE_ACCESS & module._GENERIC_WRITE == 0
    assert module._EXECUTABLE_FLAGS & module._FILE_FLAG_OPEN_REPARSE_POINT


def test_executable_identity_hashes_the_held_file_handle() -> None:
    module = importlib.import_module("beehook.platform.windows")
    api = _ExecutableIdentityApi(module)

    target = module._target_info_for_handle(api, 4242, 55)

    assert target.pid == 4242
    assert target.executable_path == r"C:\Games\Game.exe"
    assert target.executable_name == "Game.exe"
    assert target.arch == "x64"
    assert target.sha256 == hashlib.sha256(b"game").hexdigest()
    assert api.closed == [102, 101]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"replacement": True}, "replaced|identity"),
        ({"reparse": True}, "reparse"),
        ({"truncated": True}, "short|truncated|changed"),
        ({"changed_process_path": True}, "process image path.*changed"),
        ({"changed_final_path": True}, "final path.*changed"),
    ],
    ids=[
        "path-replacement",
        "reparse-point",
        "truncated-read",
        "process-path-change",
        "final-path-change",
    ],
)
def test_executable_identity_fails_closed_on_unstable_file(
    kwargs: dict[str, bool],
    message: str,
) -> None:
    module = importlib.import_module("beehook.platform.windows")
    api = _ExecutableIdentityApi(module, **kwargs)

    with pytest.raises(PlatformError, match=message):
        module._target_info_for_handle(api, 4242, 55)
