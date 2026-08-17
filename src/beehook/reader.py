"""Bounded external-memory polling for hash-selected MAGES profiles.

The reader is platform-neutral: Windows supplies a ``ProcessMemory`` implementation
and Linux tests supply the same narrow interface. All target addresses remain
module-relative until the platform boundary.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .decode import (
    DecodeContext,
    ProfileDecoder,
    Tables,
    load_charset_tables,
    load_profile_decoder,
    validate_decoded,
)
from .diagnostics import DiagnosticCode, DiagnosticSink
from .geometry import GeometryError, SourceSpace
from .model import Diagnostic, GlyphMeasurement
from .platform.base import Clock, PlatformError, WindowMetrics
from .profile import select_profile

MAX_GLYPHS = 2000
MAX_CODES = MAX_GLYPHS
MAX_GLYPH_DIMENSION = 4096
MAX_COORDINATE_MAGNITUDE = 32_768
MAX_RENDER_SCALE = 16.0

_MAGES_PROFILE_ID = "mages-steins-gate-steam"
_MAGES_LAYOUT_RVAS = {
    "count_rva": 0x12F51B4,
    "codes_rva": 0x12F51B8,
    "metrics_rva": 0x12F8098,
    "positions_rva": 0x12FFD98,
    "scale_x_rva": 0x121DC28,
    "scale_y_rva": 0x121DC2C,
}


@dataclass(frozen=True, slots=True)
class ArrayLayout:
    module: str
    count_rva: int
    codes_rva: int
    metrics_rva: int
    positions_rva: int
    scale_x_rva: int
    scale_y_rva: int
    capacity: int = MAX_CODES
    metric_stride: int = 16
    position_stride: int = 8

    def __post_init__(self) -> None:
        if not self.module:
            raise ValueError("module must be non-empty")
        rvas = (
            self.count_rva,
            self.codes_rva,
            self.metrics_rva,
            self.positions_rva,
            self.scale_x_rva,
            self.scale_y_rva,
        )
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in rvas):
            raise ValueError("array RVAs must be non-negative integers")
        if not 1 <= self.capacity <= MAX_CODES:
            raise ValueError(f"capacity must be between 1 and {MAX_CODES}")
        if self.metric_stride < 16 or self.position_stride < 8:
            raise ValueError("array strides are too small")


@dataclass(frozen=True, slots=True)
class CoordinateSpace:
    kind: str
    client_width: int
    client_height: int
    scale_x: float
    scale_y: float


@dataclass(frozen=True, slots=True)
class ReaderEvent:
    sentence: str
    glyphs: tuple[GlyphMeasurement, ...]
    coordinate_space: CoordinateSpace | None
    captured_at_ms: float
    hook_id: str
    encoding: str
    diagnostics: tuple[Diagnostic, ...] = field(default_factory=tuple)


class PollingReader:
    """Take consistency-checked snapshots of the MAGES parallel glyph arrays."""

    def __init__(
        self,
        *,
        memory: Any,
        window: WindowMetrics,
        decoder: ProfileDecoder,
        tables: Tables,
        layout: ArrayLayout,
        clock: Clock,
        hook_id: str,
        encoding: str,
        max_retries: int = 3,
        diagnostic_sink: DiagnosticSink | None = None,
        owns_memory: bool = False,
    ) -> None:
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 1:
            raise ValueError("max_retries must be a positive integer")
        if not hook_id or not encoding:
            raise ValueError("hook_id and encoding must be non-empty")
        if not isinstance(owns_memory, bool):
            raise TypeError("owns_memory must be a boolean")
        self._memory = memory
        self._window = window
        self._decoder = decoder
        self._tables = tables
        self._layout = layout
        self._clock = clock
        self._hook_id = hook_id
        self._encoding = encoding
        self._max_retries = max_retries
        self._diagnostic_sink = (
            diagnostic_sink if diagnostic_sink is not None else DiagnosticSink()
        )
        self._owns_memory = owns_memory
        self._memory_closed = False
        self._open = True

    @property
    def diagnostics(self) -> tuple[Diagnostic, ...]:
        return self._diagnostic_sink.emitted()

    def open(self) -> None:
        if self._memory_closed:
            raise RuntimeError("owned process-memory resource is closed and cannot reopen")
        self._open = True

    def close(self) -> None:
        self._open = False
        if not self._owns_memory or self._memory_closed:
            return
        self._memory_closed = True
        close = getattr(self._memory, "close", None)
        if callable(close):
            close()

    def snapshot(self) -> ReaderEvent | None:
        if not self._open:
            raise RuntimeError("polling reader is closed")

        for _attempt in range(self._max_retries):
            first_count = self._read_u32(self._layout.count_rva)
            if first_count > min(self._layout.capacity, MAX_GLYPHS):
                self._diagnostic_sink.report_failure(
                    DiagnosticCode.BOUNDS,
                    hook_id=self._hook_id,
                )
                return None
            count = first_count
            try:
                first_arrays = self._read_arrays(count)
            except PlatformError:
                # A writer may increase count before all parallel arrays are
                # visible. Treat a changed count as a torn pass; a stable count
                # with an unreadable region remains a hard mapping failure.
                if self._read_u32(self._layout.count_rva) != first_count:
                    continue
                raise
            middle_count = self._read_u32(self._layout.count_rva)
            if first_count != middle_count:
                continue
            second_arrays = self._read_arrays(count)
            final_count = self._read_u32(self._layout.count_rva)
            if first_count == final_count and first_arrays == second_arrays:
                codes_raw, metrics_raw, positions_raw, scale_x_raw, scale_y_raw = second_arrays
                return self._build_event(
                    count=count,
                    codes_raw=codes_raw,
                    metrics_raw=metrics_raw,
                    positions_raw=positions_raw,
                    scale_x=struct.unpack("<f", scale_x_raw)[0],
                    scale_y=struct.unpack("<f", scale_y_raw)[0],
                )

        raise PlatformError(
            f"could not obtain a consistent snapshot after {self._max_retries} retries"
        )

    def _read_arrays(self, count: int) -> tuple[bytes, bytes, bytes, bytes, bytes]:
        return (
            self._read(self._layout.codes_rva, count * 2),
            self._read(self._layout.metrics_rva, count * self._layout.metric_stride),
            self._read(self._layout.positions_rva, count * self._layout.position_stride),
            self._read(self._layout.scale_x_rva, 4),
            self._read(self._layout.scale_y_rva, 4),
        )

    def _build_event(
        self,
        *,
        count: int,
        codes_raw: bytes,
        metrics_raw: bytes,
        positions_raw: bytes,
        scale_x: float,
        scale_y: float,
    ) -> ReaderEvent | None:
        try:
            decoded = validate_decoded(
                self._decoder.decode(
                    codes_raw,
                    self._tables,
                    DecodeContext(hook_id=self._hook_id, encoding=self._encoding),
                ),
                decoder_name=getattr(self._decoder, "name", "reader decoder"),
            )
        except Exception:
            self._diagnostic_sink.report_failure(
                DiagnosticCode.DECODE, hook_id=self._hook_id
            )
            return None
        diagnostics = list(decoded.warnings)

        try:
            self._validate_scale(scale_x, "x")
            self._validate_scale(scale_y, "y")
            module = self._memory.module(self._layout.module)
            rect = self._window.client_rect(pid=module_pid(self._memory, module))
            if rect.width <= 0 or rect.height <= 0:
                raise PlatformError("client rect must be positive")
            SourceSpace.from_client(
                client_width=rect.width,
                client_height=rect.height,
                scale_x=scale_x,
                scale_y=scale_y,
            )
            space = CoordinateSpace(
                kind="scaled-window-client",
                client_width=rect.width,
                client_height=rect.height,
                scale_x=scale_x,
                scale_y=scale_y,
            )
            measurements = self._merge_measurements(
                decoded.glyph_text, metrics_raw, positions_raw, count
            )
        except (GeometryError, PlatformError) as exc:
            diagnostics.append(
                Diagnostic(
                    "warn",
                    "geometry-unavailable",
                    f"decoded text retained without geometry: {exc}",
                    self._hook_id,
                )
            )
            space = None
            measurements = ()

        return ReaderEvent(
            sentence=decoded.text,
            glyphs=measurements,
            coordinate_space=space,
            captured_at_ms=self._clock.now_ms(),
            hook_id=self._hook_id,
            encoding=self._encoding,
            diagnostics=tuple(diagnostics),
        )

    def _merge_measurements(
        self,
        glyph_text: tuple[GlyphMeasurement, ...],
        metrics_raw: bytes,
        positions_raw: bytes,
        count: int,
    ) -> tuple[GlyphMeasurement, ...]:
        result: list[GlyphMeasurement] = []
        for glyph in glyph_text:
            index = glyph.engine_index
            if not 0 <= index < count:
                raise PlatformError(
                    f"glyph engine index {index!r} is outside the snapshot"
                )
            metric_offset = index * self._layout.metric_stride
            position_offset = index * self._layout.position_stride
            _ink, _field, width, height = struct.unpack_from("<4i", metrics_raw, metric_offset)
            x, y = struct.unpack_from("<2i", positions_raw, position_offset)
            if not (
                1 <= width <= MAX_GLYPH_DIMENSION
                and 1 <= height <= MAX_GLYPH_DIMENSION
                and -MAX_COORDINATE_MAGNITUDE <= x <= MAX_COORDINATE_MAGNITUDE
                and -MAX_COORDINATE_MAGNITUDE <= y <= MAX_COORDINATE_MAGNITUDE
                and -MAX_COORDINATE_MAGNITUDE
                <= x + width
                <= MAX_COORDINATE_MAGNITUDE
                and -MAX_COORDINATE_MAGNITUDE
                <= y + height
                <= MAX_COORDINATE_MAGNITUDE
            ):
                raise PlatformError(
                    f"glyph measurement at engine index {index} is outside validated bounds"
                )
            result.append(
                GlyphMeasurement(
                    engine_index=index,
                    x=x,
                    y=y,
                    width=width,
                    height=height,
                    text=glyph.text,
                )
            )
        return tuple(result)

    def _read_u32(self, rva: int) -> int:
        return struct.unpack("<I", self._read(rva, 4))[0]

    def _read(self, rva: int, size: int) -> bytes:
        if size == 0:
            return b""
        module = self._memory.module(self._layout.module)
        if rva > module.size or size > module.size - rva:
            raise PlatformError(
                f"range rva=0x{rva:x} size={size} is outside module {module.name!r}"
            )

        if hasattr(self._memory, "is_readable_rva") and hasattr(self._memory, "read_rva"):
            if not self._memory.is_readable_rva(self._layout.module, rva, size):
                raise PlatformError(
                    f"range rva=0x{rva:x} size={size} is not committed/readable"
                )
            data = self._memory.read_rva(self._layout.module, rva, size)
        else:
            address = module.base + rva
            if not self._memory.is_readable(address, size):
                raise PlatformError(
                    f"range rva=0x{rva:x} size={size} is not committed/readable"
                )
            data = self._memory.read(address, size)
        if len(data) != size:
            raise PlatformError(f"short process-memory read: expected {size}, got {len(data)}")
        return data

    @staticmethod
    def _validate_scale(value: float, axis: str) -> None:
        if not math.isfinite(value) or value <= 0 or value > MAX_RENDER_SCALE:
            raise PlatformError(
                f"invalid {axis} render scale {value!r}; expected 0 < scale <= {MAX_RENDER_SCALE:g}"
            )


def create_mages_reader(
    *,
    profile_roots: tuple[str | Path, ...],
    pid: int | None = None,
    name: str | None = None,
    identity: Any | None = None,
    memory_factory: Any | None = None,
    window: WindowMetrics | None = None,
    clock: Clock | None = None,
) -> PollingReader:
    """Build the hash-gated Windows MAGES reader without opening memory early."""
    from .clock import MonotonicClock
    from .platform.windows import (
        WindowsExecutableIdentity,
        WindowsProcessMemory,
        WindowsWindowMetrics,
    )

    identity_service = identity or WindowsExecutableIdentity()
    candidate = identity_service.resolve(pid=pid, name=name)
    factory = memory_factory or (lambda target_pid: WindowsProcessMemory(pid=target_pid))
    memory = factory(candidate.pid)
    try:
        attached = memory.target_info()
        profile = select_profile(
            profile_roots,
            arch=attached.arch,
            executable_name=attached.executable_name,
            sha256=attached.sha256,
        )
        if profile.id != _MAGES_PROFILE_ID:
            raise PlatformError(
                f"profile {profile.id!r} is not supported by the MAGES array reader"
            )
        hook = next(
            (item for item in profile.hooks if item.hook_id == "dialogue"),
            None,
        )
        if hook is None or not hook.encoding.startswith("decoder:"):
            raise PlatformError("MAGES profile lacks its dialogue decoder hook")

        decoder_file = hook.encoding.removeprefix("decoder:")
        decoder = load_profile_decoder(profile.directory, decoder_file)
        tables = load_charset_tables(profile.directory, overrides=None)
        return PollingReader(
            memory=memory,
            window=window or WindowsWindowMetrics(),
            decoder=decoder,
            tables=tables,
            layout=ArrayLayout(module=profile.module, **_MAGES_LAYOUT_RVAS),
            clock=clock or MonotonicClock(),
            hook_id=hook.hook_id,
            encoding=hook.encoding,
            owns_memory=True,
        )
    except Exception:
        close = getattr(memory, "close", None)
        if callable(close):
            close()
        raise


def module_pid(memory: Any, module: Any) -> int:
    """Return the target pid without expanding the ProcessMemory protocol surface."""
    pid = getattr(memory, "pid", getattr(memory, "_pid", None))
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise PlatformError(f"target pid is unavailable for module {module.name!r}")
    return pid
