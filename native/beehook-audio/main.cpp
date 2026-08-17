#include "args.h"

#include <cstdio>
#include <string>

#ifndef _WIN32

int main(int argc, char** argv) {
    beehook::Args args;
    std::string error;
    const int parsed = beehook::parse_args(argc, const_cast<const char* const*>(argv), args, error);
    if (parsed != beehook::EXIT_OK) {
        std::fprintf(stderr, "%s\n", beehook::fatal_line(error, 0).c_str());
        return parsed;
    }
    std::fprintf(stderr, "%s\n", beehook::fatal_line("unsupported_os", 0).c_str());
    return beehook::EXIT_UNSUPPORTED_OS;
}

#else

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#include <audioclient.h>
#include <audioclientactivationparams.h>
#include <fcntl.h>
#include <io.h>
#include <mmdeviceapi.h>
#include <wrl/client.h>

#include <atomic>
#include <cstring>
#include <thread>
#include <vector>

using Microsoft::WRL::ComPtr;

namespace {

class ActivationHandler final : public IActivateAudioInterfaceCompletionHandler {
public:
    ActivationHandler() : event_(CreateEventW(nullptr, TRUE, FALSE, nullptr)) {}
    ~ActivationHandler() override { if (event_) CloseHandle(event_); }

    HRESULT wait(ComPtr<IAudioClient>& client) {
        if (!event_) return E_OUTOFMEMORY;
        if (WaitForSingleObject(event_, 15000) != WAIT_OBJECT_0) return HRESULT_FROM_WIN32(ERROR_TIMEOUT);
        if (FAILED(result_)) return result_;
        return activated_.As(&client);
    }

    HRESULT STDMETHODCALLTYPE ActivateCompleted(IActivateAudioInterfaceAsyncOperation* operation) override {
        ComPtr<IUnknown> activated;
        HRESULT activation_result = E_FAIL;
        const HRESULT call_result = operation->GetActivateResult(&activation_result, &activated);
        result_ = FAILED(call_result) ? call_result : activation_result;
        if (SUCCEEDED(result_)) activated_ = activated;
        SetEvent(event_);
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID iid, void** value) override {
        if (!value) return E_POINTER;
        *value = nullptr;
        if (iid == __uuidof(IUnknown) || iid == __uuidof(IActivateAudioInterfaceCompletionHandler)) {
            *value = static_cast<IActivateAudioInterfaceCompletionHandler*>(this);
            AddRef();
            return S_OK;
        }
        return E_NOINTERFACE;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs_; }
    ULONG STDMETHODCALLTYPE Release() override {
        const ULONG refs = --refs_;
        if (!refs) delete this;
        return refs;
    }
private:
    std::atomic<ULONG> refs_{1};
    HANDLE event_ = nullptr;
    HRESULT result_ = E_PENDING;
    ComPtr<IUnknown> activated_;
};

void fatal(const char* reason, HRESULT hr) {
    // HRESULT is a signed 32-bit LONG; reinterpret its bits as unsigned so a
    // high-bit failure code renders identically to the frozen contract (and to
    // args.h's portable tests) rather than as a negative number.
    const unsigned long code = static_cast<unsigned long>(static_cast<std::uint32_t>(hr));
    std::fprintf(stderr, "%s\n", beehook::fatal_line(reason, code).c_str());
    std::fflush(stderr);
}

bool write_all(const BYTE* data, std::size_t size) {
    while (size) {
        const std::size_t written = std::fwrite(data, 1, size, stdout);
        if (!written) return false;
        data += written;
        size -= written;
    }
    return std::fflush(stdout) == 0;
}

HRESULT process_loopback_preflight() {
    const HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    if (!ntdll) return HRESULT_FROM_WIN32(GetLastError());
    using RtlGetVersionFn = LONG(WINAPI*)(OSVERSIONINFOW*);
    const auto rtl_get_version = reinterpret_cast<RtlGetVersionFn>(
        GetProcAddress(ntdll, "RtlGetVersion"));
    if (!rtl_get_version) return HRESULT_FROM_WIN32(ERROR_PROC_NOT_FOUND);

    OSVERSIONINFOW version{};
    version.dwOSVersionInfoSize = sizeof(version);
    const LONG version_status = rtl_get_version(&version);
    if (version_status < 0) return E_FAIL;
    if (!beehook::process_loopback_build_supported(
            version.dwMajorVersion,
            version.dwMinorVersion,
            version.dwBuildNumber)) {
        return HRESULT_FROM_WIN32(ERROR_OLD_WIN_VERSION);
    }

    const HMODULE mmdevapi = LoadLibraryW(L"Mmdevapi.dll");
    if (!mmdevapi) return HRESULT_FROM_WIN32(GetLastError());
    const bool have_activation =
        GetProcAddress(mmdevapi, "ActivateAudioInterfaceAsync") != nullptr;
    FreeLibrary(mmdevapi);
    return have_activation ? S_OK : HRESULT_FROM_WIN32(ERROR_PROC_NOT_FOUND);
}

} // namespace

int main(int argc, char** argv) {
    beehook::Args args;
    std::string error;
    const int parsed = beehook::parse_args(argc, const_cast<const char* const*>(argv), args, error);
    if (parsed != beehook::EXIT_OK) {
        fatal(error.c_str(), S_OK);
        return parsed;
    }

    const HRESULT capability = process_loopback_preflight();
    if (FAILED(capability)) {
        fatal("unsupported_os", capability);
        return beehook::EXIT_UNSUPPORTED_OS;
    }
    if (args.probe) {
        std::fprintf(stderr, "%s\n", beehook::log_line("process_loopback_available").c_str());
        return beehook::EXIT_OK;
    }

    // stdout is a byte-exact s16le transport, never a Windows text stream.
    if (_setmode(_fileno(stdout), _O_BINARY) == -1) {
        fatal("host_gone", HRESULT_FROM_WIN32(GetLastError()));
        return beehook::EXIT_HOST_GONE;
    }

    HANDLE target = OpenProcess(SYNCHRONIZE, FALSE, args.pid);
    if (!target) {
        fatal("target_exited", HRESULT_FROM_WIN32(GetLastError()));
        return beehook::EXIT_TARGET_GONE;
    }

    HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    if (FAILED(hr)) {
        CloseHandle(target);
        fatal("activation_failed", hr);
        return beehook::EXIT_ACTIVATION;
    }

    AUDIOCLIENT_ACTIVATION_PARAMS params{};
    params.ActivationType = AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK;
    params.ProcessLoopbackParams.TargetProcessId = args.pid;
    // The Windows API offers "include target tree" and "exclude target tree";
    // exclusion means capture everything *except* the target and is never a safe
    // interpretation of --no-tree. The parser rejects that option until a real
    // target-only backend exists.
    params.ProcessLoopbackParams.ProcessLoopbackMode =
        PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE;

    PROPVARIANT activation{};
    activation.vt = VT_BLOB;
    activation.blob.cbSize = sizeof(params);
    activation.blob.pBlobData = reinterpret_cast<BYTE*>(&params);

    auto* raw_handler = new ActivationHandler();
    ComPtr<IActivateAudioInterfaceCompletionHandler> handler;
    handler.Attach(raw_handler); // adopt the initial COM reference
    ComPtr<IActivateAudioInterfaceAsyncOperation> operation;
    hr = ActivateAudioInterfaceAsync(
        VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
        __uuidof(IAudioClient),
        &activation,
        handler.Get(),
        &operation);
    ComPtr<IAudioClient> client;
    if (SUCCEEDED(hr)) hr = raw_handler->wait(client);
    if (FAILED(hr)) {
        CoUninitialize();
        CloseHandle(target);
        fatal("activation_failed", hr);
        return beehook::EXIT_ACTIVATION;
    }

    WAVEFORMATEX format{};
    format.wFormatTag = WAVE_FORMAT_PCM;
    format.nChannels = static_cast<WORD>(args.channels);
    format.nSamplesPerSec = args.rate;
    format.wBitsPerSample = 16;
    format.nBlockAlign = static_cast<WORD>(args.channels * 2u);
    format.nAvgBytesPerSec = args.rate * format.nBlockAlign;

    constexpr REFERENCE_TIME buffer_duration = 2000000; // 200 ms
    hr = client->Initialize(
        AUDCLNT_SHAREMODE_SHARED,
        AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM |
            AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY,
        buffer_duration,
        0,
        &format,
        nullptr);
    ComPtr<IAudioCaptureClient> capture;
    if (SUCCEEDED(hr)) hr = client->GetService(__uuidof(IAudioCaptureClient), &capture);
    if (SUCCEEDED(hr)) hr = client->Start();
    if (FAILED(hr)) {
        CoUninitialize();
        CloseHandle(target);
        fatal("activation_failed", hr);
        return beehook::EXIT_ACTIVATION;
    }

    // The host requires the format record before any PCM bytes are written.
    std::fprintf(stderr, "%s\n", beehook::format_line(args.rate, args.channels).c_str());
    std::fflush(stderr);

    int exit_code = beehook::EXIT_OK;
    std::vector<BYTE> silence;
    const HANDLE input = GetStdHandle(STD_INPUT_HANDLE);
    while (true) {
        // A byte or EOF on the host-owned control pipe requests clean shutdown.
        // Do not create a detached reader that could outlive stack state.
        if (input && input != INVALID_HANDLE_VALUE && WaitForSingleObject(input, 0) == WAIT_OBJECT_0) {
            char ignored = 0;
            DWORD count = 0;
            (void)ReadFile(input, &ignored, 1, &count, nullptr);
            break;
        }
        if (WaitForSingleObject(target, 0) == WAIT_OBJECT_0) {
            exit_code = beehook::EXIT_TARGET_GONE;
            fatal("target_exited", S_OK);
            break;
        }
        UINT32 packets = 0;
        hr = capture->GetNextPacketSize(&packets);
        if (FAILED(hr)) { exit_code = beehook::EXIT_ACTIVATION; fatal("capture_failed", hr); break; }
        if (!packets) { Sleep(5); continue; }

        BYTE* data = nullptr;
        UINT32 frames = 0;
        DWORD flags = 0;
        hr = capture->GetBuffer(&data, &frames, &flags, nullptr, nullptr);
        if (FAILED(hr)) { exit_code = beehook::EXIT_ACTIVATION; fatal("capture_failed", hr); break; }
        const std::size_t bytes = static_cast<std::size_t>(frames) * format.nBlockAlign;
        if (flags & AUDCLNT_BUFFERFLAGS_SILENT) {
            silence.assign(bytes, 0);
            data = silence.data();
        }
        const bool wrote = write_all(data, bytes);
        capture->ReleaseBuffer(frames);
        if (!wrote) { exit_code = beehook::EXIT_HOST_GONE; fatal("host_gone", HRESULT_FROM_WIN32(GetLastError())); break; }
    }

    client->Stop();
    CloseHandle(target);
    CoUninitialize();
    return exit_code;
}

#endif
