// Portable unit tests for beehook-audio's args/protocol layer (args.h).
//
// Compiled and run on any OS by the pytest bridge (tests/test_audio_helper.py):
// the platform-independent contract — argument parsing, exit-code mapping, the
// frozen format line, and the s16le frame layout — is proven here without COM,
// WASAPI, or an audio device. The Windows capture path (main.cpp) is exercised
// only on Windows integration runners.
//
// Zero third-party test framework: a tiny CHECK macro, exit 0 == all passed.
#include "args.h"

#include <cstdio>
#include <cstring>
#include <initializer_list>
#include <string>
#include <vector>

static int g_failures = 0;

#define CHECK(cond)                                                            \
    do {                                                                       \
        if (!(cond)) {                                                         \
            std::fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
            ++g_failures;                                                      \
        }                                                                      \
    } while (0)

using beehook::Args;
using beehook::parse_args;

static int parse(std::initializer_list<const char*> extra, Args& out, std::string& err) {
    // argv[0] is the program name, mirroring a real invocation.
    std::vector<const char*> argv{"beehook-audio"};
    for (const char* a : extra) argv.push_back(a);
    return parse_args(static_cast<int>(argv.size()), argv.data(), out, err);
}

static void test_requires_pid() {
    Args a; std::string err;
    CHECK(parse({}, a, err) == beehook::EXIT_BAD_ARGS);
    CHECK(err == "missing_pid");
}

static void test_parses_pid() {
    Args a; std::string err;
    CHECK(parse({"--pid", "4321"}, a, err) == beehook::EXIT_OK);
    CHECK(a.have_pid);
    CHECK(a.pid == 4321u);
    CHECK(a.tree == true);          // tree mode is the default (launchers own the session)
    CHECK(a.rate == 44100u);
    CHECK(a.channels == 2u);
    CHECK(a.include_render == false);
    CHECK(a.probe == false);
}

static void test_no_tree_and_overrides() {
    Args a; std::string err;
    CHECK(parse({"--pid", "7", "--no-tree", "--rate", "48000", "--channels", "1",
                 "--include-render"}, a, err) == beehook::EXIT_OK);
    CHECK(a.tree == false);
    CHECK(a.rate == 48000u);
    CHECK(a.channels == 1u);
    CHECK(a.include_render == true);
}

static void test_tree_flag_flips_back() {
    Args a; std::string err;
    CHECK(parse({"--pid", "7", "--no-tree", "--tree"}, a, err) == beehook::EXIT_OK);
    CHECK(a.tree == true);
}

static void test_probe_needs_no_pid() {
    Args a; std::string err;
    CHECK(parse({"--probe"}, a, err) == beehook::EXIT_OK);
    CHECK(a.probe == true);
    CHECK(a.have_pid == false);
}

static void test_rejects_non_numeric_pid() {
    Args a; std::string err;
    CHECK(parse({"--pid", "12x3"}, a, err) == beehook::EXIT_BAD_ARGS);
    CHECK(err == "bad_number");
}

static void test_rejects_missing_value() {
    Args a; std::string err;
    CHECK(parse({"--pid"}, a, err) == beehook::EXIT_BAD_ARGS);
    CHECK(err == "missing_value");
}

static void test_rejects_unknown_flag() {
    Args a; std::string err;
    CHECK(parse({"--pid", "1", "--bogus"}, a, err) == beehook::EXIT_BAD_ARGS);
    CHECK(err == "unknown_flag");
}

static void test_rejects_zero_rate_or_channels() {
    Args a; std::string err;
    CHECK(parse({"--pid", "1", "--rate", "0"}, a, err) == beehook::EXIT_BAD_ARGS);
    CHECK(err == "bad_format");
    Args b; std::string err2;
    CHECK(parse({"--pid", "1", "--channels", "0"}, b, err2) == beehook::EXIT_BAD_ARGS);
    CHECK(err2 == "bad_format");
}

static void test_rejects_overflowing_number() {
    Args a; std::string err;
    CHECK(parse({"--pid", "99999999999999999999"}, a, err) == beehook::EXIT_BAD_ARGS);
    CHECK(err == "bad_number");
}

static void test_rejects_absurd_channel_count() {
    Args a; std::string err;
    CHECK(parse({"--pid", "1", "--channels", "64"}, a, err) == beehook::EXIT_BAD_ARGS);
    CHECK(err == "too_many_channels");
}

static void test_format_line_is_exactly_the_frozen_shape() {
    // capture.py's parse_format_line requires event=="format" + int fields.
    CHECK(beehook::format_line(44100, 2) ==
          "{\"event\":\"format\",\"rate\":44100,\"channels\":2,\"bits\":16}");
    CHECK(beehook::format_line(48000, 1) ==
          "{\"event\":\"format\",\"rate\":48000,\"channels\":1,\"bits\":16}");
}

static void test_fatal_and_log_lines_are_ndjson() {
    CHECK(beehook::fatal_line("activation_failed", 0x88890004L) ==
          "{\"event\":\"fatal\",\"reason\":\"activation_failed\",\"code\":2290679812}");
    CHECK(beehook::log_line("device_ready") ==
          "{\"event\":\"log\",\"msg\":\"device_ready\"}");
}

static void test_bytes_per_frame_is_s16le() {
    CHECK(beehook::bytes_per_frame(2) == 4u);  // stereo s16le
    CHECK(beehook::bytes_per_frame(1) == 2u);  // mono s16le
}

int main() {
    test_requires_pid();
    test_parses_pid();
    test_no_tree_and_overrides();
    test_tree_flag_flips_back();
    test_probe_needs_no_pid();
    test_rejects_non_numeric_pid();
    test_rejects_missing_value();
    test_rejects_unknown_flag();
    test_rejects_zero_rate_or_channels();
    test_rejects_overflowing_number();
    test_rejects_absurd_channel_count();
    test_format_line_is_exactly_the_frozen_shape();
    test_fatal_and_log_lines_are_ndjson();
    test_bytes_per_frame_is_s16le();

    if (g_failures == 0) {
        std::printf("# pass %d\n# fail 0\n", 14);
        return 0;
    }
    std::fprintf(stderr, "# fail %d\n", g_failures);
    return 1;
}
