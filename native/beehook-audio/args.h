// beehook-audio — portable argument parsing, exit codes, and stderr protocol.
//
// This header is the platform-INDEPENDENT half of the helper. It carries the
// frozen host<->helper contract (plan Part 7, D15) so it can be unit-tested and
// compiled on any OS, while the WASAPI/COM capture in main.cpp is guarded behind
// _WIN32 and only builds on Windows runners.
//
// Contract (mirror of src/beehook/audio/capture.py):
//   argv    beehook-audio --pid <n> [--tree] [--rate R] [--channels C] [--probe]
//           --no-tree and --include-render fail closed until implemented.
//   stdout  raw interleaved PCM, s16le, no header, no framing
//   stderr  NDJSON, one object per line; the FIRST is either a successful
//           {"event":"format","rate":R,"channels":C,"bits":16}
//           or a terminal {"event":"fatal","reason":...,"code":...}
//   stdin   control channel: any close/EOF => stop, flush, exit 0
//   exit    0 clean | 2 bad args | 3 target gone | 4 unsupported OS
//           | 5 activation/capture failed | 6 stdout write failed
//
// No third-party libraries, no files, no sockets — just <string> and the CRT.
#ifndef BEEHOOK_AUDIO_ARGS_H
#define BEEHOOK_AUDIO_ARGS_H

#include <cstdint>
#include <cstdio>
#include <string>

namespace beehook {

constexpr std::uint32_t MIN_SAMPLE_RATE = 8000;
constexpr std::uint32_t MAX_SAMPLE_RATE = 192000;
constexpr std::uint32_t MAX_CHANNELS = 8;
constexpr std::uint32_t PROCESS_LOOPBACK_MIN_BUILD = 20348;

// Exit codes are a frozen part of the contract; capture.py maps 2..6 to stable
// AudioUnavailable reason strings, so these numbers must never be reassigned.
enum ExitCode : int {
    EXIT_OK = 0,             // clean stop (stdin EOF)
    EXIT_BAD_ARGS = 2,       // bad arguments
    EXIT_TARGET_GONE = 3,    // target pid does not exist / exited before activation
    EXIT_UNSUPPORTED_OS = 4, // process loopback unsupported on this OS build
    EXIT_ACTIVATION = 5,     // activation or capture failed (HRESULT in the fatal object)
    EXIT_HOST_GONE = 6,      // stdout write failed (host gone)
};

struct Args {
    std::uint32_t pid = 0;      // required
    bool tree = true;           // --tree (default): include process tree
    std::uint32_t rate = 44100; // --rate
    std::uint32_t channels = 2; // --channels
    bool include_render = false;// reserved; parser rejects --include-render
    bool probe = false;         // --probe: capability check only, no capture
    bool have_pid = false;      // whether --pid was supplied
};

// Parse errno-free; returns EXIT_OK on success or EXIT_BAD_ARGS on any malformed
// input. On EXIT_BAD_ARGS the caller emits a fatal NDJSON line and exits 2.
// `err` receives a short machine reason on failure (never a live path/handle).
inline int parse_args(int argc, const char* const argv[], Args& out, std::string& err) {
    auto to_u32 = [](const char* s, std::uint32_t& v) -> bool {
        if (s == nullptr || *s == '\0') return false;
        std::uint64_t acc = 0;
        for (const char* p = s; *p; ++p) {
            if (*p < '0' || *p > '9') return false;
            acc = acc * 10 + static_cast<std::uint64_t>(*p - '0');
            if (acc > 0xFFFFFFFFull) return false; // overflow guard
        }
        v = static_cast<std::uint32_t>(acc);
        return true;
    };

    for (int i = 1; i < argc; ++i) {
        const std::string a = argv[i];
        auto next = [&](std::uint32_t& dst) -> bool {
            if (i + 1 >= argc) { err = "missing_value"; return false; }
            if (!to_u32(argv[++i], dst)) { err = "bad_number"; return false; }
            return true;
        };
        if (a == "--pid") {
            if (!next(out.pid)) return EXIT_BAD_ARGS;
            out.have_pid = true;
        } else if (a == "--rate") {
            if (!next(out.rate)) return EXIT_BAD_ARGS;
        } else if (a == "--channels") {
            if (!next(out.channels)) return EXIT_BAD_ARGS;
        } else if (a == "--tree") {
            out.tree = true;
        } else if (a == "--no-tree") {
            err = "unsupported_no_tree";
            return EXIT_BAD_ARGS;
        } else if (a == "--include-render") {
            err = "unsupported_include_render";
            return EXIT_BAD_ARGS;
        } else if (a == "--probe") {
            out.probe = true;
        } else {
            err = "unknown_flag";
            return EXIT_BAD_ARGS;
        }
    }

    if (!out.probe && !out.have_pid) {
        err = "missing_pid";
        return EXIT_BAD_ARGS;
    }
    if (out.rate == 0 || out.channels == 0) {
        err = "bad_format";
        return EXIT_BAD_ARGS;
    }
    if (out.rate < MIN_SAMPLE_RATE || out.rate > MAX_SAMPLE_RATE) {
        err = "unsupported_rate";
        return EXIT_BAD_ARGS;
    }
    if (out.channels > MAX_CHANNELS) {
        err = "too_many_channels";
        return EXIT_BAD_ARGS;
    }
    return EXIT_OK;
}

inline bool process_loopback_build_supported(
    std::uint32_t major,
    std::uint32_t minor,
    std::uint32_t build) {
    (void)minor;
    return major > 10 || (major == 10 && build >= PROCESS_LOOPBACK_MIN_BUILD);
}

// The FIRST stderr line the host waits for. Exactly this shape (capture.py's
// parse_format_line requires event=="format" and int rate/channels/bits).
inline std::string format_line(std::uint32_t rate, std::uint32_t channels) {
    std::string s = "{\"event\":\"format\",\"rate\":";
    s += std::to_string(rate);
    s += ",\"channels\":";
    s += std::to_string(channels);
    s += ",\"bits\":16}";
    return s;
}

// A diagnostic log line (host tolerates and ignores non-format events).
inline std::string log_line(const std::string& msg) {
    std::string s = "{\"event\":\"log\",\"msg\":\"";
    s += msg; // caller passes a fixed literal; no untrusted interpolation
    s += "\"}";
    return s;
}

// A terminal fatal line carrying a machine reason and an optional HRESULT-like
// code. The host parses only the allowlisted reason and exit status; it never
// exposes the numeric code to diagnostics.
// The code is a 32-bit HRESULT and is rendered as an *unsigned* value: `long` is
// only 32 bits on LLP64 Windows, so a high-bit HRESULT (e.g. 0x88890004) would
// otherwise print as a negative number there while printing positive on LP64
// POSIX. Taking `unsigned long` makes the rendering identical on every platform.
inline std::string fatal_line(const std::string& reason, unsigned long code) {
    std::string s = "{\"event\":\"fatal\",\"reason\":\"";
    s += reason;
    s += "\",\"code\":";
    s += std::to_string(code);
    s += "}";
    return s;
}

// Bytes per frame for the fixed s16le layout (16-bit == 2 bytes per sample).
inline std::size_t bytes_per_frame(std::uint32_t channels) {
    return static_cast<std::size_t>(channels) * 2u;
}

} // namespace beehook

#endif // BEEHOOK_AUDIO_ARGS_H
