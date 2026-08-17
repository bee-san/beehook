"""Deterministic, platform-neutral target fixtures.

The synthetic target implements the narrow platform protocols without importing any
Windows API. Tests and package-internal scenario runners use module-relative methods;
the absolute-address protocol methods exist only as the adapter seam expected by the
real acquisition layer.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

from .assemble import LineAssembler
from .bounds import BoundsError, clamp_int, format_module_rva
from .clock import FakeClock
from .decode import load_charset_tables, load_profile_decoder
from .diagnostics import DiagnosticCode, failure_diagnostic
from .geometry import GeometryError, NativeTextGeometry, SourceSpace, native_geometry
from .model import CapturedEvent, Decoded, DecodedLine, Diagnostic, StreamId
from .platform import Arch, ClientRect, ModuleInfo, PlatformError, TargetInfo
from .profile import ProfileError, select_profile
from .reader import ArrayLayout, PollingReader

_SYNTHETIC_BASE = 0x1000_0000
_MAX_MODULE_SIZE = 0xFFFF_FFFF
_MAX_PID = 0x7FFF_FFFF
_SYNTHETIC_MODULE_SIZE = 0x120
_SYNTHETIC_COUNT_RVA = 0x40
_SYNTHETIC_CODES_RVA = 0x44
_SYNTHETIC_METRICS_RVA = 0x60
_SYNTHETIC_POSITIONS_RVA = 0xD0
_SYNTHETIC_SCALE_X_RVA = 0x110
_SYNTHETIC_SCALE_Y_RVA = 0x114
_SYNTHETIC_CODES = (0x8001, 0x68, 0x65, 0x8000, 0x6C, 0x6C, 0x6F)
_SYNTHETIC_METRICS = (
    (0, 0, 0, 0),
    (0, 0, 17, 24),
    (0, 0, 13, 24),
    (0, 0, 0, 0),
    (0, 0, 19, 24),
    (0, 0, 11, 24),
    (0, 0, 23, 24),
)
_SYNTHETIC_POSITIONS = (
    (0, 0),
    (101, 200),
    (121, 201),
    (0, 0),
    (139, 199),
    (161, 200),
    (176, 202),
)
_SCENARIO_NAMES = frozenset(
    {"successful_read", "partial_read", "invalid_range", "target_change"}
)


class _SyntheticWindowMetrics:
    def client_rect(self, *, pid: int) -> ClientRect:
        if pid != 4242:
            raise PlatformError("synthetic window belongs to a different process")
        return ClientRect(1920, 1080)


@dataclass(frozen=True, slots=True)
class _PartialRead:
    returned_size: int


class SyntheticTarget:
    """Bounded fake memory plus executable identity for Linux-runnable tests."""

    def __init__(
        self,
        *,
        module_name: str,
        module_bytes: bytes,
        executable_bytes: bytes,
        pid: int = 4242,
        arch: Arch = "x64",
    ) -> None:
        self._module_name = _module_name(module_name)
        self._module_bytes = _bytes(module_bytes, name="module_bytes")
        self._executable_bytes = _bytes(executable_bytes, name="executable_bytes")
        self._pid = _pid(pid)
        self._arch: Arch = _arch(arch)
        self._partial_reads: dict[tuple[str, int, int], _PartialRead] = {}

    def module(self, name: str) -> ModuleInfo:
        if not isinstance(name, str) or name.casefold() != self._module_name.casefold():
            raise PlatformError("synthetic module is unavailable")
        return ModuleInfo(
            self._module_name,
            _SYNTHETIC_BASE,
            len(self._module_bytes),
            self._arch,
        )

    def is_readable_rva(self, module: str, rva: object, size: object) -> bool:
        """Return whether a module-relative half-open range is in the fake module."""
        try:
            checked_rva, checked_size = self._range(module, rva, size)
        except PlatformError:
            return False
        return checked_rva + checked_size <= len(self._module_bytes)

    def read_rva(self, module: str, rva: object, size: object) -> bytes:
        """Read exactly one validated module-relative range or raise ``PlatformError``."""
        checked_rva, checked_size = self._range(module, rva, size)
        if checked_rva + checked_size > len(self._module_bytes):
            raise PlatformError("requested range is outside synthetic module")
        partial = self._partial_reads.get((self._module_name, checked_rva, checked_size))
        if partial is not None:
            site = format_module_rva(self._module_name, checked_rva)
            raise PlatformError(
                f"partial read at {site}: expected {checked_size} bytes, "
                f"received {partial.returned_size}"
            )
        return self._module_bytes[checked_rva : checked_rva + checked_size]

    def is_readable(self, address: int, size: int) -> bool:
        try:
            rva = self._absolute_rva(address)
        except PlatformError:
            return False
        return self.is_readable_rva(self._module_name, rva, size)

    def read(self, address: int, size: int) -> bytes:
        return self.read_rva(self._module_name, self._absolute_rva(address), size)

    def resolve(self, *, pid: int | None = None, name: str | None = None) -> TargetInfo:
        """Resolve exactly one synthetic selector and hash controllable executable bytes."""
        if (pid is None) == (name is None):
            raise PlatformError("synthetic identity requires exactly one of pid or name")
        if pid is not None and (isinstance(pid, bool) or pid != self._pid):
            raise PlatformError("synthetic target does not match requested pid")
        if name is not None and (
            not isinstance(name, str) or name.casefold() != self._module_name.casefold()
        ):
            raise PlatformError("synthetic target does not match requested name")
        return TargetInfo(
            pid=self._pid,
            executable_path=f"synthetic://{self._module_name}",
            executable_name=self._module_name,
            arch=self._arch,
            sha256=hashlib.sha256(self._executable_bytes).hexdigest(),
        )

    def partial_read_at(
        self,
        module: str,
        rva: object,
        *,
        requested_size: object,
        returned_size: object,
    ) -> None:
        """Make one exact valid range fail as a short platform read."""
        checked_rva, checked_size = self._range(module, rva, requested_size)
        if checked_rva + checked_size > len(self._module_bytes):
            raise PlatformError("requested range is outside synthetic module")
        try:
            returned = clamp_int(
                returned_size,
                0,
                checked_size - 1,
                name="returned_size",
            )
        except BoundsError as exc:
            raise PlatformError("partial read size must be shorter than requested size") from exc
        self._partial_reads[(self._module_name, checked_rva, checked_size)] = _PartialRead(returned)

    def change(
        self,
        *,
        module_bytes: bytes,
        executable_bytes: bytes,
        pid: int | None = None,
    ) -> None:
        """Atomically replace target contents/identity and clear injected read faults."""
        new_module = _bytes(module_bytes, name="module_bytes")
        new_executable = _bytes(executable_bytes, name="executable_bytes")
        new_pid = self._pid if pid is None else _pid(pid)
        self._module_bytes = new_module
        self._executable_bytes = new_executable
        self._pid = new_pid
        self._partial_reads.clear()

    def _range(self, module: str, rva: object, size: object) -> tuple[int, int]:
        if not isinstance(module, str) or module.casefold() != self._module_name.casefold():
            raise PlatformError("requested range is outside synthetic module")
        try:
            checked_rva = clamp_int(rva, 0, _MAX_MODULE_SIZE, name="rva")
            checked_size = clamp_int(size, 0, _MAX_MODULE_SIZE, name="size")
        except BoundsError as exc:
            raise PlatformError("requested range is outside synthetic module") from exc
        return checked_rva, checked_size

    def _absolute_rva(self, address: object) -> int:
        try:
            checked = clamp_int(
                address,
                _SYNTHETIC_BASE,
                _SYNTHETIC_BASE + len(self._module_bytes),
                name="address",
            )
        except BoundsError as exc:
            raise PlatformError("requested range is outside synthetic module") from exc
        return checked - _SYNTHETIC_BASE


def _module_name(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("module_name must be a string")
    try:
        format_module_rva(value, 0)
    except BoundsError as exc:
        raise ValueError("module_name must be a portable module name") from exc
    return value


def _bytes(value: object, *, name: str) -> bytes:
    if not isinstance(value, bytes):
        raise TypeError(f"{name} must be bytes")
    if len(value) > _MAX_MODULE_SIZE:
        raise ValueError(f"{name} is too large")
    return value


def _pid(value: object) -> int:
    try:
        return clamp_int(value, 1, _MAX_PID, name="pid")
    except BoundsError as exc:
        raise ValueError("pid must be a positive bounded integer") from exc


def _arch(value: object) -> Arch:
    if value not in ("ia32", "x64"):
        raise ValueError("arch must be 'ia32' or 'x64'")
    return value  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class SyntheticScenario:
    """One bounded identity-and-read probe for the package-internal runner."""

    name: str
    target: SyntheticTarget
    module: str
    rva: int
    size: int
    expected_sha256: str


@dataclass(frozen=True, slots=True)
class SyntheticScenarioResult:
    """Sanitized scenario outcome; target bytes and live addresses are omitted."""

    name: str
    success: bool
    observed_size: int
    diagnostics: tuple[Diagnostic, ...]


@dataclass(frozen=True, slots=True)
class SyntheticWorkflowResult:
    """Sanitized result from the complete platform-neutral host pipeline."""

    scenario: str
    success: bool
    line: DecodedLine | None
    diagnostics: tuple[Diagnostic, ...]
    geometry: NativeTextGeometry | None = None


def run_synthetic_scenario(scenario: object) -> SyntheticScenarioResult:
    """Run one deterministic identity gate and module-relative memory read."""
    if not _valid_scenario(scenario):
        return _failed_result(_scenario_name(scenario), DiagnosticCode.CONFIGURATION)
    assert isinstance(scenario, SyntheticScenario)
    try:
        identity = scenario.target.resolve(name=scenario.module)
    except PlatformError:
        return _failed_result(scenario.name, DiagnosticCode.IDENTITY)
    if identity.sha256 != scenario.expected_sha256:
        return _failed_result(scenario.name, DiagnosticCode.IDENTITY)
    if not scenario.target.is_readable_rva(scenario.module, scenario.rva, scenario.size):
        return _failed_result(scenario.name, DiagnosticCode.BOUNDS)
    try:
        payload = scenario.target.read_rva(scenario.module, scenario.rva, scenario.size)
    except PlatformError:
        return _failed_result(scenario.name, DiagnosticCode.PLATFORM_CAPABILITY)
    return SyntheticScenarioResult(scenario.name, True, len(payload), ())


def successful_read_scenario() -> SyntheticScenario:
    target = _scenario_target()
    return _scenario("successful_read", target, rva=0, size=5)


def partial_read_scenario() -> SyntheticScenario:
    target = _scenario_target()
    target.partial_read_at("Game.exe", 0, requested_size=5, returned_size=2)
    return _scenario("partial_read", target, rva=0, size=5)


def invalid_range_scenario() -> SyntheticScenario:
    target = _scenario_target()
    return _scenario(
        "invalid_range",
        target,
        rva=_SYNTHETIC_MODULE_SIZE - 2,
        size=5,
    )


def target_change_scenario() -> SyntheticScenario:
    target = _scenario_target()
    scenario = _scenario("target_change", target, rva=0, size=5)
    target.change(module_bytes=b"changed memory", executable_bytes=b"changed executable")
    return scenario


def standard_scenarios() -> tuple[SyntheticScenario, ...]:
    """Return fresh standard probes in stable display order for a future CLI doctor."""
    return (
        successful_read_scenario(),
        partial_read_scenario(),
        invalid_range_scenario(),
        target_change_scenario(),
    )


def run_synthetic_workflow(name: str = "successful_read") -> SyntheticWorkflowResult:
    """Exercise identity, profile selection, array reading, decode, and assembly."""
    factories = {
        "successful_read": successful_read_scenario,
        "partial_read": partial_read_scenario,
        "invalid_range": invalid_range_scenario,
        "target_change": target_change_scenario,
    }
    factory = factories.get(name)
    if factory is None:
        return SyntheticWorkflowResult(
            "invalid_scenario",
            False,
            None,
            (failure_diagnostic(DiagnosticCode.CONFIGURATION),),
        )

    scenario = factory()
    try:
        identity = scenario.target.resolve(name=scenario.module)
        with TemporaryDirectory(
            prefix="beehook-synthetic-",
            dir=Path(gettempdir()).resolve(),
        ) as temporary:
            rank = Path(temporary)
            _write_synthetic_profile(rank, scenario.expected_sha256)
            profile = select_profile(
                (rank,),
                arch=identity.arch,
                executable_name=identity.executable_name,
                sha256=identity.sha256,
            )
            hook = profile.hooks[0]
            decoder = load_profile_decoder(
                profile.directory,
                hook.encoding.removeprefix("decoder:"),
            )
            tables = load_charset_tables(
                profile.directory,
                overrides=None,
                compounds=None,
            )
    except (OSError, PlatformError, ProfileError):
        return _workflow_failure(name, DiagnosticCode.IDENTITY)

    probe = run_synthetic_scenario(scenario)
    if not probe.success:
        return SyntheticWorkflowResult(name, False, None, probe.diagnostics)

    clock = FakeClock()
    try:
        reader = PollingReader(
            memory=scenario.target,
            window=_SyntheticWindowMetrics(),
            decoder=decoder,
            tables=tables,
            layout=ArrayLayout(
                module=scenario.module,
                count_rva=_SYNTHETIC_COUNT_RVA,
                codes_rva=_SYNTHETIC_CODES_RVA,
                metrics_rva=_SYNTHETIC_METRICS_RVA,
                positions_rva=_SYNTHETIC_POSITIONS_RVA,
                scale_x_rva=_SYNTHETIC_SCALE_X_RVA,
                scale_y_rva=_SYNTHETIC_SCALE_Y_RVA,
            ),
            clock=clock,
            hook_id=hook.hook_id,
            encoding=hook.encoding,
            owns_memory=False,
        )
        reader_event = reader.snapshot()
    except (PlatformError, TypeError, ValueError):
        return _workflow_failure(name, DiagnosticCode.DECODE)
    if reader_event is None:
        return _workflow_failure(name, DiagnosticCode.DECODE)

    try:
        event = CapturedEvent(
            StreamId(hook.hook_id, f"{scenario.module}+0x20"),
            reader_event.sentence.encode("utf-8") or b"\0",
            reader_event.encoding,
            reader_event.captured_at_ms,
        )
        decoded = Decoded(
            reader_event.sentence,
            warnings=reader_event.diagnostics,
        )
        lines = LineAssembler(clock).push(event, decoded, hook.assembly)
    except (TypeError, ValueError):
        return _workflow_failure(name, DiagnosticCode.ASSEMBLY)
    if len(lines) != 1:
        return _workflow_failure(name, DiagnosticCode.ASSEMBLY)
    line = lines[0]

    geometry: NativeTextGeometry | None = None
    coordinate_space = reader_event.coordinate_space
    if reader_event.glyphs and coordinate_space is not None:
        try:
            space = SourceSpace.from_client(
                client_width=coordinate_space.client_width,
                client_height=coordinate_space.client_height,
                scale_x=coordinate_space.scale_x,
                scale_y=coordinate_space.scale_y,
            )
            geometry = native_geometry(
                sentence=line.text,
                glyphs=reader_event.glyphs,
                space=space,
                integration_id="synthetic-cli",
            )
        except GeometryError:
            geometry = None

    return SyntheticWorkflowResult(
        name,
        True,
        line,
        reader_event.diagnostics,
        geometry,
    )


def _write_synthetic_profile(rank: Path, executable_hash: str) -> None:
    profile_dir = rank / "synthetic-cli"
    profile_dir.mkdir()
    (profile_dir / "charset.txt").write_text(
        "0065=e\n0068=h\n006c=l\n006f=o\n",
        encoding="utf-8",
    )
    (profile_dir / "decoder.py").write_text(
        "from beehook.model import Decoded, GlyphMeasurement\n"
        "\n"
        "def decode(payload, tables, ctx):\n"
        "    if len(payload) % 2:\n"
        "        raise ValueError('synthetic code array must be uint16')\n"
        "    pieces = []\n"
        "    glyphs = []\n"
        "    for index in range(0, len(payload), 2):\n"
        "        code = int.from_bytes(payload[index:index + 2], 'little')\n"
        "        if code & 0x8000:\n"
        "            continue\n"
        "        text = tables.charset.get(code)\n"
        "        if text is None:\n"
        "            raise ValueError('synthetic glyph is unmapped')\n"
        "        pieces.append(text)\n"
        "        glyphs.append(GlyphMeasurement(index // 2, 0, 0, 0, 0, text))\n"
        "    return Decoded(''.join(pieces), tuple(glyphs))\n",
        encoding="utf-8",
    )
    (profile_dir / "profile.toml").write_text(
        f'''schema = 1
id = "synthetic-cli"
engine = "synthetic"

[meta]
name = "Synthetic CLI Target"

[target]
arch = "ia32"
module = "Game.exe"
executable_names = ["Game.exe"]
known_sha256 = ["{executable_hash}"]

[defaults]
encoding = "decoder:decoder.py"
max_bytes = 14

[[hook]]
id = "dialogue"
resolve = {{ mode = "signature", module = "Game.exe", pattern = "68 65 6c 6c 6f" }}
max_bytes = 14

[hook.length]
mode = "fixed"
bytes = 14

[hook.assembly]
mode = "passthrough"
''',
        encoding="utf-8",
    )


def _workflow_failure(name: str, code: DiagnosticCode) -> SyntheticWorkflowResult:
    return SyntheticWorkflowResult(name, False, None, (failure_diagnostic(code),))


def _synthetic_module_bytes() -> bytes:
    module = bytearray(_SYNTHETIC_MODULE_SIZE)
    module[:11] = b"hello world"
    struct.pack_into("<I", module, _SYNTHETIC_COUNT_RVA, len(_SYNTHETIC_CODES))
    struct.pack_into(
        f"<{len(_SYNTHETIC_CODES)}H",
        module,
        _SYNTHETIC_CODES_RVA,
        *_SYNTHETIC_CODES,
    )
    for index, record in enumerate(_SYNTHETIC_METRICS):
        struct.pack_into(
            "<4i",
            module,
            _SYNTHETIC_METRICS_RVA + index * 16,
            *record,
        )
    for index, position in enumerate(_SYNTHETIC_POSITIONS):
        struct.pack_into(
            "<2i",
            module,
            _SYNTHETIC_POSITIONS_RVA + index * 8,
            *position,
        )
    struct.pack_into("<f", module, _SYNTHETIC_SCALE_X_RVA, 1.5)
    struct.pack_into("<f", module, _SYNTHETIC_SCALE_Y_RVA, 1.5)
    return bytes(module)


def _scenario_target() -> SyntheticTarget:
    return SyntheticTarget(
        module_name="Game.exe",
        module_bytes=_synthetic_module_bytes(),
        executable_bytes=b"synthetic executable",
        pid=4242,
        arch="ia32",
    )


def _scenario(
    name: str,
    target: SyntheticTarget,
    *,
    rva: int,
    size: int,
) -> SyntheticScenario:
    identity = target.resolve(name="Game.exe")
    return SyntheticScenario(name, target, "Game.exe", rva, size, identity.sha256)


def _valid_scenario(scenario: object) -> bool:
    if not isinstance(scenario, SyntheticScenario):
        return False
    if not isinstance(scenario.name, str) or scenario.name not in _SCENARIO_NAMES:
        return False
    if not isinstance(scenario.target, SyntheticTarget):
        return False
    if not isinstance(scenario.module, str) or not scenario.module:
        return False
    if isinstance(scenario.rva, bool) or not isinstance(scenario.rva, int):
        return False
    if isinstance(scenario.size, bool) or not isinstance(scenario.size, int):
        return False
    if not isinstance(scenario.expected_sha256, str):
        return False
    if len(scenario.expected_sha256) != 64:
        return False
    return all(character in "0123456789abcdef" for character in scenario.expected_sha256)


def _scenario_name(scenario: object) -> str:
    if (
        isinstance(scenario, SyntheticScenario)
        and isinstance(scenario.name, str)
        and scenario.name in _SCENARIO_NAMES
    ):
        return scenario.name
    return "invalid_scenario"


def _failed_result(name: str, code: DiagnosticCode) -> SyntheticScenarioResult:
    return SyntheticScenarioResult(name, False, 0, (failure_diagnostic(code),))
