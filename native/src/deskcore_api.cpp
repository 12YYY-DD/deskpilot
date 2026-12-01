#include "deskcore_api.h"
#include "deskcore_internal.h"

#include <atomic>
#include <mutex>

namespace {

using CoIncrementMTAUsageFn = HRESULT(WINAPI*)(void**);
using CoDecrementMTAUsageFn = HRESULT(WINAPI*)(void*);

std::mutex g_lifecycle_mutex;
std::atomic<bool> g_initialized{false};
bool g_com_initialized_by_us = false;
void* g_mta_cookie = nullptr;
bool g_hook_enabled = false;

void retain_process_mta() {
    if (g_mta_cookie != nullptr) return;
    HMODULE ole32 = GetModuleHandleW(L"ole32.dll");
    if (!ole32) ole32 = LoadLibraryW(L"ole32.dll");
    if (!ole32) return;
    void* sym = reinterpret_cast<void*>(GetProcAddress(ole32, "CoIncrementMTAUsage"));
    auto fn = reinterpret_cast<CoIncrementMTAUsageFn>(sym);
    if (fn) {
        void* cookie = nullptr;
        if (SUCCEEDED(fn(&cookie)) && cookie != nullptr) {
            g_mta_cookie = cookie;
        }
    }
}

void release_process_mta() {
    if (g_mta_cookie == nullptr) return;
    HMODULE ole32 = GetModuleHandleW(L"ole32.dll");
    if (ole32) {
        void* sym = reinterpret_cast<void*>(GetProcAddress(ole32, "CoDecrementMTAUsage"));
        auto fn = reinterpret_cast<CoDecrementMTAUsageFn>(sym);
        if (fn) {
            fn(g_mta_cookie);
        }
    }
    g_mta_cookie = nullptr;
}

}  // namespace

extern "C" {

DESKCORE_API int deskcore_init(int enable_takeover_hook) {
    std::lock_guard<std::mutex> lock(g_lifecycle_mutex);

    if (g_initialized.load()) {
        if (enable_takeover_hook && !g_hook_enabled) {
            if (deskcore::takeover_start() == 0) {
                g_hook_enabled = true;
            }
        }
        return 0;
    }

    deskcore::input_init_dpi();

    // Always keep the process-wide MTA alive so global COM singletons (IUIAutomation)
    // live strictly in the process MTA even when deskcore_init is called from an STA thread.
    retain_process_mta();

    HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    if (hr == S_OK || hr == S_FALSE) {
        g_com_initialized_by_us = true;
    } else if (hr == RPC_E_CHANGED_MODE) {
        // Calling thread is already STA; uia_init() will bootstrap g_uia on a dedicated MTA thread.
        g_com_initialized_by_us = false;
    } else {
        release_process_mta();
        return -1;
    }

    deskcore::uia_init();

    if (enable_takeover_hook) {
        if (deskcore::takeover_start() == 0) {
            g_hook_enabled = true;
        }
    }

    g_initialized.store(true);
    return 0;
}

DESKCORE_API void deskcore_shutdown(void) {
    std::lock_guard<std::mutex> lock(g_lifecycle_mutex);
    if (!g_initialized.load()) {
        return;
    }

    if (g_hook_enabled) {
        deskcore::takeover_stop();
        g_hook_enabled = false;
    }

    deskcore::uia_shutdown();
    deskcore::dxgi_shutdown();

    if (g_com_initialized_by_us) {
        CoUninitialize();
        g_com_initialized_by_us = false;
    }

    release_process_mta();
    g_initialized.store(false);
}

DESKCORE_API void deskcore_free_buffer(void* ptr) {
    if (ptr) {
        std::free(ptr);
    }
}

}  // extern "C"
