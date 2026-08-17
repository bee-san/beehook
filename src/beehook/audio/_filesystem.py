"""Fail-closed filesystem primitives for session audio.

All callers operate on one explicitly trusted directory. POSIX file opens walk
that directory from the filesystem root with ``openat`` + ``O_NOFOLLOW`` so an
ancestor cannot be substituted with a symlink between validation and use.
Windows rejects every reparse component and verifies the opened handle's final
path before reading from it.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import BinaryIO


def lexical_absolute(path: Path | str) -> Path | None:
    candidate = Path(path)
    if ".." in candidate.parts:
        return None
    return Path(os.path.abspath(os.fspath(candidate)))


def is_reparse(info: os.stat_result) -> bool:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(getattr(info, "st_file_attributes", 0) & reparse_flag)


def is_safe_directory(path: Path | str, *, allow_missing: bool = False) -> bool:
    absolute = lexical_absolute(path)
    if absolute is None:
        return False
    missing = False
    for component in _components(absolute):
        if missing:
            continue
        try:
            info = component.lstat()
        except FileNotFoundError:
            if not allow_missing:
                return False
            missing = True
            continue
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or is_reparse(info):
            return False
    if missing:
        return allow_missing
    try:
        final = absolute.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(final.st_mode) and not is_reparse(final)


def ensure_safe_directory(path: Path | str) -> Path | None:
    absolute = lexical_absolute(path)
    if absolute is None or not is_safe_directory(absolute, allow_missing=True):
        return None
    try:
        absolute.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return absolute if is_safe_directory(absolute) else None


def direct_child(root: Path, path: Path | str) -> Path | None:
    child = lexical_absolute(path)
    if child is None or _path_key(child.parent) != _path_key(root):
        return None
    return child


def open_bounded_regular(
    root: Path,
    name: str,
    max_bytes: int,
) -> tuple[BinaryIO, int] | None:
    if not _plain_name(name):
        return None
    if os.name == "nt":
        descriptor_and_size = _open_windows_regular(root, name, max_bytes)
    else:
        descriptor_and_size = _open_posix_regular(root, name, max_bytes)
    if descriptor_and_size is None:
        return None
    descriptor, size = descriptor_and_size
    try:
        return os.fdopen(descriptor, "rb"), size
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        return None


def open_new_regular(root: Path, name: str) -> BinaryIO | None:
    if not _plain_name(name):
        return None
    descriptor: int | None = None
    if os.name == "nt":
        if not is_safe_directory(root):
            return None
        path = root / name
        try:
            path.lstat()
        except FileNotFoundError:
            pass
        except OSError:
            return None
        else:
            return None
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOINHERIT", 0)
        )
        try:
            descriptor = os.open(path, flags, 0o600)
        except OSError:
            return None
        if not _windows_descriptor_is_direct_child(descriptor, root):
            os.close(descriptor)
            return None
    else:
        root_descriptor = open_safe_directory_fd(root)
        if root_descriptor is None:
            return None
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            descriptor = os.open(name, flags, 0o600, dir_fd=root_descriptor)
        except OSError:
            return None
        finally:
            os.close(root_descriptor)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or is_reparse(info):
            os.close(descriptor)
            return None
        return os.fdopen(descriptor, "w+b")
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        return None


def safe_unlink_child(root: Path, name: str) -> bool:
    if not _plain_name(name):
        return False
    if os.name == "nt":
        if not is_safe_directory(root):
            return False
        try:
            (root / name).unlink(missing_ok=True)
        except OSError:
            return False
        return True
    root_descriptor = open_safe_directory_fd(root)
    if root_descriptor is None:
        return False
    try:
        try:
            os.unlink(name, dir_fd=root_descriptor)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return True
    finally:
        os.close(root_descriptor)


def open_safe_directory_fd(path: Path | str) -> int | None:
    if os.name == "nt":
        return None
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = getattr(os, "O_DIRECTORY", 0)
    if not nofollow or not directory or os.open not in os.supports_dir_fd:
        return None
    absolute = lexical_absolute(path)
    if absolute is None:
        return None
    flags = os.O_RDONLY | nofollow | directory | getattr(os, "O_CLOEXEC", 0)
    parts = absolute.parts
    if not parts:
        return None
    try:
        descriptor = os.open(absolute.anchor, flags)
    except OSError:
        return None
    try:
        for part in parts[1:]:
            next_descriptor = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
        info = os.fstat(descriptor)
        if not stat.S_ISDIR(info.st_mode) or is_reparse(info):
            os.close(descriptor)
            return None
        return descriptor
    except OSError:
        try:
            os.close(descriptor)
        except OSError:
            pass
        return None


def _open_posix_regular(
    root: Path,
    name: str,
    max_bytes: int,
) -> tuple[int, int] | None:
    root_descriptor = open_safe_directory_fd(root)
    if root_descriptor is None:
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(name, flags, dir_fd=root_descriptor)
    except OSError:
        return None
    finally:
        os.close(root_descriptor)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or is_reparse(info)
            or info.st_size > max_bytes
        ):
            os.close(descriptor)
            return None
        return descriptor, info.st_size
    except OSError:
        try:
            os.close(descriptor)
        except OSError:
            pass
        return None


def _open_windows_regular(
    root: Path,
    name: str,
    max_bytes: int,
) -> tuple[int, int] | None:
    if not is_safe_directory(root):
        return None
    path = root / name
    try:
        before = path.lstat()
    except OSError:
        return None
    if (
        stat.S_ISLNK(before.st_mode)
        or is_reparse(before)
        or not stat.S_ISREG(before.st_mode)
        or before.st_size > max_bytes
    ):
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOINHERIT", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError:
        return None
    try:
        opened = os.fstat(descriptor)
        after = path.lstat()
        if (
            not stat.S_ISREG(opened.st_mode)
            or is_reparse(opened)
            or opened.st_size > max_bytes
            or _identity(before) != _identity(opened)
            or _identity(after) != _identity(opened)
            or not _windows_descriptor_is_direct_child(descriptor, root)
            or not is_safe_directory(root)
        ):
            os.close(descriptor)
            return None
        return descriptor, opened.st_size
    except OSError:
        try:
            os.close(descriptor)
        except OSError:
            pass
        return None


def _windows_descriptor_is_direct_child(descriptor: int, root: Path) -> bool:
    try:
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(descriptor)
        buffer = ctypes.create_unicode_buffer(32768)
        get_final_path = ctypes.windll.kernel32.GetFinalPathNameByHandleW
        get_final_path.argtypes = (
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
        )
        get_final_path.restype = ctypes.c_uint32
        length = get_final_path(handle, buffer, len(buffer), 0)
        if length == 0 or length >= len(buffer):
            return False
        final = buffer.value
    except (AttributeError, OSError, ValueError):
        return False
    if final.startswith("\\\\?\\UNC\\"):
        final = "\\\\" + final[8:]
    elif final.startswith("\\\\?\\"):
        final = final[4:]
    return _path_key(Path(final).parent) == _path_key(root)


def _components(path: Path) -> tuple[Path, ...]:
    parts = path.parts
    if not parts:
        return ()
    current = Path(path.anchor)
    result = [current]
    for part in parts[1:]:
        current /= part
        result.append(current)
    return tuple(result)


def _plain_name(name: str) -> bool:
    return (
        isinstance(name, str)
        and bool(name)
        and name not in {".", ".."}
        and Path(name).name == name
    )


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        getattr(info, "st_mtime_ns", 0),
    )
