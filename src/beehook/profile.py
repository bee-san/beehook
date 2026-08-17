"""Validated profile loading and fail-closed target selection."""

from __future__ import annotations

import datetime
import hashlib
from importlib import resources
import os
import re
import stat
import sys
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterable, Literal

from . import SCHEMA_MAX
from .hookspec import (
    Assembly,
    HookSpec,
    HookSpecError,
    canonical_encoding,
    validate_hookspec,
)

Arch = Literal["ia32", "x64"]
_ID_RE = re.compile(r"^[a-z0-9._-]+$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MAX_RVA = 0xFFFF_FFFF_FFFF
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400

_TOP_FIELDS = {"schema", "id", "engine", "meta", "target", "defaults", "hook", "geometry", "audio"}
_META_FIELDS = {
    "name", "game_version", "author", "contributors", "description",
    "known_issues", "credits", "status", "verified_on",
}
_VERIFIED_FIELDS = {"game_version", "sha256", "date", "by", "scenes", "clients", "beehook"}
_TARGET_FIELDS = {"arch", "module", "executable_names", "known_sha256"}
_DEFAULT_FIELDS = {"encoding", "max_bytes"}
_HOOK_FIELDS = {
    "id", "enabled", "resolve", "data_offset", "deref", "padding", "length",
    "null_terminators", "max_bytes", "encoding", "big_endian", "hex_dump",
    "no_context", "filter", "assembly", "call_sites",
}
_RESOLVE_FIELDS = {"mode", "module", "pattern", "entry_delta", "rva", "export", "offset"}
_LENGTH_FIELDS = {"mode", "offset", "bytes"}
_FILTER_FIELDS = {"mode_arg", "accepted", "min_chars"}
_ASSEMBLY_FIELDS = {"mode", "idle_ms", "separator", "dedupe_consecutive", "reverse", "max_chars"}
_CALL_SITE_FIELDS = {"policy", "list"}


class ProfileError(ValueError):
    """A profile is malformed, unsafe, absent, or ambiguous."""


@dataclass(frozen=True, slots=True)
class Profile:
    id: str
    name: str
    engine: str
    arch: Arch
    module: str
    executable_names: tuple[str, ...]
    known_sha256: tuple[str, ...]
    hooks: tuple[HookSpec, ...]
    directory: Path
    toml_sha256: str
    rank: int = -1


def _absolute_path(path: Path) -> Path:
    """Make a path absolute without resolving any links or reparse points."""
    return Path(os.path.abspath(os.fspath(path)))


def _is_reparse(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0)
        & _FILE_ATTRIBUTE_REPARSE_POINT
    )


def _inspect_path_components(
    path: Path,
    *,
    name: str,
    allow_missing: bool,
) -> tuple[Path, os.stat_result | None]:
    """lstat every existing component and reject all link-like traversal."""
    absolute = _absolute_path(path)
    anchor = Path(absolute.anchor)
    current = anchor
    components = absolute.parts[1:]
    paths = [anchor]
    for component in components:
        current = current / component
        paths.append(current)

    for component_path in paths:
        try:
            metadata = component_path.lstat()
        except FileNotFoundError:
            if allow_missing:
                return absolute, None
            raise ProfileError(f"{name} does not exist: {component_path}") from None
        except OSError as exc:
            raise ProfileError(
                f"cannot inspect {name} component {component_path}: {exc}"
            ) from exc
        if _is_reparse(metadata):
            containment = (
                " inside the profile directory" if "resource" in name else ""
            )
            raise ProfileError(
                f"{name}{containment} must not traverse a symbolic link or "
                f"reparse point: "
                f"{component_path}"
            )
        if component_path != absolute and not stat.S_ISDIR(metadata.st_mode):
            raise ProfileError(
                f"{name} ancestor must be a directory: {component_path}"
            )
    return absolute, metadata


def _validated_directory(
    path: Path,
    *,
    name: str,
    allow_missing: bool,
) -> Path:
    _, metadata = _inspect_path_components(
        path,
        name=name,
        allow_missing=allow_missing,
    )
    if metadata is None:
        return path
    if not stat.S_ISDIR(metadata.st_mode):
        raise ProfileError(f"{name} must be a directory: {path}")
    return path


def packaged_profiles_root() -> Path:
    """Return the validated profile root installed inside the beehook package."""
    resource = resources.files("beehook").joinpath("profiles")
    try:
        root = Path(resource)
    except TypeError as exc:
        raise ProfileError(
            "packaged profiles require a normal filesystem wheel installation"
        ) from exc
    return _validated_directory(
        root,
        name="packaged profiles root",
        allow_missing=False,
    )


def profile_search_roots(
    config_root: str | Path | None = None,
) -> tuple[Path, Path]:
    """Return user then packaged profile roots with deterministic precedence.

    On Windows, the default config root is ``%APPDATA%``. Tests and non-Windows
    callers must provide the equivalent root explicitly.
    """
    if config_root is None:
        if sys.platform != "win32":
            raise ProfileError(
                "config_root is required outside Windows when resolving profile roots"
            )
        appdata = os.environ.get("APPDATA")
        if not appdata:
            raise ProfileError("APPDATA is required when resolving profile roots")
        config = Path(appdata)
    else:
        config = Path(config_root)

    _validated_directory(config, name="profile config root", allow_missing=False)
    current = config
    for component in ("beehook", "profiles"):
        current = current / component
        _validated_directory(
            current,
            name="user profiles root",
            allow_missing=True,
        )
    return current, packaged_profiles_root()


def _mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProfileError(f"{name} must be a table")
    return value


def _reject_unknown(mapping: dict[str, Any], allowed: set[str], name: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise ProfileError(f"{name} has unknown field {unknown[0]!r}")


def _nonempty_str(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ProfileError(f"{name} must be a non-empty string")
    return value


def _str(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise ProfileError(f"{name} must be a string")
    return value


def _int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProfileError(f"{name} must be an integer")
    return value


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ProfileError(f"{name} must be a boolean")
    return value


def _string_tuple(value: object, name: str, *, nonempty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ProfileError(f"{name} must be a list of strings")
    result = tuple(value)
    if nonempty and (not result or any(not item for item in result)):
        raise ProfileError(f"{name} must contain non-empty strings")
    return result


def _int_tuple(value: object, name: str) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise ProfileError(f"{name} must be a list of integers")
    return tuple(_int(item, f"{name} element") for item in value)


def _normalized_resource_name(resource: str, name: str) -> str:
    if not resource:
        raise ProfileError(f"{name} must name a file inside the profile directory")
    if "\x00" in resource:
        raise ProfileError(f"{name} must name a file inside the profile directory")
    normalized = resource.replace("\\", "/")
    posix = PurePosixPath(normalized)
    windows = PureWindowsPath(resource)
    if (
        posix.is_absolute()
        or windows.is_absolute()
        or bool(windows.drive)
        or bool(windows.root)
        or ".." in posix.parts
        or ".." in windows.parts
        or any(":" in part for part in posix.parts)
        or not posix.parts
    ):
        raise ProfileError(f"{name} must name a file inside the profile directory")
    return posix.as_posix()


def _resource(
    profile_dir: Path,
    resource: str,
    name: str,
    *,
    required: bool = True,
) -> Path | None:
    normalized = _normalized_resource_name(resource, name)
    root = _absolute_path(profile_dir)
    _validated_directory(root, name="profile directory", allow_missing=False)
    candidate = root.joinpath(*PurePosixPath(normalized).parts)
    _, metadata = _inspect_path_components(
        candidate,
        name=f"{name} resource",
        allow_missing=not required,
    )
    if metadata is None:
        return None
    if not stat.S_ISREG(metadata.st_mode):
        raise ProfileError(f"{name} resource does not exist: {resource}")
    return candidate


def _file_object_identity(metadata: os.stat_result) -> tuple[int, int]:
    return int(metadata.st_dev), int(metadata.st_ino)


def _stable_file_metadata(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        int(metadata.st_dev),
        int(metadata.st_ino),
        stat.S_IFMT(metadata.st_mode),
        int(metadata.st_size),
        int(getattr(metadata, "st_mtime_ns", int(metadata.st_mtime * 1_000_000_000))),
        int(getattr(metadata, "st_ctime_ns", int(metadata.st_ctime * 1_000_000_000))),
        int(getattr(metadata, "st_file_attributes", 0)),
    )


def _open_regular_file(path: Path) -> int:
    file_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        return os.open(
            path,
            file_flags | getattr(os, "O_NOINHERIT", 0),
        )

    directory_flags = (
        os.O_RDONLY
        | os.O_DIRECTORY
        | os.O_NOFOLLOW
        | getattr(os, "O_CLOEXEC", 0)
    )
    current_fd = os.open(path.anchor, directory_flags)
    try:
        for component in path.parts[1:-1]:
            next_fd = os.open(
                component,
                directory_flags,
                dir_fd=current_fd,
            )
            os.close(current_fd)
            current_fd = next_fd
        return os.open(
            path.name,
            file_flags | os.O_NOFOLLOW,
            dir_fd=current_fd,
        )
    finally:
        os.close(current_fd)


def _read_resource(
    profile_dir: Path,
    resource: str,
    name: str,
    *,
    required: bool = True,
    max_bytes: int | None = None,
) -> tuple[Path, bytes] | None:
    if max_bytes is not None and (
        isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1
    ):
        raise ValueError("max_bytes must be a positive integer")
    path = _resource(
        profile_dir,
        resource,
        name,
        required=required,
    )
    if path is None:
        return None
    _, before = _inspect_path_components(
        path,
        name=f"{name} resource",
        allow_missing=False,
    )
    assert before is not None
    if max_bytes is not None and before.st_size > max_bytes:
        raise ProfileError(
            f"{name} resource {resource!r} exceeds the {max_bytes}-byte limit"
        )
    try:
        descriptor = _open_regular_file(path)
    except OSError as exc:
        raise ProfileError(
            f"cannot safely open {name} resource {resource!r}; "
            f"symbolic link, reparse point, or path changed: {exc}"
        ) from exc

    try:
        stream = open(descriptor, "rb", closefd=True)
    except OSError as exc:
        os.close(descriptor)
        raise ProfileError(
            f"cannot safely read {name} resource {resource!r}: {exc}"
        ) from exc
    try:
        with stream:
            opened_before = os.fstat(stream.fileno())
            if _is_reparse(opened_before) or not stat.S_ISREG(opened_before.st_mode):
                raise ProfileError(f"{name} resource must be a regular non-reparse file")
            if _file_object_identity(before) != _file_object_identity(opened_before):
                raise ProfileError(f"{name} resource changed while it was opened")
            data = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
            if max_bytes is not None and len(data) > max_bytes:
                raise ProfileError(
                    f"{name} resource {resource!r} exceeds the {max_bytes}-byte limit"
                )
            opened_after = os.fstat(stream.fileno())
    except OSError as exc:
        raise ProfileError(
            f"cannot safely read {name} resource {resource!r}: {exc}"
        ) from exc

    _, after = _inspect_path_components(
        path,
        name=f"{name} resource",
        allow_missing=False,
    )
    assert after is not None
    if (
        _stable_file_metadata(opened_before) != _stable_file_metadata(opened_after)
        or _file_object_identity(opened_after) != _file_object_identity(after)
        or _stable_file_metadata(opened_after) != _stable_file_metadata(after)
    ):
        raise ProfileError(f"{name} resource changed while it was read")
    return path, data


def _validate_encoding(profile_dir: Path, encoding: str) -> str:
    if encoding.startswith("decoder:"):
        resource = _normalized_resource_name(
            encoding.removeprefix("decoder:"),
            "decoder",
        )
        _resource(profile_dir, resource, "decoder")
        return f"decoder:{resource}"
    if encoding.startswith("table:"):
        table_and_fallback = encoding.removeprefix("table:").split("|", 1)
        resource = _normalized_resource_name(table_and_fallback[0], "table")
        _resource(profile_dir, resource, "table")
        encoding = f"table:{resource}"
        if len(table_and_fallback) == 2:
            encoding = f"{encoding}|{table_and_fallback[1]}"
    try:
        return canonical_encoding(encoding)
    except HookSpecError as exc:
        raise ProfileError(str(exc)) from exc


def _parse_rva(value: object) -> int:
    if isinstance(value, str) and re.fullmatch(r"0x[0-9a-fA-F]+", value):
        parsed = int(value, 16)
        if parsed <= _MAX_RVA:
            return parsed
        raise ProfileError(f"resolve.rva must be in 0x0..0x{_MAX_RVA:x}")
    raise ProfileError("resolve.rva must be a 0x-prefixed hexadecimal string")


def _plain_name(value: object, name: str) -> str:
    result = _nonempty_str(value, name)
    if (
        PurePosixPath(result).is_absolute()
        or PureWindowsPath(result).is_absolute()
        or any(separator in result for separator in ("/", "\\", ":"))
    ):
        raise ProfileError(f"{name} must be a file name, not a path")
    return result


def _validate_meta(meta: dict[str, Any]) -> str:
    _reject_unknown(meta, _META_FIELDS, "meta")
    name = _nonempty_str(meta.get("name"), "meta.name")
    for field in ("author", "description"):
        if field in meta:
            _nonempty_str(meta[field], f"meta.{field}")
    for field in ("game_version", "contributors", "known_issues", "credits"):
        if field in meta:
            _string_tuple(meta[field], f"meta.{field}")
    status = meta.get("status")
    if status is not None and status not in ("verified", "unverified", "deprecated"):
        raise ProfileError("meta.status must be 'verified', 'unverified', or 'deprecated'")
    verified = meta.get("verified_on", [])
    if not isinstance(verified, list):
        raise ProfileError("meta.verified_on must be an array of tables")
    if status == "verified" and not verified:
        raise ProfileError("meta.status 'verified' requires meta.verified_on evidence")
    for index, item in enumerate(verified):
        entry = _mapping(item, f"meta.verified_on[{index}]")
        _reject_unknown(entry, _VERIFIED_FIELDS, f"meta.verified_on[{index}]")
        required = {"date", "by", "sha256"}
        missing = sorted(required - set(entry))
        if missing:
            raise ProfileError(
                f"meta.verified_on[{index}] is missing required evidence field "
                f"{missing[0]!r}"
            )
        for field in ("game_version", "by", "beehook"):
            if field in entry:
                _nonempty_str(entry[field], f"meta.verified_on[{index}].{field}")
        if "sha256" in entry and not _SHA256_RE.fullmatch(
            _nonempty_str(entry["sha256"], f"meta.verified_on[{index}].sha256")
        ):
            raise ProfileError(f"meta.verified_on[{index}].sha256 must be 64 hexadecimal characters")
        date_value = entry["date"]
        if isinstance(date_value, str):
            try:
                datetime.date.fromisoformat(date_value)
            except ValueError as exc:
                raise ProfileError(
                    f"meta.verified_on[{index}].date must be an ISO date"
                ) from exc
        elif type(date_value) is not datetime.date:
            raise ProfileError(f"meta.verified_on[{index}].date must be a date")
        for field in ("scenes", "clients"):
            if field in entry:
                _string_tuple(
                    entry[field],
                    f"meta.verified_on[{index}].{field}",
                    nonempty=True,
                )
    return name


def _validate_capabilities(data: dict[str, Any]) -> None:
    if "geometry" in data:
        geometry = _mapping(data["geometry"], "geometry")
        _reject_unknown(geometry, {"enabled"}, "geometry")
        enabled = _bool(geometry.get("enabled", False), "geometry.enabled")
        if enabled:
            raise ProfileError("geometry profiles are not supported by this build")
    if "audio" in data:
        audio = _mapping(data["audio"], "audio")
        _reject_unknown(audio, {"enabled"}, "audio")
        _bool(audio.get("enabled", False), "audio.enabled")


def _load_hook(
    raw: object,
    defaults: dict[str, Any],
    profile_dir: Path,
    *,
    has_hash_pin: bool,
) -> HookSpec | None:
    hook = _mapping(raw, "hook")
    _reject_unknown(hook, _HOOK_FIELDS, "hook")
    enabled = _bool(hook.get("enabled", True), "hook.enabled")

    resolve = _mapping(hook.get("resolve"), "hook.resolve")
    _reject_unknown(resolve, _RESOLVE_FIELDS, "hook.resolve")
    mode = _nonempty_str(resolve.get("mode"), "hook.resolve.mode")
    module = _nonempty_str(resolve.get("module"), "hook.resolve.module")
    if mode == "signature":
        forbidden = set(resolve) & {"rva", "export", "offset"}
        required = "pattern"
    elif mode == "rva":
        forbidden = set(resolve) & {"pattern", "entry_delta", "export", "offset"}
        required = "rva"
    elif mode == "export":
        forbidden = set(resolve) & {"pattern", "entry_delta", "rva"}
        required = "export"
    else:
        forbidden = set()
        required = ""
    if forbidden:
        field = sorted(forbidden)[0]
        raise ProfileError(f"hook.resolve.{field} is only valid for its matching resolve mode")
    if required and required not in resolve:
        raise ProfileError(f"hook.resolve.{required} is required for {mode} resolve")
    rva = _parse_rva(resolve["rva"]) if mode == "rva" else None

    length = _mapping(hook.get("length", {}), "hook.length")
    filter_data = _mapping(hook.get("filter", {}), "hook.filter")
    assembly_data = _mapping(hook.get("assembly", {}), "hook.assembly")
    call_sites = _mapping(hook.get("call_sites", {}), "hook.call_sites")
    _reject_unknown(length, _LENGTH_FIELDS, "hook.length")
    _reject_unknown(filter_data, _FILTER_FIELDS, "hook.filter")
    _reject_unknown(assembly_data, _ASSEMBLY_FIELDS, "hook.assembly")
    _reject_unknown(call_sites, _CALL_SITE_FIELDS, "hook.call_sites")
    length_mode = _nonempty_str(length.get("mode", "strlen"), "hook.length.mode")
    if "offset" in length and length_mode != "arg":
        raise ProfileError("hook.length.offset is only valid for arg length mode")
    if "bytes" in length and length_mode != "fixed":
        raise ProfileError("hook.length.bytes is only valid for fixed length mode")

    encoding = _validate_encoding(
        profile_dir,
        _nonempty_str(
            hook.get("encoding", defaults.get("encoding", "cp932")),
            "hook.encoding",
        ),
    )

    assembly = Assembly(
        mode=_nonempty_str(assembly_data.get("mode", "passthrough"), "hook.assembly.mode"),
        idle_ms=_int(assembly_data.get("idle_ms", 200), "hook.assembly.idle_ms"),
        separator=_str(assembly_data.get("separator", "\n"), "hook.assembly.separator"),
        dedupe_consecutive=_bool(
            assembly_data.get("dedupe_consecutive", True),
            "hook.assembly.dedupe_consecutive",
        ),
        reverse=_bool(assembly_data.get("reverse", False), "hook.assembly.reverse"),
        max_chars=_int(assembly_data.get("max_chars", 3000), "hook.assembly.max_chars"),
    )
    try:
        spec = HookSpec(
            hook_id=_nonempty_str(hook.get("id"), "hook.id"),
            resolve=mode,  # type: ignore[arg-type]
            module=module,
            pattern=(
                _nonempty_str(resolve.get("pattern"), "hook.resolve.pattern")
                if mode == "signature"
                else None
            ),
            entry_delta=_int(resolve.get("entry_delta", 0), "hook.resolve.entry_delta"),
            rva=rva,
            has_hash_pin=has_hash_pin,
            export=(
                _nonempty_str(resolve.get("export"), "hook.resolve.export")
                if mode == "export"
                else None
            ),
            export_offset=_int(resolve.get("offset", 0), "hook.resolve.offset"),
            data_offset=_int(hook.get("data_offset", 0), "hook.data_offset"),
            deref=_int_tuple(hook.get("deref", []), "hook.deref"),
            padding=_int(hook.get("padding", 0), "hook.padding"),
            length_mode=length_mode,
            length_arg_offset=(
                _int(length["offset"], "hook.length.offset") if "offset" in length else None
            ),
            fixed_bytes=(
                _int(length["bytes"], "hook.length.bytes") if "bytes" in length else None
            ),
            null_terminators=_int(hook.get("null_terminators", 1), "hook.null_terminators"),
            max_bytes=_int(hook.get("max_bytes", defaults.get("max_bytes", 4096)), "hook.max_bytes"),
            encoding=encoding,
            single_char=length.get("mode") == "single_char",
            big_endian=_bool(hook.get("big_endian", False), "hook.big_endian"),
            hex_dump=_bool(hook.get("hex_dump", False), "hook.hex_dump"),
            no_context=_bool(hook.get("no_context", False), "hook.no_context"),
            call_site_policy=_nonempty_str(
                call_sites.get("policy", "any"), "hook.call_sites.policy"
            ),
            call_sites=_string_tuple(call_sites.get("list", []), "hook.call_sites.list"),
            filter_mode_arg=_int(filter_data.get("mode_arg", -1), "hook.filter.mode_arg"),
            filter_accepted=_int_tuple(filter_data.get("accepted", []), "hook.filter.accepted"),
            min_chars=_int(filter_data.get("min_chars", 1), "hook.filter.min_chars"),
            assembly=assembly,
        )
        validate_hookspec(spec)
    except (HookSpecError, TypeError) as exc:
        raise ProfileError(str(exc)) from exc
    return spec if enabled else None


def load_profile(profile_dir: str | Path) -> Profile:
    """Load and validate one profile directory without resolving target memory."""
    directory = _absolute_path(Path(profile_dir))
    _validated_directory(
        directory,
        name="profile directory",
        allow_missing=False,
    )
    try:
        loaded_manifest = _read_resource(
            directory,
            "profile.toml",
            "profile.toml",
        )
        assert loaded_manifest is not None
        _manifest, raw_bytes = loaded_manifest
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ProfileError(f"cannot load profile.toml in {directory}: {exc}") from exc

    root = _mapping(data, "profile")
    _reject_unknown(root, _TOP_FIELDS, "profile")

    schema = _int(root.get("schema"), "schema")
    if not 1 <= schema <= SCHEMA_MAX:
        raise ProfileError(f"profile schema {schema} is unsupported; build maximum is {SCHEMA_MAX}")
    profile_id = _nonempty_str(root.get("id"), "id")
    if not _ID_RE.fullmatch(profile_id):
        raise ProfileError("id must match [a-z0-9._-]+")
    if profile_id != directory.name:
        raise ProfileError(f"profile id {profile_id!r} must equal directory name {directory.name!r}")

    engine = _nonempty_str(root.get("engine"), "engine")
    meta = _mapping(root.get("meta"), "meta")
    name = _validate_meta(meta)
    target = _mapping(root.get("target"), "target")
    _reject_unknown(target, _TARGET_FIELDS, "target")
    arch = target.get("arch")
    if arch not in ("ia32", "x64"):
        raise ProfileError("target.arch must be 'ia32' or 'x64'")
    module = _plain_name(target.get("module"), "target.module")
    executable_names = tuple(
        _plain_name(item, "target.executable_names element")
        for item in _string_tuple(
        target.get("executable_names"), "target.executable_names", nonempty=True
        )
    )
    known_sha256 = tuple(
        value.lower()
        for value in _string_tuple(target.get("known_sha256", []), "target.known_sha256")
    )
    if any(not _SHA256_RE.fullmatch(value) for value in known_sha256):
        raise ProfileError("target.known_sha256 entries must be 64 hexadecimal characters")
    if len(known_sha256) != len(set(known_sha256)):
        raise ProfileError("target.known_sha256 entries must be unique")

    defaults = _mapping(root.get("defaults", {}), "defaults")
    _reject_unknown(defaults, _DEFAULT_FIELDS, "defaults")
    default_encoding = _validate_encoding(
        directory,
        _nonempty_str(defaults.get("encoding", "cp932"), "defaults.encoding"),
    )
    defaults = {**defaults, "encoding": default_encoding}
    _int(defaults.get("max_bytes", 4096), "defaults.max_bytes")
    _validate_capabilities(root)

    raw_hooks = root.get("hook")
    if not isinstance(raw_hooks, list) or not raw_hooks:
        raise ProfileError("hook must be a non-empty array of tables")
    hooks = tuple(
        spec
        for raw in raw_hooks
        if (spec := _load_hook(raw, defaults, directory, has_hash_pin=bool(known_sha256)))
        is not None
    )
    hook_ids = [_mapping(raw, "hook").get("id") for raw in raw_hooks]
    if len(hook_ids) != len(set(hook_ids)):
        raise ProfileError("hook ids must be unique within a profile")

    return Profile(
        id=profile_id,
        name=name,
        engine=engine,
        arch=arch,
        module=module,
        executable_names=executable_names,
        known_sha256=known_sha256,
        hooks=hooks,
        directory=directory,
        toml_sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


def _profiles_in(rank: Path) -> Iterable[Profile]:
    root = _validated_directory(
        rank,
        name="profile search root",
        allow_missing=True,
    )
    if not root.exists():
        return ()
    try:
        children = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        raise ProfileError(f"cannot enumerate profile search root {root}: {exc}") from exc

    profiles: list[Profile] = []
    for child in children:
        if child.is_symlink():
            raise ProfileError(
                f"profile search root must not contain symbolic links: {child}"
            )
        if child.is_dir() and (child / "profile.toml").is_file():
            profiles.append(load_profile(child))
    return tuple(profiles)


def executable_sha256(executable_path: str | Path) -> str:
    """Hash the executable bytes used by the identity gate."""
    path = Path(executable_path)
    digest = hashlib.sha256()
    try:
        if not path.is_file():
            raise OSError("not a regular file")
        with path.open("rb") as executable:
            for chunk in iter(lambda: executable.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise ProfileError(f"cannot hash executable {path}: {exc}") from exc
    return digest.hexdigest()


def select_profile(
    ranks: Iterable[str | Path],
    *,
    arch: Arch,
    executable_name: str | None = None,
    sha256: str | None = None,
    executable_path: str | Path | None = None,
) -> Profile:
    """Select exactly one identity match from the first matching search rank."""
    if arch not in ("ia32", "x64"):
        raise ProfileError("target arch must be 'ia32' or 'x64'")
    if executable_path is not None:
        if executable_name is not None or sha256 is not None:
            raise ProfileError(
                "executable_path cannot be combined with executable_name or sha256"
            )
        path = Path(executable_path)
        executable_name = path.name
        sha256 = executable_sha256(path)
    if executable_name is None or not executable_name:
        raise ProfileError("executable_name or executable_path is required")

    normalized_hash = sha256.lower() if sha256 is not None else None
    if normalized_hash is not None and not _SHA256_RE.fullmatch(normalized_hash):
        raise ProfileError("target sha256 must be 64 hexadecimal characters")

    for rank_index, rank_value in enumerate(ranks):
        matches = []
        for profile in _profiles_in(Path(rank_value)):
            names_match = any(
                name.casefold() == executable_name.casefold()
                for name in profile.executable_names
            )
            identity_matches = (
                normalized_hash in profile.known_sha256
                if profile.known_sha256
                else normalized_hash is None
            )
            if names_match and profile.arch == arch and identity_matches:
                matches.append(profile)
        if len(matches) > 1:
            ids = ", ".join(profile.id for profile in matches)
            raise ProfileError(f"multiple profiles match in rank {rank_index}: {ids}")
        if matches:
            return replace(matches[0], rank=rank_index)

    raise ProfileError(
        f"no profile matches executable={executable_name!r}, arch={arch!r}, sha256={normalized_hash!r}"
    )
