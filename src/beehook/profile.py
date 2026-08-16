"""Validated profile loading and fail-closed target selection."""

from __future__ import annotations

import codecs
import hashlib
import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Literal

from . import SCHEMA_MAX
from .hookspec import Assembly, HookSpec, HookSpecError, validate_hookspec

Arch = Literal["ia32", "x64"]
_ID_RE = re.compile(r"^[a-z0-9._-]+$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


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


def _mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProfileError(f"{name} must be a table")
    return value


def _nonempty_str(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ProfileError(f"{name} must be a non-empty string")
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


def _resource(profile_dir: Path, resource: str, name: str) -> Path:
    candidate = Path(resource)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ProfileError(f"{name} must name a file inside the profile directory")
    try:
        root = profile_dir.resolve(strict=True)
        resolved = (profile_dir / candidate).resolve(strict=True)
    except OSError as exc:
        raise ProfileError(f"{name} resource does not exist: {resource}") from exc
    if not resolved.is_relative_to(root):
        raise ProfileError(f"{name} must name a file inside the profile directory")
    if not resolved.is_file():
        raise ProfileError(f"{name} resource does not exist: {resource}")
    return resolved


def _validate_encoding(profile_dir: Path, encoding: str) -> None:
    if encoding.startswith("decoder:"):
        _resource(profile_dir, encoding.removeprefix("decoder:"), "decoder")
        return
    if encoding.startswith("table:"):
        table_and_fallback = encoding.removeprefix("table:").split("|", 1)
        _resource(profile_dir, table_and_fallback[0], "table")
        if len(table_and_fallback) == 2:
            _validate_encoding(profile_dir, table_and_fallback[1])
        return
    try:
        codecs.lookup(encoding)
    except LookupError as exc:
        raise ProfileError(f"unknown encoding {encoding!r}") from exc


def _parse_rva(value: object) -> int:
    if isinstance(value, bool):
        raise ProfileError("resolve.rva must be an integer or 0x-prefixed string")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"0x[0-9a-fA-F]+", value):
        return int(value, 16)
    raise ProfileError("resolve.rva must be an integer or 0x-prefixed string")


def _load_hook(
    raw: object,
    defaults: dict[str, Any],
    profile_dir: Path,
    *,
    has_hash_pin: bool,
) -> HookSpec | None:
    hook = _mapping(raw, "hook")
    enabled = _bool(hook.get("enabled", True), "hook.enabled")
    if not enabled:
        return None

    resolve = _mapping(hook.get("resolve"), "hook.resolve")
    mode = _nonempty_str(resolve.get("mode"), "hook.resolve.mode")
    module = _nonempty_str(resolve.get("module"), "hook.resolve.module")
    rva = _parse_rva(resolve["rva"]) if "rva" in resolve else None

    length = _mapping(hook.get("length", {}), "hook.length")
    filter_data = _mapping(hook.get("filter", {}), "hook.filter")
    assembly_data = _mapping(hook.get("assembly", {}), "hook.assembly")
    call_sites = _mapping(hook.get("call_sites", {}), "hook.call_sites")

    encoding = _nonempty_str(hook.get("encoding", defaults.get("encoding", "cp932")), "hook.encoding")
    _validate_encoding(profile_dir, encoding)

    assembly = Assembly(
        mode=assembly_data.get("mode", "passthrough"),
        idle_ms=_int(assembly_data.get("idle_ms", 200), "hook.assembly.idle_ms"),
        separator=assembly_data.get("separator", "\n"),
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
            pattern=resolve.get("pattern"),
            entry_delta=_int(resolve.get("entry_delta", 0), "hook.resolve.entry_delta"),
            rva=rva,
            has_hash_pin=has_hash_pin,
            export=resolve.get("export"),
            export_offset=_int(resolve.get("offset", 0), "hook.resolve.offset"),
            data_offset=_int(hook.get("data_offset", 0), "hook.data_offset"),
            deref=tuple(_int(item, "hook.deref element") for item in hook.get("deref", [])),
            padding=_int(hook.get("padding", 0), "hook.padding"),
            length_mode=length.get("mode", "strlen"),
            length_arg_offset=length.get("offset"),
            fixed_bytes=length.get("bytes"),
            null_terminators=_int(hook.get("null_terminators", 1), "hook.null_terminators"),
            max_bytes=_int(hook.get("max_bytes", defaults.get("max_bytes", 4096)), "hook.max_bytes"),
            encoding=encoding,
            single_char=length.get("mode") == "single_char",
            big_endian=_bool(hook.get("big_endian", False), "hook.big_endian"),
            hex_dump=_bool(hook.get("hex_dump", False), "hook.hex_dump"),
            no_context=_bool(hook.get("no_context", False), "hook.no_context"),
            call_site_policy=call_sites.get("policy", "any"),
            call_sites=_string_tuple(call_sites.get("list", []), "hook.call_sites.list"),
            filter_mode_arg=_int(filter_data.get("mode_arg", -1), "hook.filter.mode_arg"),
            filter_accepted=tuple(
                _int(item, "hook.filter.accepted element")
                for item in filter_data.get("accepted", [])
            ),
            min_chars=_int(filter_data.get("min_chars", 1), "hook.filter.min_chars"),
            assembly=assembly,
        )
        validate_hookspec(spec)
    except (HookSpecError, TypeError) as exc:
        raise ProfileError(str(exc)) from exc
    return spec


def load_profile(profile_dir: str | Path) -> Profile:
    """Load and validate one profile directory without resolving target memory."""
    directory = Path(profile_dir)
    manifest = directory / "profile.toml"
    try:
        raw_bytes = manifest.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ProfileError(f"cannot load {manifest}: {exc}") from exc

    schema = _int(data.get("schema"), "schema")
    if not 1 <= schema <= SCHEMA_MAX:
        raise ProfileError(f"profile schema {schema} is unsupported; build maximum is {SCHEMA_MAX}")
    profile_id = _nonempty_str(data.get("id"), "id")
    if not _ID_RE.fullmatch(profile_id):
        raise ProfileError("id must match [a-z0-9._-]+")
    if profile_id != directory.name:
        raise ProfileError(f"profile id {profile_id!r} must equal directory name {directory.name!r}")

    engine = _nonempty_str(data.get("engine"), "engine")
    meta = _mapping(data.get("meta"), "meta")
    name = _nonempty_str(meta.get("name"), "meta.name")
    target = _mapping(data.get("target"), "target")
    arch = target.get("arch")
    if arch not in ("ia32", "x64"):
        raise ProfileError("target.arch must be 'ia32' or 'x64'")
    module = _nonempty_str(target.get("module"), "target.module")
    executable_names = _string_tuple(
        target.get("executable_names"), "target.executable_names", nonempty=True
    )
    known_sha256 = tuple(
        value.lower()
        for value in _string_tuple(target.get("known_sha256", []), "target.known_sha256")
    )
    if any(not _SHA256_RE.fullmatch(value) for value in known_sha256):
        raise ProfileError("target.known_sha256 entries must be 64 hexadecimal characters")

    defaults = _mapping(data.get("defaults", {}), "defaults")
    raw_hooks = data.get("hook")
    if not isinstance(raw_hooks, list) or not raw_hooks:
        raise ProfileError("hook must be a non-empty array of tables")
    hooks = tuple(
        spec
        for raw in raw_hooks
        if (spec := _load_hook(raw, defaults, directory, has_hash_pin=bool(known_sha256)))
        is not None
    )
    hook_ids = [hook.hook_id for hook in hooks]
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
        directory=directory.resolve(),
        toml_sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


def _profiles_in(rank: Path) -> Iterable[Profile]:
    if not rank.is_dir():
        return ()
    return (
        load_profile(child)
        for child in sorted(rank.iterdir(), key=lambda path: path.name)
        if child.is_dir() and (child / "profile.toml").is_file()
    )


def select_profile(
    ranks: Iterable[str | Path],
    *,
    executable_name: str,
    arch: Arch,
    sha256: str | None,
) -> Profile:
    """Select exactly one identity match from the first matching search rank."""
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
