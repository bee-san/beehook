"""beehook — OCRless text hooker for Windows PC visual novels.

This package's platform-neutral core (models, profiles, decoding, line
assembly, diagnostics) runs on any OS. The Windows acquisition path
(reader/Frida) lives behind interfaces under ``beehook.platform`` and is not
imported here, so this module is importable on Linux with no Frida present.
"""

__version__ = "0.1.0"

# Highest profile schema version this build understands. A profile declaring a
# higher schema is refused rather than half-interpreted (plan Part 2).
SCHEMA_MAX = 1
