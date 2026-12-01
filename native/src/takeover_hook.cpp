#include "deskcore_api.h"
#include "deskcore_internal.h"

#include <atomic>
#include <chrono>
#include <cmath>
#include <future>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>

namespace deskcore {

namespace {

constexpr double kMouseDistanceThresholdPx = 40.0;
constexpr uint64_t kMouseWindowResetMs = 1500;
constexpr uint64_t kDoubleEscWindowMs = 800;
constexpr uint64_t kEscRepeatDebounceMs = 35;

std::atomic<bool> g_takeover_triggered{false};
std::mutex g_reason_mutex;
std::string g_takeover_reason;
double g_takeover_distance_px = 0.0;
uint64_t g_takeover_timestamp_ms = 0;

// Hook thread state (accessed strictly on the hook thread except via atomics/reset flag)
std::atomic<bool> g_reset_tracking{false};
std::thread g_hook_thread;
std::atomic<DWORD> g_hook_thread_id{0};
HHOOK g_mouse_hook = nullptr;
HHOOK g_kbd_hook = nullptr;

// Tracking state owned by hook thread
bool g_has_last_pt = false;
POINT g_last_pt{0, 0};
double g_accum_dist = 0.0;
uint64_t g_last_move_ms = 0;
uint64_t g_last_esc_ms = 0;
bool g_esc_currently_down = false;

uint64_t now_epoch_ms() {
    auto now = std::chrono::system_clock::now();
    return static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::milliseconds>(now.time_since_epoch()).count()
    );
}

uint64_t now_mono_ms() {
    return static_cast<uint64_t>(GetTickCount64());
}

void trigger_takeover(const char* reason, double dist_px) {
    if (!g_takeover_triggered.exchange(true)) {
        std::lock_guard<std::mutex> lock(g_reason_mutex);
        g_takeover_reason = reason;
        g_takeover_distance_px = dist_px;
        g_takeover_timestamp_ms = now_epoch_ms();
    }
}

void maybe_consume_reset() {
    if (g_reset_tracking.exchange(false)) {
        g_has_last_pt = false;
        g_accum_dist = 0.0;
        g_last_move_ms = 0;
        g_last_esc_ms = 0;
        g_esc_currently_down = false;
    }
}

LRESULT CALLBACK low_level_mouse_proc(int nCode, WPARAM wParam, LPARAM lParam) {
    if (nCode == HC_ACTION) {
        const auto* ms = reinterpret_cast<const MSLLHOOKSTRUCT*>(lParam);
        // Ignore our own DeskPilot SendInput events carrying DESKCORE_MAGIC_EXTRA_INFO
        if (ms && ms->dwExtraInfo != static_cast<ULONG_PTR>(DESKCORE_MAGIC_EXTRA_INFO)) {
            maybe_consume_reset();
            if (!g_takeover_triggered.load(std::memory_order_relaxed)) {
                if (wParam == WM_LBUTTONDOWN || wParam == WM_RBUTTONDOWN || wParam == WM_MBUTTONDOWN) {
                    trigger_takeover("mouse_click", 0.0);
                } else if (wParam == WM_MOUSEMOVE) {
                    uint64_t t = now_mono_ms();
                    if (!g_has_last_pt || (t - g_last_move_ms) > kMouseWindowResetMs) {
                        g_last_pt = ms->pt;
                        g_has_last_pt = true;
                        g_accum_dist = 0.0;
                        g_last_move_ms = t;
                    } else {
                        double dx = static_cast<double>(ms->pt.x - g_last_pt.x);
                        double dy = static_cast<double>(ms->pt.y - g_last_pt.y);
                        double step = std::hypot(dx, dy);
                        g_last_pt = ms->pt;
                        g_last_move_ms = t;
                        // Ignore zero-distance no-op events
                        if (step > 0.0) {
                            g_accum_dist += step;
                            if (g_accum_dist > kMouseDistanceThresholdPx) {
                                trigger_takeover("mouse_move", g_accum_dist);
                            }
                        }
                    }
                }
            }
        }
    }
    return CallNextHookEx(g_mouse_hook, nCode, wParam, lParam);
}

LRESULT CALLBACK low_level_kbd_proc(int nCode, WPARAM wParam, LPARAM lParam) {
    if (nCode == HC_ACTION) {
        const auto* ks = reinterpret_cast<const KBDLLHOOKSTRUCT*>(lParam);
        if (ks && ks->dwExtraInfo != static_cast<ULONG_PTR>(DESKCORE_MAGIC_EXTRA_INFO) &&
            ks->vkCode == VK_ESCAPE) {
            maybe_consume_reset();
            if (wParam == WM_KEYUP || wParam == WM_SYSKEYUP) {
                g_esc_currently_down = false;
            } else if (wParam == WM_KEYDOWN || wParam == WM_SYSKEYDOWN) {
                if (!g_esc_currently_down) {
                    g_esc_currently_down = true;
                    if (!g_takeover_triggered.load(std::memory_order_relaxed)) {
                        uint64_t t = now_mono_ms();
                        if (g_last_esc_ms != 0 &&
                            (t - g_last_esc_ms) >= kEscRepeatDebounceMs &&
                            (t - g_last_esc_ms) <= kDoubleEscWindowMs) {
                            trigger_takeover("double_esc", 0.0);
                            g_last_esc_ms = 0;
                        } else {
                            g_last_esc_ms = t;
                        }
                    }
                }
            }
        }
    }
    return CallNextHookEx(g_kbd_hook, nCode, wParam, lParam);
}

}  // namespace

int takeover_start() {
    if (g_hook_thread.joinable()) return 0;

    g_takeover_triggered.store(false);
    g_reset_tracking.store(true);

    std::promise<bool> ready_promise;
    std::future<bool> ready_future = ready_promise.get_future();

    g_hook_thread = std::thread([p = std::move(ready_promise)]() mutable {
        // Force creation of message queue before signaling ready
        MSG msg{};
        PeekMessageW(&msg, nullptr, WM_USER, WM_USER, PM_NOREMOVE);

        g_hook_thread_id.store(GetCurrentThreadId());

        HINSTANCE hinst = GetModuleHandleW(nullptr);
        g_mouse_hook = SetWindowsHookExW(WH_MOUSE_LL, low_level_mouse_proc, hinst, 0);
        g_kbd_hook = SetWindowsHookExW(WH_KEYBOARD_LL, low_level_kbd_proc, hinst, 0);

        bool ok = (g_mouse_hook != nullptr || g_kbd_hook != nullptr);
        p.set_value(ok);

        if (!ok) {
            g_hook_thread_id.store(0);
            return;
        }

        while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }

        if (g_mouse_hook) {
            UnhookWindowsHookEx(g_mouse_hook);
            g_mouse_hook = nullptr;
        }
        if (g_kbd_hook) {
            UnhookWindowsHookEx(g_kbd_hook);
            g_kbd_hook = nullptr;
        }
        g_hook_thread_id.store(0);
    });

    bool ok = ready_future.get();
    if (!ok && g_hook_thread.joinable()) {
        g_hook_thread.join();
        return -1;
    }
    return 0;
}

void takeover_stop() {
    DWORD tid = g_hook_thread_id.load();
    if (tid != 0) {
        PostThreadMessageW(tid, WM_QUIT, 0, 0);
    }
    if (g_hook_thread.joinable()) {
        g_hook_thread.join();
    }
}

}  // namespace deskcore

extern "C" {

DESKCORE_API int deskcore_is_human_takeover(char** out_reason_json) {
    bool triggered = deskcore::g_takeover_triggered.load(std::memory_order_acquire);
    if (out_reason_json) {
        std::lock_guard<std::mutex> lock(deskcore::g_reason_mutex);
        std::ostringstream oss;
        oss << "{\"takeover\":" << (triggered ? "true" : "false")
            << ",\"reason\":\"" << deskcore::json_escape(triggered ? deskcore::g_takeover_reason : "") << "\""
            << ",\"distance_px\":" << (triggered ? deskcore::g_takeover_distance_px : 0.0)
            << ",\"timestamp_ms\":" << (triggered ? deskcore::g_takeover_timestamp_ms : 0ULL)
            << "}";
        *out_reason_json = deskcore::alloc_cstr(oss.str());
    }
    return triggered ? 1 : 0;
}

DESKCORE_API void deskcore_reset_human_takeover(void) {
    {
        std::lock_guard<std::mutex> lock(deskcore::g_reason_mutex);
        deskcore::g_takeover_reason.clear();
        deskcore::g_takeover_distance_px = 0.0;
        deskcore::g_takeover_timestamp_ms = 0;
    }
    deskcore::g_reset_tracking.store(true);
    deskcore::g_takeover_triggered.store(false, std::memory_order_release);
}

}  // extern "C"
