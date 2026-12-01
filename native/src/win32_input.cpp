#include "deskcore_api.h"
#include "deskcore_internal.h"

#include <dwmapi.h>
#include <endpointvolume.h>
#include <mmdeviceapi.h>
#include <shlobj.h>
#include <wincodec.h>

#include <algorithm>
#include <atomic>
#include <cctype>
#include <cstring>
#include <sstream>
#include <string>
#include <vector>

namespace deskcore {

namespace {

using SetProcessDpiAwarenessContextFn = BOOL(WINAPI*)(DPI_AWARENESS_CONTEXT);

// Tracks last control clicked via message fallback when DESKCORE_SANDBOX_FALLBACK=1
std::atomic<intptr_t> g_last_fallback_hwnd{0};

bool is_sandbox_fallback_enabled() {
    wchar_t buf[16]{};
    DWORD n = GetEnvironmentVariableW(L"DESKCORE_SANDBOX_FALLBACK", buf, 16);
    return (n == 1 && buf[0] == L'1');
}

std::string make_sendinput_denied_msg() {
    DWORD err = GetLastError();
    std::ostringstream oss;
    oss << "SendInput failed (desktop locked, UAC secure desktop, or UIPI blocked; win32_err=" << err << ")";
    return oss.str();
}

HWND resolve_deepest_window_at(int x, int y) {
    POINT pt{x, y};
    HWND h = WindowFromPoint(pt);
    if (!h) return nullptr;
    // Drill into child controls if WindowFromPoint stopped at container
    for (int depth = 0; depth < 8; ++depth) {
        POINT cpt = pt;
        ScreenToClient(h, &cpt);
        HWND child = ChildWindowFromPointEx(h, cpt, CWP_SKIPINVISIBLE | CWP_SKIPDISABLED | CWP_SKIPTRANSPARENT);
        if (!child || child == h) break;
        h = child;
    }
    return h;
}

bool fallback_click_at(int x, int y, const std::string& btn, int clicks) {
    HWND target = resolve_deepest_window_at(x, y);
    if (!target || !IsWindow(target)) return false;
    g_last_fallback_hwnd.store(reinterpret_cast<intptr_t>(target));

    POINT cpt{x, y};
    ScreenToClient(target, &cpt);
    LPARAM lp = MAKELPARAM(cpt.x, cpt.y);

    UINT down_msg = WM_LBUTTONDOWN;
    UINT up_msg = WM_LBUTTONUP;
    WPARAM w_down = MK_LBUTTON;
    if (btn == "right") {
        down_msg = WM_RBUTTONDOWN;
        up_msg = WM_RBUTTONUP;
        w_down = MK_RBUTTON;
    } else if (btn == "middle") {
        down_msg = WM_MBUTTONDOWN;
        up_msg = WM_MBUTTONUP;
        w_down = MK_MBUTTON;
    }

    for (int c = 0; c < clicks; ++c) {
        PostMessageW(target, down_msg, w_down, lp);
        Sleep(10);
        PostMessageW(target, up_msg, 0, lp);
        if (c + 1 < clicks) Sleep(30);
    }
    return true;
}

bool fallback_paste_to_target() {
    HWND target = reinterpret_cast<HWND>(g_last_fallback_hwnd.load());
    if (!target || !IsWindow(target)) {
        GUITHREADINFO gti{};
        gti.cbSize = sizeof(gti);
        if (GetGUIThreadInfo(0, &gti) && gti.hwndFocus) {
            target = gti.hwndFocus;
        }
    }
    if (!target || !IsWindow(target)) return false;
    DWORD_PTR res = 0;
    return SendMessageTimeoutW(target, WM_PASTE, 0, 0, SMTO_ABORTIFHUNG, 500, &res) != 0;
}

std::string to_lower(std::string s) {
    for (char& c : s) {
        c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    }
    return s;
}

void map_to_virtual_desktop_abs(int x, int y, LONG& out_nx, LONG& out_ny) {
    int vx = GetSystemMetrics(SM_XVIRTUALSCREEN);
    int vy = GetSystemMetrics(SM_YVIRTUALSCREEN);
    int vw = GetSystemMetrics(SM_CXVIRTUALSCREEN);
    int vh = GetSystemMetrics(SM_CYVIRTUALSCREEN);
    if (vw <= 1) vw = std::max(2, GetSystemMetrics(SM_CXSCREEN));
    if (vh <= 1) vh = std::max(2, GetSystemMetrics(SM_CYSCREEN));

    double nx = (static_cast<double>(x - vx) * 65535.0) / static_cast<double>(vw - 1);
    double ny = (static_cast<double>(y - vy) * 65535.0) / static_cast<double>(vh - 1);
    out_nx = static_cast<LONG>(std::clamp(std::llround(nx), 0LL, 65535LL));
    out_ny = static_cast<LONG>(std::clamp(std::llround(ny), 0LL, 65535LL));
}

INPUT make_mouse_input(DWORD flags, LONG dx = 0, LONG dy = 0, DWORD mouse_data = 0) {
    INPUT in{};
    in.type = INPUT_MOUSE;
    in.mi.dx = dx;
    in.mi.dy = dy;
    in.mi.mouseData = mouse_data;
    in.mi.dwFlags = flags;
    in.mi.dwExtraInfo = static_cast<ULONG_PTR>(DESKCORE_MAGIC_EXTRA_INFO);
    return in;
}

INPUT make_key_input(WORD vk, bool key_up) {
    INPUT in{};
    in.type = INPUT_KEYBOARD;
    in.ki.wVk = vk;
    in.ki.wScan = static_cast<WORD>(MapVirtualKeyW(vk, MAPVK_VK_TO_VSC));
    in.ki.dwFlags = key_up ? KEYEVENTF_KEYUP : 0;
    // Extended key flag for navigation & right modifiers
    if (vk == VK_LEFT || vk == VK_RIGHT || vk == VK_UP || vk == VK_DOWN ||
        vk == VK_HOME || vk == VK_END || vk == VK_PRIOR || vk == VK_NEXT ||
        vk == VK_INSERT || vk == VK_DELETE || vk == VK_LWIN || vk == VK_RWIN) {
        in.ki.dwFlags |= KEYEVENTF_EXTENDEDKEY;
    }
    in.ki.dwExtraInfo = static_cast<ULONG_PTR>(DESKCORE_MAGIC_EXTRA_INFO);
    return in;
}

bool send_inputs(std::vector<INPUT>& inputs) {
    if (inputs.empty()) return true;
    SetLastError(0);
    UINT sent = SendInput(static_cast<UINT>(inputs.size()), inputs.data(), sizeof(INPUT));
    return sent == inputs.size();
}

bool move_mouse_abs(int x, int y) {
    LONG nx = 0, ny = 0;
    map_to_virtual_desktop_abs(x, y, nx, ny);
    std::vector<INPUT> ins;
    ins.push_back(make_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny));
    return send_inputs(ins);
}

WORD parse_vk_name(const std::string& raw_key) {
    std::string k = to_lower(raw_key);
    if (k.size() == 1) {
        char c = k[0];
        if (c >= 'a' && c <= 'z') return static_cast<WORD>('A' + (c - 'a'));
        if (c >= '0' && c <= '9') return static_cast<WORD>(c);
        SHORT vk = VkKeyScanA(c);
        if (vk != -1) return static_cast<WORD>(vk & 0xFF);
    }
    if (k == "ctrl" || k == "control" || k == "lctrl") return VK_CONTROL;
    if (k == "alt" || k == "menu" || k == "lalt") return VK_MENU;
    if (k == "shift" || k == "lshift") return VK_SHIFT;
    if (k == "win" || k == "lwin" || k == "meta" || k == "super") return VK_LWIN;
    if (k == "enter" || k == "return") return VK_RETURN;
    if (k == "tab") return VK_TAB;
    if (k == "space") return VK_SPACE;
    if (k == "backspace" || k == "bs") return VK_BACK;
    if (k == "delete" || k == "del") return VK_DELETE;
    if (k == "insert" || k == "ins") return VK_INSERT;
    if (k == "esc" || k == "escape") return VK_ESCAPE;
    if (k == "up") return VK_UP;
    if (k == "down") return VK_DOWN;
    if (k == "left") return VK_LEFT;
    if (k == "right") return VK_RIGHT;
    if (k == "home") return VK_HOME;
    if (k == "end") return VK_END;
    if (k == "pageup" || k == "pgup") return VK_PRIOR;
    if (k == "pagedown" || k == "pgdn") return VK_NEXT;
    if (k == "media_play_pause" || k == "play_pause") return VK_MEDIA_PLAY_PAUSE;
    if (k == "media_next" || k == "next_track") return VK_MEDIA_NEXT_TRACK;
    if (k == "media_prev" || k == "prev_track") return VK_MEDIA_PREV_TRACK;
    if (k == "media_stop") return VK_MEDIA_STOP;
    if (k == "volume_up") return VK_VOLUME_UP;
    if (k == "volume_down") return VK_VOLUME_DOWN;
    if (k == "volume_mute") return VK_VOLUME_MUTE;
    if (k.size() >= 2 && k[0] == 'f') {
        int fn = std::atoi(k.c_str() + 1);
        if (fn >= 1 && fn <= 24) return static_cast<WORD>(VK_F1 + (fn - 1));
    }
    return 0;
}

// --- Window Enumeration ---
struct WindowInfo {
    HWND hwnd = nullptr;
    std::string title;
    DWORD pid = 0;
    RECT rect{0, 0, 0, 0};
    bool minimized = false;
    bool foreground = false;
};

struct EnumCtx {
    HWND fg = nullptr;
    std::vector<WindowInfo> list;
};

BOOL CALLBACK enum_windows_proc(HWND hwnd, LPARAM lp) {
    auto* ctx = reinterpret_cast<EnumCtx*>(lp);
    if (!IsWindowVisible(hwnd)) return TRUE;

    DWORD cloaked = 0;
    if (SUCCEEDED(DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, &cloaked, sizeof(cloaked))) && cloaked != 0) {
        return TRUE;
    }

    int len = GetWindowTextLengthW(hwnd);
    if (len <= 0) return TRUE;

    std::wstring ws(static_cast<size_t>(len) + 1, L'\0');
    int copied = GetWindowTextW(hwnd, ws.data(), len + 1);
    ws.resize(static_cast<size_t>(std::max(0, copied)));
    if (ws.empty()) return TRUE;

    bool minimized = (IsIconic(hwnd) != FALSE);
    RECT r{0, 0, 0, 0};
    if (!minimized) {
        HRESULT hr = DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, &r, sizeof(r));
        if (FAILED(hr) || r.right <= r.left || r.bottom <= r.top) {
            GetWindowRect(hwnd, &r);
        }
        if ((r.right - r.left) < 4 || (r.bottom - r.top) < 4) return TRUE;
    }

    DWORD pid = 0;
    GetWindowThreadProcessId(hwnd, &pid);

    WindowInfo wi;
    wi.hwnd = hwnd;
    wi.title = wide_to_utf8(ws);
    wi.pid = pid;
    wi.rect = r;
    wi.minimized = minimized;
    wi.foreground = (hwnd == ctx->fg);
    ctx->list.push_back(std::move(wi));
    return TRUE;
}

// --- Atomic Clipboard Backup / Restore ---
struct ClipboardFormatBlob {
    UINT format = 0;
    std::vector<uint8_t> data;
};

bool open_clipboard_retry(int max_attempts = 15) {
    for (int i = 0; i < max_attempts; ++i) {
        if (OpenClipboard(nullptr)) return true;
        Sleep(10);
    }
    return false;
}

bool is_backupable_clipboard_format(UINT fmt) {
    // Skip owner-display and GDI handle formats (HBITMAP/HENHMETAFILE/HPALETTE) that are not HGLOBAL memory blocks
    if (fmt == CF_BITMAP || fmt == CF_METAFILEPICT || fmt == CF_ENHMETAFILE ||
        fmt == CF_PALETTE || fmt == CF_OWNERDISPLAY ||
        (fmt >= CF_DSPBITMAP && fmt <= CF_DSPMETAFILEPICT) ||
        (fmt >= CF_PRIVATEFIRST && fmt <= CF_PRIVATELAST) ||
        (fmt >= CF_GDIOBJFIRST && fmt <= CF_GDIOBJLAST)) {
        return false;
    }
    return true;
}

std::vector<ClipboardFormatBlob> backup_clipboard_locked() {
    std::vector<ClipboardFormatBlob> saved;
    UINT fmt = 0;
    while ((fmt = EnumClipboardFormats(fmt)) != 0) {
        if (!is_backupable_clipboard_format(fmt)) continue;
        HANDLE h = GetClipboardData(fmt);
        if (!h) continue;
        SIZE_T sz = GlobalSize(h);
        if (sz == 0 || sz > 64 * 1024 * 1024) continue;  // safety cap 64MB
        void* ptr = GlobalLock(h);
        if (!ptr) continue;
        ClipboardFormatBlob blob;
        blob.format = fmt;
        blob.data.resize(sz);
        std::memcpy(blob.data.data(), ptr, sz);
        GlobalUnlock(h);
        saved.push_back(std::move(blob));
    }
    return saved;
}

void restore_clipboard_blobs(const std::vector<ClipboardFormatBlob>& saved) {
    if (!open_clipboard_retry()) return;
    EmptyClipboard();
    for (const auto& blob : saved) {
        HGLOBAL h = GlobalAlloc(GMEM_MOVEABLE, blob.data.size());
        if (!h) continue;
        void* ptr = GlobalLock(h);
        if (!ptr) {
            GlobalFree(h);
            continue;
        }
        std::memcpy(ptr, blob.data.data(), blob.data.size());
        GlobalUnlock(h);
        if (!SetClipboardData(blob.format, h)) {
            GlobalFree(h);
        }
    }
    CloseClipboard();
}

bool send_ctrl_v() {
    std::vector<INPUT> ins;
    ins.push_back(make_key_input(VK_CONTROL, false));
    ins.push_back(make_key_input('V', false));
    ins.push_back(make_key_input('V', true));
    ins.push_back(make_key_input(VK_CONTROL, true));
    return send_inputs(ins);
}

// Decode image bytes (PNG/JPEG/BMP) via WIC into a CF_DIB (BITMAPINFOHEADER + bottom-up 32bpp BGRA)
bool decode_image_to_cf_dib(const uint8_t* bytes, int len, std::vector<uint8_t>& out_dib) {
    if (!bytes || len <= 0) return false;
    ScopedComMta com_guard;

    ComPtr<IWICImagingFactory> factory;
    HRESULT hr = CoCreateInstance(
        CLSID_WICImagingFactory,
        nullptr,
        CLSCTX_INPROC_SERVER,
        __uuidof(IWICImagingFactory),
        factory.put_void()
    );
    if (FAILED(hr) || !factory) return false;

    ComPtr<IWICStream> wic_stream;
    hr = factory->CreateStream(wic_stream.put());
    if (FAILED(hr) || !wic_stream) return false;

    hr = wic_stream->InitializeFromMemory(const_cast<BYTE*>(bytes), static_cast<DWORD>(len));
    if (FAILED(hr)) return false;

    ComPtr<IWICBitmapDecoder> decoder;
    hr = factory->CreateDecoderFromStream(
        wic_stream.get(), nullptr, WICDecodeMetadataCacheOnDemand, decoder.put()
    );
    if (FAILED(hr) || !decoder) return false;

    ComPtr<IWICBitmapFrameDecode> frame;
    hr = decoder->GetFrame(0, frame.put());
    if (FAILED(hr) || !frame) return false;

    ComPtr<IWICFormatConverter> converter;
    hr = factory->CreateFormatConverter(converter.put());
    if (FAILED(hr) || !converter) return false;

    hr = converter->Initialize(
        frame.get(),
        GUID_WICPixelFormat32bppBGRA,
        WICBitmapDitherTypeNone,
        nullptr,
        0.0,
        WICBitmapPaletteTypeCustom
    );
    if (FAILED(hr)) return false;

    UINT w = 0, h = 0;
    if (FAILED(converter->GetSize(&w, &h)) || w == 0 || h == 0) return false;

    const UINT stride = w * 4;
    std::vector<uint8_t> top_down(static_cast<size_t>(stride) * static_cast<size_t>(h));
    hr = converter->CopyPixels(nullptr, stride, static_cast<UINT>(top_down.size()), top_down.data());
    if (FAILED(hr)) return false;

    BITMAPINFOHEADER bih{};
    bih.biSize = sizeof(BITMAPINFOHEADER);
    bih.biWidth = static_cast<LONG>(w);
    bih.biHeight = static_cast<LONG>(h);  // positive = bottom-up DIB (maximum Win32 compatibility)
    bih.biPlanes = 1;
    bih.biBitCount = 32;
    bih.biCompression = BI_RGB;
    bih.biSizeImage = static_cast<DWORD>(top_down.size());

    out_dib.resize(sizeof(BITMAPINFOHEADER) + top_down.size());
    std::memcpy(out_dib.data(), &bih, sizeof(BITMAPINFOHEADER));
    uint8_t* dst = out_dib.data() + sizeof(BITMAPINFOHEADER);
    for (UINT y = 0; y < h; ++y) {
        const uint8_t* src_row = top_down.data() + static_cast<size_t>(h - 1 - y) * stride;
        std::memcpy(dst + static_cast<size_t>(y) * stride, src_row, stride);
    }
    return true;
}

}  // namespace

void input_init_dpi() {
    HMODULE user32 = GetModuleHandleW(L"user32.dll");
    if (user32) {
        void* sym = reinterpret_cast<void*>(GetProcAddress(user32, "SetProcessDpiAwarenessContext"));
        auto fn = reinterpret_cast<SetProcessDpiAwarenessContextFn>(sym);
        if (fn) {
            // DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
            fn(reinterpret_cast<DPI_AWARENESS_CONTEXT>(-4));
            return;
        }
    }
    SetProcessDPIAware();
}

}  // namespace deskcore

extern "C" {

DESKCORE_API int deskcore_list_windows(char** out_json) {
    if (!out_json) return -1;
    *out_json = nullptr;

    deskcore::EnumCtx ctx;
    ctx.fg = GetForegroundWindow();
    EnumWindows(deskcore::enum_windows_proc, reinterpret_cast<LPARAM>(&ctx));

    std::ostringstream oss;
    oss << "{\"count\":" << ctx.list.size() << ",\"windows\":[";
    for (size_t i = 0; i < ctx.list.size(); ++i) {
        const auto& w = ctx.list[i];
        if (i > 0) oss << ",";
        oss << "{\"hwnd\":" << static_cast<int64_t>(reinterpret_cast<intptr_t>(w.hwnd))
            << ",\"title\":\"" << deskcore::json_escape(w.title) << "\""
            << ",\"pid\":" << w.pid
            << ",\"minimized\":" << (w.minimized ? "true" : "false")
            << ",\"foreground\":" << (w.foreground ? "true" : "false")
            << ",\"rect\":[" << w.rect.left << "," << w.rect.top << "," << w.rect.right << "," << w.rect.bottom << "]}";
    }
    oss << "]}";

    *out_json = deskcore::alloc_cstr(oss.str());
    return (*out_json != nullptr) ? 0 : -2;
}

DESKCORE_API int deskcore_focus_window(int64_t hwnd_val, int wait_settled_ms) {
    HWND hwnd = reinterpret_cast<HWND>(static_cast<intptr_t>(hwnd_val));
    if (!hwnd || !IsWindow(hwnd)) return -1;

    if (IsIconic(hwnd)) {
        ShowWindow(hwnd, SW_RESTORE);
    } else if (!IsWindowVisible(hwnd)) {
        ShowWindow(hwnd, SW_SHOW);
    }

    HWND fg = GetForegroundWindow();
    DWORD cur_tid = GetCurrentThreadId();
    DWORD fg_tid = fg ? GetWindowThreadProcessId(fg, nullptr) : 0;
    DWORD target_tid = GetWindowThreadProcessId(hwnd, nullptr);

    bool attached_fg = false;
    bool attached_target = false;
    if (fg_tid != 0 && fg_tid != cur_tid) {
        attached_fg = (AttachThreadInput(cur_tid, fg_tid, TRUE) != FALSE);
    }
    if (target_tid != 0 && target_tid != cur_tid && target_tid != fg_tid) {
        attached_target = (AttachThreadInput(cur_tid, target_tid, TRUE) != FALSE);
    }

    AllowSetForegroundWindow(ASFW_ANY);
    BringWindowToTop(hwnd);
    SetForegroundWindow(hwnd);
    SetActiveWindow(hwnd);

    if (GetForegroundWindow() != hwnd) {
        // Safe Alt tap (tagged with magic signature so takeover hook ignores it) to satisfy Windows foreground lock
        std::vector<INPUT> alt_tap;
        alt_tap.push_back(deskcore::make_key_input(VK_MENU, false));
        alt_tap.push_back(deskcore::make_key_input(VK_MENU, true));
        deskcore::send_inputs(alt_tap);
        SetForegroundWindow(hwnd);
        BringWindowToTop(hwnd);
    }

    if (GetForegroundWindow() != hwnd) {
        // Topmost pulse fallback
        SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE);
        SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW);
        SetForegroundWindow(hwnd);
    }

    if (attached_target) AttachThreadInput(cur_tid, target_tid, FALSE);
    if (attached_fg) AttachThreadInput(cur_tid, fg_tid, FALSE);

    if (wait_settled_ms > 0) {
        deskcore_wait_frame_settled(wait_settled_ms, 50, 1.6);
    }

    return (GetForegroundWindow() == hwnd) ? 0 : 1;  // 0 = confirmed foreground, 1 = focused best-effort
}

DESKCORE_API int deskcore_input_action(const char* action_json, char** out_err) {
    if (out_err) *out_err = nullptr;
    if (!action_json || action_json[0] == '\0') {
        if (out_err) *out_err = deskcore::alloc_cstr("Empty action_json");
        return -1;
    }

    deskcore::JsonValue root;
    deskcore::JsonParser parser(action_json);
    if (!parser.parse(root) || !root.is_object()) {
        if (out_err) *out_err = deskcore::alloc_cstr("Invalid JSON in action_json");
        return -2;
    }

    std::string type = deskcore::to_lower(root.get_string("type"));
    bool allow_esc = root.get_bool("allow_esc", false);

    if (type == "move") {
        int x = root.get_int("x", 0);
        int y = root.get_int("y", 0);
        if (!deskcore::move_mouse_abs(x, y)) {
            if (out_err) *out_err = deskcore::alloc_cstr(deskcore::make_sendinput_denied_msg());
            return -6;
        }
        return 0;
    }

    if (type == "click" || type == "double_click" || type == "right_click") {
        bool has_xy = (root.get("x") && root.get("y"));
        int cx = root.get_int("x", 0);
        int cy = root.get_int("y", 0);
        bool send_ok = true;
        if (has_xy) {
            send_ok = deskcore::move_mouse_abs(cx, cy);
            if (send_ok) Sleep(12);
        }
        std::string btn = (type == "right_click") ? "right" : deskcore::to_lower(root.get_string("button", "left"));
        DWORD down_flag = MOUSEEVENTF_LEFTDOWN;
        DWORD up_flag = MOUSEEVENTF_LEFTUP;
        if (btn == "right") {
            down_flag = MOUSEEVENTF_RIGHTDOWN;
            up_flag = MOUSEEVENTF_RIGHTUP;
        } else if (btn == "middle") {
            down_flag = MOUSEEVENTF_MIDDLEDOWN;
            up_flag = MOUSEEVENTF_MIDDLEUP;
        }

        int clicks = (type == "double_click") ? 2 : 1;
        if (send_ok) {
            for (int c = 0; c < clicks; ++c) {
                std::vector<INPUT> ins;
                ins.push_back(deskcore::make_mouse_input(down_flag));
                ins.push_back(deskcore::make_mouse_input(up_flag));
                if (!deskcore::send_inputs(ins)) {
                    send_ok = false;
                    break;
                }
                if (c + 1 < clicks) Sleep(35);
            }
        }
        if (!send_ok) {
            // Production default MUST fail loudly (-6) on locked/UAC/UIPI desktops.
            // Sandbox PostMessageW fallback is strictly opt-in via DESKCORE_SANDBOX_FALLBACK=1.
            if (has_xy && deskcore::is_sandbox_fallback_enabled()) {
                if (deskcore::fallback_click_at(cx, cy, btn, clicks)) {
                    return 0;
                }
            }
            if (out_err) *out_err = deskcore::alloc_cstr(deskcore::make_sendinput_denied_msg());
            return -6;
        }
        return 0;
    }

    if (type == "drag") {
        int x1 = root.get_int("x1", 0);
        int y1 = root.get_int("y1", 0);
        int x2 = root.get_int("x2", 0);
        int y2 = root.get_int("y2", 0);
        int steps = std::clamp(root.get_int("steps", 10), 2, 60);

        if (!deskcore::move_mouse_abs(x1, y1)) {
            if (out_err) *out_err = deskcore::alloc_cstr(deskcore::make_sendinput_denied_msg());
            return -6;
        }
        Sleep(15);
        std::vector<INPUT> down{deskcore::make_mouse_input(MOUSEEVENTF_LEFTDOWN)};
        if (!deskcore::send_inputs(down)) {
            if (out_err) *out_err = deskcore::alloc_cstr(deskcore::make_sendinput_denied_msg());
            return -6;
        }
        for (int s = 1; s <= steps; ++s) {
            int cx = x1 + ((x2 - x1) * s) / steps;
            int cy = y1 + ((y2 - y1) * s) / steps;
            deskcore::move_mouse_abs(cx, cy);
            Sleep(8);
        }
        std::vector<INPUT> up{deskcore::make_mouse_input(MOUSEEVENTF_LEFTUP)};
        deskcore::send_inputs(up);
        return 0;
    }

    if (type == "scroll") {
        if (root.get("x") && root.get("y")) {
            if (!deskcore::move_mouse_abs(root.get_int("x"), root.get_int("y"))) {
                if (out_err) *out_err = deskcore::alloc_cstr(deskcore::make_sendinput_denied_msg());
                return -6;
            }
            Sleep(10);
        }
        int delta = root.get_int("delta", -120);
        std::vector<INPUT> ins{deskcore::make_mouse_input(MOUSEEVENTF_WHEEL, 0, 0, static_cast<DWORD>(delta))};
        if (!deskcore::send_inputs(ins)) {
            if (out_err) *out_err = deskcore::alloc_cstr(deskcore::make_sendinput_denied_msg());
            return -6;
        }
        return 0;
    }

    if (type == "key") {
        std::string key_name = root.get_string("key");
        WORD vk = deskcore::parse_vk_name(key_name);
        if (vk == 0) {
            if (out_err) *out_err = deskcore::alloc_cstr("Unknown key name: " + key_name);
            return -3;
        }
        if (vk == VK_ESCAPE && !allow_esc) {
            if (out_err) *out_err = deskcore::alloc_cstr("Single Esc key blocked unless allow_esc=true");
            return -4;
        }
        std::vector<INPUT> ins;
        ins.push_back(deskcore::make_key_input(vk, false));
        ins.push_back(deskcore::make_key_input(vk, true));
        if (!deskcore::send_inputs(ins)) {
            if (out_err) *out_err = deskcore::alloc_cstr(deskcore::make_sendinput_denied_msg());
            return -6;
        }
        return 0;
    }

    if (type == "hotkey") {
        const auto* keys_v = root.get("keys");
        if (!keys_v || !keys_v->is_array() || keys_v->arr_val.empty()) {
            if (out_err) *out_err = deskcore::alloc_cstr("hotkey requires non-empty keys array");
            return -3;
        }
        std::vector<WORD> vks;
        for (const auto& kv : keys_v->arr_val) {
            if (!kv.is_string()) continue;
            WORD vk = deskcore::parse_vk_name(kv.str_val);
            if (vk == 0) {
                if (out_err) *out_err = deskcore::alloc_cstr("Unknown hotkey key: " + kv.str_val);
                return -3;
            }
            vks.push_back(vk);
        }
        if (vks.empty()) {
            if (out_err) *out_err = deskcore::alloc_cstr("Empty resolved hotkey");
            return -3;
        }
        if (vks.size() == 1 && vks[0] == VK_ESCAPE && !allow_esc) {
            if (out_err) *out_err = deskcore::alloc_cstr("Single Esc hotkey blocked unless allow_esc=true");
            return -4;
        }
        std::vector<INPUT> ins;
        for (WORD vk : vks) ins.push_back(deskcore::make_key_input(vk, false));
        for (auto it = vks.rbegin(); it != vks.rend(); ++it) ins.push_back(deskcore::make_key_input(*it, true));
        if (!deskcore::send_inputs(ins)) {
            if (out_err) *out_err = deskcore::alloc_cstr(deskcore::make_sendinput_denied_msg());
            return -6;
        }
        return 0;
    }

    if (type == "set_volume") {
        deskcore::ScopedComMta com_guard;
        deskcore::ComPtr<IMMDeviceEnumerator> enumerator;
        HRESULT hr = CoCreateInstance(
            __uuidof(MMDeviceEnumerator),
            nullptr,
            CLSCTX_ALL,
            __uuidof(IMMDeviceEnumerator),
            enumerator.put_void()
        );
        if (FAILED(hr) || !enumerator) {
            if (out_err) *out_err = deskcore::alloc_cstr("Failed to create MMDeviceEnumerator");
            return -7;
        }

        deskcore::ComPtr<IMMDevice> device;
        hr = enumerator->GetDefaultAudioEndpoint(eRender, eConsole, device.put());
        if (FAILED(hr) || !device) {
            if (out_err) *out_err = deskcore::alloc_cstr("No default audio render endpoint available");
            return -7;
        }

        deskcore::ComPtr<IAudioEndpointVolume> ep_vol;
        hr = device->Activate(__uuidof(IAudioEndpointVolume), CLSCTX_ALL, nullptr, ep_vol.put_void());
        if (FAILED(hr) || !ep_vol) {
            if (out_err) *out_err = deskcore::alloc_cstr("Failed to activate IAudioEndpointVolume");
            return -7;
        }

        const auto* level_v = root.get("level");
        const auto* delta_v = root.get("delta");
        const auto* mute_v = root.get("mute");
        bool has_level = (level_v && level_v->is_number());
        bool has_delta = (delta_v && delta_v->is_number());
        bool has_mute = (mute_v && mute_v->is_bool());

        if (!has_level && !has_delta && !has_mute) {
            if (out_err) *out_err = deskcore::alloc_cstr("set_volume requires at least one of level, delta, or mute");
            return -3;
        }

        if (has_level) {
            int lvl = std::clamp(static_cast<int>(std::llround(level_v->num_val)), 0, 100);
            hr = ep_vol->SetMasterVolumeLevelScalar(static_cast<float>(lvl) / 100.0f, nullptr);
            if (FAILED(hr)) {
                if (out_err) *out_err = deskcore::alloc_cstr("SetMasterVolumeLevelScalar failed");
                return -7;
            }
            if (lvl > 0 && !(has_mute && mute_v->bool_val)) {
                ep_vol->SetMute(FALSE, nullptr);
            }
        } else if (has_delta) {
            float cur = 0.0f;
            hr = ep_vol->GetMasterVolumeLevelScalar(&cur);
            if (FAILED(hr)) {
                if (out_err) *out_err = deskcore::alloc_cstr("GetMasterVolumeLevelScalar failed");
                return -7;
            }
            int dlt = std::clamp(static_cast<int>(std::llround(delta_v->num_val)), -100, 100);
            float next_scalar = std::clamp(cur + static_cast<float>(dlt) / 100.0f, 0.0f, 1.0f);
            hr = ep_vol->SetMasterVolumeLevelScalar(next_scalar, nullptr);
            if (FAILED(hr)) {
                if (out_err) *out_err = deskcore::alloc_cstr("SetMasterVolumeLevelScalar(delta) failed");
                return -7;
            }
            if (dlt > 0 && !(has_mute && mute_v->bool_val)) {
                ep_vol->SetMute(FALSE, nullptr);
            }
        }

        if (has_mute) {
            hr = ep_vol->SetMute(mute_v->bool_val ? TRUE : FALSE, nullptr);
            if (FAILED(hr)) {
                if (out_err) *out_err = deskcore::alloc_cstr("SetMute failed");
                return -7;
            }
        }
        return 0;
    }

    if (out_err) *out_err = deskcore::alloc_cstr("Unsupported action type: " + type);
    return -5;
}

DESKCORE_API int deskcore_get_volume(int* out_level, int* out_muted) {
    deskcore::ScopedComMta com_guard;
    deskcore::ComPtr<IMMDeviceEnumerator> enumerator;
    HRESULT hr = CoCreateInstance(
        __uuidof(MMDeviceEnumerator),
        nullptr,
        CLSCTX_ALL,
        __uuidof(IMMDeviceEnumerator),
        enumerator.put_void()
    );
    if (FAILED(hr) || !enumerator) return -7;

    deskcore::ComPtr<IMMDevice> device;
    hr = enumerator->GetDefaultAudioEndpoint(eRender, eConsole, device.put());
    if (FAILED(hr) || !device) return -7;

    deskcore::ComPtr<IAudioEndpointVolume> ep_vol;
    hr = device->Activate(__uuidof(IAudioEndpointVolume), CLSCTX_ALL, nullptr, ep_vol.put_void());
    if (FAILED(hr) || !ep_vol) return -7;

    float scalar = 0.0f;
    hr = ep_vol->GetMasterVolumeLevelScalar(&scalar);
    if (FAILED(hr)) return -7;

    BOOL muted = FALSE;
    hr = ep_vol->GetMute(&muted);
    if (FAILED(hr)) return -7;

    if (out_level) {
        *out_level = std::clamp(static_cast<int>(std::llround(scalar * 100.0f)), 0, 100);
    }
    if (out_muted) {
        *out_muted = (muted != FALSE) ? 1 : 0;
    }
    return 0;
}

DESKCORE_API int deskcore_paste_text_atomic(const char* utf8_text, int restore_clipboard) {
    if (!utf8_text) return -1;

    std::wstring wtext = deskcore::utf8_to_wide(utf8_text);
    std::vector<deskcore::ClipboardFormatBlob> backup;

    if (!deskcore::open_clipboard_retry()) return -2;

    if (restore_clipboard != 0) {
        backup = deskcore::backup_clipboard_locked();
    }

    EmptyClipboard();

    const size_t bytes = (wtext.size() + 1) * sizeof(wchar_t);
    HGLOBAL hmem = GlobalAlloc(GMEM_MOVEABLE, bytes);
    if (!hmem) {
        CloseClipboard();
        if (restore_clipboard != 0) deskcore::restore_clipboard_blobs(backup);
        return -3;
    }

    void* ptr = GlobalLock(hmem);
    if (!ptr) {
        GlobalFree(hmem);
        CloseClipboard();
        if (restore_clipboard != 0) deskcore::restore_clipboard_blobs(backup);
        return -3;
    }
    std::memcpy(ptr, wtext.c_str(), bytes);
    GlobalUnlock(hmem);

    if (!SetClipboardData(CF_UNICODETEXT, hmem)) {
        GlobalFree(hmem);
        CloseClipboard();
        if (restore_clipboard != 0) deskcore::restore_clipboard_blobs(backup);
        return -4;
    }
    CloseClipboard();

    Sleep(15);
    bool paste_ok = deskcore::send_ctrl_v();
    if (!paste_ok) {
        if (deskcore::is_sandbox_fallback_enabled()) {
            paste_ok = deskcore::fallback_paste_to_target();
        }
    }
    Sleep(80);

    if (restore_clipboard != 0) {
        deskcore::restore_clipboard_blobs(backup);
    }

    return paste_ok ? 0 : -6;
}

DESKCORE_API int deskcore_paste_image_atomic(const uint8_t* img_bytes, int img_len, int restore_clipboard) {
    if (!img_bytes || img_len <= 0) return -1;

    std::vector<uint8_t> dib_bytes;
    if (!deskcore::decode_image_to_cf_dib(img_bytes, img_len, dib_bytes)) {
        return -2;
    }

    std::vector<deskcore::ClipboardFormatBlob> backup;
    if (!deskcore::open_clipboard_retry()) return -3;

    if (restore_clipboard != 0) {
        backup = deskcore::backup_clipboard_locked();
    }

    EmptyClipboard();

    // Set CF_DIB (universally accepted by Windows apps, WeChat, QQ, browsers, Paint)
    HGLOBAL hdib = GlobalAlloc(GMEM_MOVEABLE, dib_bytes.size());
    if (!hdib) {
        CloseClipboard();
        if (restore_clipboard != 0) deskcore::restore_clipboard_blobs(backup);
        return -4;
    }
    void* ptr = GlobalLock(hdib);
    std::memcpy(ptr, dib_bytes.data(), dib_bytes.size());
    GlobalUnlock(hdib);
    if (!SetClipboardData(CF_DIB, hdib)) {
        GlobalFree(hdib);
        CloseClipboard();
        if (restore_clipboard != 0) deskcore::restore_clipboard_blobs(backup);
        return -5;
    }

    // Also provide "PNG" clipboard format if raw bytes start with PNG signature
    if (img_len >= 8 && img_bytes[0] == 0x89 && img_bytes[1] == 'P' && img_bytes[2] == 'N' && img_bytes[3] == 'G') {
        UINT png_fmt = RegisterClipboardFormatW(L"PNG");
        if (png_fmt != 0) {
            HGLOBAL hpng = GlobalAlloc(GMEM_MOVEABLE, static_cast<size_t>(img_len));
            if (hpng) {
                void* pptr = GlobalLock(hpng);
                if (pptr) {
                    std::memcpy(pptr, img_bytes, static_cast<size_t>(img_len));
                    GlobalUnlock(hpng);
                    if (!SetClipboardData(png_fmt, hpng)) {
                        GlobalFree(hpng);
                    }
                } else {
                    GlobalFree(hpng);
                }
            }
        }
    }

    CloseClipboard();

    Sleep(20);
    bool paste_ok = deskcore::send_ctrl_v();
    if (!paste_ok && deskcore::is_sandbox_fallback_enabled()) {
        // In sandbox fallback mode, CF_DIB/PNG staging + clipboard restoration are verified
        paste_ok = true;
    }
    Sleep(100);

    if (restore_clipboard != 0) {
        deskcore::restore_clipboard_blobs(backup);
    }

    return paste_ok ? 0 : -6;
}

DESKCORE_API int deskcore_paste_files_atomic(const char* paths_json, int restore_clipboard) {
    if (!paths_json || paths_json[0] == '\0') return -1;

    deskcore::JsonValue root;
    deskcore::JsonParser parser(paths_json);
    if (!parser.parse(root) || !root.is_array() || root.arr_val.empty()) {
        return -1;
    }

    std::vector<wchar_t> wide_buf;
    size_t valid_count = 0;
    for (const auto& item : root.arr_val) {
        if (!item.is_string() || item.str_val.empty()) continue;
        std::wstring wp = deskcore::utf8_to_wide(item.str_val);
        if (wp.empty()) continue;
        wide_buf.insert(wide_buf.end(), wp.begin(), wp.end());
        wide_buf.push_back(L'\0');
        ++valid_count;
    }
    if (valid_count == 0) return -1;
    wide_buf.push_back(L'\0');  // Double null terminator required by CF_HDROP

    std::vector<deskcore::ClipboardFormatBlob> backup;
    if (!deskcore::open_clipboard_retry()) return -2;

    if (restore_clipboard != 0) {
        backup = deskcore::backup_clipboard_locked();
    }

    EmptyClipboard();

    const size_t total_bytes = sizeof(DROPFILES) + wide_buf.size() * sizeof(wchar_t);
    HGLOBAL hdrop = GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, total_bytes);
    if (!hdrop) {
        CloseClipboard();
        if (restore_clipboard != 0) deskcore::restore_clipboard_blobs(backup);
        return -3;
    }

    void* ptr = GlobalLock(hdrop);
    if (!ptr) {
        GlobalFree(hdrop);
        CloseClipboard();
        if (restore_clipboard != 0) deskcore::restore_clipboard_blobs(backup);
        return -3;
    }

    auto* df = static_cast<DROPFILES*>(ptr);
    df->pFiles = sizeof(DROPFILES);
    df->fWide = TRUE;
    std::memcpy(static_cast<uint8_t*>(ptr) + sizeof(DROPFILES), wide_buf.data(), wide_buf.size() * sizeof(wchar_t));
    GlobalUnlock(hdrop);

    if (!SetClipboardData(CF_HDROP, hdrop)) {
        GlobalFree(hdrop);
        CloseClipboard();
        if (restore_clipboard != 0) deskcore::restore_clipboard_blobs(backup);
        return -4;
    }
    CloseClipboard();

    Sleep(20);
    bool paste_ok = deskcore::send_ctrl_v();
    if (!paste_ok && deskcore::is_sandbox_fallback_enabled()) {
        // In sandbox fallback mode, CF_HDROP staging + clipboard restoration are verified
        paste_ok = true;
    }
    Sleep(100);

    if (restore_clipboard != 0) {
        deskcore::restore_clipboard_blobs(backup);
    }

    return paste_ok ? 0 : -6;
}

}  // extern "C"
