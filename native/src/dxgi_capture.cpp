#include "deskcore_api.h"
#include "deskcore_internal.h"

#include <d3d11.h>
#include <dwmapi.h>
#include <dxgi1_2.h>
#include <emmintrin.h>
#include <wincodec.h>

#include <algorithm>
#include <chrono>
#include <cstring>
#include <cwchar>
#include <mutex>
#include <sstream>
#include <string>
#include <vector>

namespace deskcore {

namespace {

enum class DxgiPolicy { disabled, integrated_only, allow_discrete };

template <size_t N>
bool environment_equals(const wchar_t* name, const wchar_t (&expected)[N]) {
    wchar_t value[N];
    return GetEnvironmentVariableW(name, value, N) == N - 1 && std::wcscmp(value, expected) == 0;
}

DxgiPolicy capture_policy() {
    if (!environment_equals(L"DESKCORE_CAPTURE_BACKEND", L"dxgi")) return DxgiPolicy::disabled;
    return environment_equals(L"DESKCORE_ALLOW_DGPU_DXGI", L"1")
        ? DxgiPolicy::allow_discrete : DxgiPolicy::integrated_only;
}

struct DxgiSession {
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<IDXGIOutputDuplication> duplication;
    ComPtr<ID3D11Texture2D> staging;
    RECT desktop_rect{0, 0, 0, 0};
    int width = 0;
    int height = 0;
    DxgiPolicy policy = DxgiPolicy::disabled;
    bool available = false;
    std::vector<uint8_t> last_bgra;
    bool has_last_frame = false;

    void reset() {
        staging.reset();
        duplication.reset();
        context.reset();
        device.reset();
        desktop_rect = {0, 0, 0, 0};
        width = 0;
        height = 0;
        available = false;
        policy = DxgiPolicy::disabled;
        has_last_frame = false;
        last_bgra.clear();
    }
};

std::mutex g_capture_mutex;
DxgiSession g_dxgi;

struct SomBox {
    int id = 0;
    RECT rect{0, 0, 0, 0};
    COLORREF color = RGB(229, 57, 53);  // High-contrast crimson red default
};

COLORREF parse_box_color(const std::string& name) {
    if (name == "red" || name == "danger") return RGB(229, 57, 53);
    if (name == "green" || name == "safe") return RGB(0, 185, 76);
    if (name == "blue" || name == "info") return RGB(30, 136, 229);
    if (name == "amber" || name == "orange" || name == "warn") return RGB(245, 124, 0);
    if (name == "purple") return RGB(142, 36, 170);
    return RGB(229, 57, 53);
}

std::vector<SomBox> parse_som_boxes(const char* boxes_json) {
    std::vector<SomBox> boxes;
    if (!boxes_json || boxes_json[0] == '\0') return boxes;

    JsonValue root;
    JsonParser parser(boxes_json);
    if (!parser.parse(root) || !root.is_array()) {
        return boxes;
    }

    for (const auto& item : root.arr_val) {
        if (!item.is_object()) continue;
        const auto* rect_v = item.get("rect");
        if (!rect_v || !rect_v->is_array() || rect_v->arr_val.size() < 4) continue;
        SomBox b;
        b.id = item.get_int("id", 0);
        b.rect.left = static_cast<LONG>(std::llround(rect_v->arr_val[0].num_val));
        b.rect.top = static_cast<LONG>(std::llround(rect_v->arr_val[1].num_val));
        b.rect.right = static_cast<LONG>(std::llround(rect_v->arr_val[2].num_val));
        b.rect.bottom = static_cast<LONG>(std::llround(rect_v->arr_val[3].num_val));
        std::string color_str = item.get_string("color", "red");
        b.color = parse_box_color(color_str);
        if (b.rect.right > b.rect.left && b.rect.bottom > b.rect.top) {
            boxes.push_back(b);
        }
    }
    return boxes;
}

bool init_dxgi_locked(DxgiPolicy policy) {
    g_dxgi.reset();
    g_dxgi.policy = policy;
    if (policy == DxgiPolicy::disabled) return false;

    ComPtr<IDXGIFactory1> factory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), factory.put_void());
    if (FAILED(hr) || !factory) {
        return false;
    }

    // Enumerate all DXGI adapters and their outputs (handles Optimus dual-GPU laptops).
    for (UINT a = 0;; ++a) {
        ComPtr<IDXGIAdapter1> adapter;
        hr = factory->EnumAdapters1(a, adapter.put());
        if (hr == DXGI_ERROR_NOT_FOUND) break;
        if (FAILED(hr) || !adapter) continue;

        DXGI_ADAPTER_DESC1 adapter_desc{};
        if (FAILED(adapter->GetDesc1(&adapter_desc)) || (adapter_desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE)) {
            continue;
        }
        const bool discrete = adapter_desc.VendorId == 0x10DE || adapter_desc.DedicatedVideoMemory > (1ULL << 30);
        if (discrete && policy != DxgiPolicy::allow_discrete) continue;

        for (UINT o = 0;; ++o) {
            ComPtr<IDXGIOutput> output;
            hr = adapter->EnumOutputs(o, output.put());
            if (hr == DXGI_ERROR_NOT_FOUND) break;
            if (FAILED(hr) || !output) continue;

            DXGI_OUTPUT_DESC desc{};
            if (FAILED(output->GetDesc(&desc)) || !desc.AttachedToDesktop) {
                continue;
            }

            // Prefer primary monitor containing (0, 0).
            bool is_primary = (desc.DesktopCoordinates.left <= 0 && desc.DesktopCoordinates.right > 0 &&
                               desc.DesktopCoordinates.top <= 0 && desc.DesktopCoordinates.bottom > 0);
            if (!is_primary && o > 0) {
                continue;
            }

            ComPtr<IDXGIOutput1> output1;
            hr = output->QueryInterface(__uuidof(IDXGIOutput1), output1.put_void());
            if (FAILED(hr) || !output1) continue;

            D3D_FEATURE_LEVEL feature_levels[] = {
                D3D_FEATURE_LEVEL_11_1,
                D3D_FEATURE_LEVEL_11_0,
                D3D_FEATURE_LEVEL_10_1,
                D3D_FEATURE_LEVEL_10_0
            };
            D3D_FEATURE_LEVEL obtained{};
            ComPtr<ID3D11Device> dev;
            ComPtr<ID3D11DeviceContext> ctx;
            hr = D3D11CreateDevice(
                adapter.get(),
                D3D_DRIVER_TYPE_UNKNOWN,
                nullptr,
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                feature_levels,
                static_cast<UINT>(sizeof(feature_levels) / sizeof(feature_levels[0])),
                D3D11_SDK_VERSION,
                dev.put(),
                &obtained,
                ctx.put()
            );
            if (FAILED(hr) || !dev || !ctx) continue;

            ComPtr<IDXGIOutputDuplication> dup;
            hr = output1->DuplicateOutput(dev.get(), dup.put());
            if (FAILED(hr) || !dup) {
                continue;
            }

            int w = desc.DesktopCoordinates.right - desc.DesktopCoordinates.left;
            int h = desc.DesktopCoordinates.bottom - desc.DesktopCoordinates.top;
            if (w <= 0 || h <= 0) continue;

            D3D11_TEXTURE2D_DESC td{};
            td.Width = static_cast<UINT>(w);
            td.Height = static_cast<UINT>(h);
            td.MipLevels = 1;
            td.ArraySize = 1;
            td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
            td.SampleDesc.Count = 1;
            td.Usage = D3D11_USAGE_STAGING;
            td.CPUAccessFlags = D3D11_CPU_ACCESS_READ;

            ComPtr<ID3D11Texture2D> staging;
            hr = dev->CreateTexture2D(&td, nullptr, staging.put());
            if (FAILED(hr) || !staging) continue;

            g_dxgi.device = std::move(dev);
            g_dxgi.context = std::move(ctx);
            g_dxgi.duplication = std::move(dup);
            g_dxgi.staging = std::move(staging);
            g_dxgi.desktop_rect = desc.DesktopCoordinates;
            g_dxgi.width = w;
            g_dxgi.height = h;
            g_dxgi.available = true;
            g_dxgi.has_last_frame = false;
            g_dxgi.last_bgra.resize(static_cast<size_t>(w) * static_cast<size_t>(h) * 4);
            return true;
        }
    }

    return false;
}

// Acquire full-output BGRA frame from DXGI; returns true if g_dxgi.last_bgra holds valid fresh/cached pixels.
bool acquire_dxgi_frame_locked(UINT wait_budget_ms) {
    const DxgiPolicy policy = capture_policy();
    if (policy != g_dxgi.policy) {
        init_dxgi_locked(policy);
    }
    if (!g_dxgi.available || !g_dxgi.duplication) {
        return false;
    }

    const UINT total_budget = g_dxgi.has_last_frame ? wait_budget_ms : 80;
    auto t_start = std::chrono::steady_clock::now();

    for (int attempt = 0; attempt < 3; ++attempt) {
        UINT remaining = total_budget;
        if (attempt > 0) {
            double spent = elapsed_ms(t_start);
            if (spent >= static_cast<double>(total_budget)) {
                remaining = 0;
            } else {
                remaining = static_cast<UINT>(static_cast<double>(total_budget) - spent);
            }
        }

        DXGI_OUTDUPL_FRAME_INFO frame_info{};
        ComPtr<IDXGIResource> resource;
        HRESULT hr = g_dxgi.duplication->AcquireNextFrame(remaining, &frame_info, resource.put());

        if (hr == DXGI_ERROR_WAIT_TIMEOUT) {
            // Desktop has not changed within wait budget; serve cached frame if available.
            return g_dxgi.has_last_frame;
        }

        if (hr == DXGI_ERROR_ACCESS_LOST || hr == DXGI_ERROR_INVALID_CALL) {
            // Desktop switch / mode change: try one re-init.
            if (!init_dxgi_locked(policy)) {
                return false;
            }
            hr = g_dxgi.duplication->AcquireNextFrame(80, &frame_info, resource.put());
            if (FAILED(hr)) {
                return false;
            }
        } else if (FAILED(hr)) {
            return false;
        }

        // Skip cursor-only metadata frames (LastPresentTime == 0) when we already have a cached frame
        if (frame_info.LastPresentTime.QuadPart == 0 && g_dxgi.has_last_frame) {
            g_dxgi.duplication->ReleaseFrame();
            continue;
        }

        ComPtr<ID3D11Texture2D> desktop_tex;
        hr = resource->QueryInterface(__uuidof(ID3D11Texture2D), desktop_tex.put_void());
        if (SUCCEEDED(hr) && desktop_tex) {
            g_dxgi.context->CopyResource(g_dxgi.staging.get(), desktop_tex.get());
            D3D11_MAPPED_SUBRESOURCE mapped{};
            hr = g_dxgi.context->Map(g_dxgi.staging.get(), 0, D3D11_MAP_READ, 0, &mapped);
            if (SUCCEEDED(hr)) {
                const int row_bytes = g_dxgi.width * 4;
                const auto* src = static_cast<const uint8_t*>(mapped.pData);
                uint8_t* dst = g_dxgi.last_bgra.data();
                for (int y = 0; y < g_dxgi.height; ++y) {
                    std::memcpy(dst + static_cast<size_t>(y) * row_bytes,
                                src + static_cast<size_t>(y) * mapped.RowPitch,
                                row_bytes);
                }
                g_dxgi.context->Unmap(g_dxgi.staging.get(), 0);
                g_dxgi.has_last_frame = true;
            }
        }

        g_dxgi.duplication->ReleaseFrame();
        return g_dxgi.has_last_frame;
    }

    return g_dxgi.has_last_frame;
}

RECT resolve_capture_rect(int64_t target_hwnd) {
    RECT r{0, 0, 0, 0};
    if (target_hwnd != 0) {
        HWND h = reinterpret_cast<HWND>(static_cast<intptr_t>(target_hwnd));
        if (IsWindow(h)) {
            HRESULT hr = DwmGetWindowAttribute(h, DWMWA_EXTENDED_FRAME_BOUNDS, &r, sizeof(r));
            if (FAILED(hr) || r.right <= r.left || r.bottom <= r.top) {
                GetWindowRect(h, &r);
            }
            if (r.right > r.left && r.bottom > r.top) {
                return r;
            }
        }
    }
    int sw = GetSystemMetrics(SM_CXSCREEN);
    int sh = GetSystemMetrics(SM_CYSCREEN);
    r.left = 0;
    r.top = 0;
    r.right = (sw > 0) ? sw : 1920;
    r.bottom = (sh > 0) ? sh : 1080;
    return r;
}

#ifndef PW_RENDERFULLCONTENT
#define PW_RENDERFULLCONTENT 0x00000002
#endif

struct PrintWindowListCtx {
    std::vector<HWND> windows;
};

BOOL CALLBACK collect_visible_windows_proc(HWND hwnd, LPARAM lp) {
    auto* ctx = reinterpret_cast<PrintWindowListCtx*>(lp);
    if (!IsWindowVisible(hwnd) || IsIconic(hwnd)) return TRUE;
    DWORD cloaked = 0;
    if (SUCCEEDED(DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, &cloaked, sizeof(cloaked))) && cloaked != 0) {
        return TRUE;
    }
    RECT r{};
    if (!GetWindowRect(hwnd, &r) || (r.right - r.left) < 4 || (r.bottom - r.top) < 4) return TRUE;
    ctx->windows.push_back(hwnd);
    return TRUE;
}

bool capture_via_printwindow(
    int64_t target_hwnd,
    const RECT& req_rect,
    std::vector<uint8_t>& out_bgra,
    int out_w,
    int out_h
) {
    HDC screen_dc = GetDC(nullptr);
    if (!screen_dc) return false;
    HDC canvas_dc = CreateCompatibleDC(screen_dc);
    if (!canvas_dc) {
        ReleaseDC(nullptr, screen_dc);
        return false;
    }

    BITMAPINFO bmi{};
    bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    bmi.bmiHeader.biWidth = out_w;
    bmi.bmiHeader.biHeight = -out_h;  // top-down DIB
    bmi.bmiHeader.biPlanes = 1;
    bmi.bmiHeader.biBitCount = 32;
    bmi.bmiHeader.biCompression = BI_RGB;

    void* canvas_bits = nullptr;
    HBITMAP canvas_dib = CreateDIBSection(screen_dc, &bmi, DIB_RGB_COLORS, &canvas_bits, nullptr, 0);
    if (!canvas_dib || !canvas_bits) {
        if (canvas_dib) DeleteObject(canvas_dib);
        DeleteDC(canvas_dc);
        ReleaseDC(nullptr, screen_dc);
        return false;
    }

    HGDIOBJ old_canvas_bmp = SelectObject(canvas_dc, canvas_dib);
    // Neutral dark slate background for isolated desktop canvas
    RECT fill_r{0, 0, out_w, out_h};
    HBRUSH bg_br = CreateSolidBrush(RGB(28, 32, 38));
    FillRect(canvas_dc, &fill_r, bg_br);
    DeleteObject(bg_br);

    auto render_hwnd_onto_canvas = [&](HWND h) -> bool {
        RECT wr{};
        if (!GetWindowRect(h, &wr)) return false;
        int ww = wr.right - wr.left;
        int wh = wr.bottom - wr.top;
        if (ww <= 0 || wh <= 0) return false;

        HDC win_dc = CreateCompatibleDC(screen_dc);
        if (!win_dc) return false;
        BITMAPINFO wbmi{};
        wbmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        wbmi.bmiHeader.biWidth = ww;
        wbmi.bmiHeader.biHeight = -wh;
        wbmi.bmiHeader.biPlanes = 1;
        wbmi.bmiHeader.biBitCount = 32;
        wbmi.bmiHeader.biCompression = BI_RGB;
        void* wbits = nullptr;
        HBITMAP wdib = CreateDIBSection(screen_dc, &wbmi, DIB_RGB_COLORS, &wbits, nullptr, 0);
        if (!wdib || !wbits) {
            if (wdib) DeleteObject(wdib);
            DeleteDC(win_dc);
            return false;
        }
        HGDIOBJ old_wbmp = SelectObject(win_dc, wdib);
        BOOL pw_ok = PrintWindow(h, win_dc, PW_RENDERFULLCONTENT);
        if (!pw_ok) {
            pw_ok = PrintWindow(h, win_dc, 0);
        }
        if (pw_ok) {
            int dx = wr.left - req_rect.left;
            int dy = wr.top - req_rect.top;
            BitBlt(canvas_dc, dx, dy, ww, wh, win_dc, 0, 0, SRCCOPY);
        }
        SelectObject(win_dc, old_wbmp);
        DeleteObject(wdib);
        DeleteDC(win_dc);
        return pw_ok != FALSE;
    };

    bool any_ok = false;
    if (target_hwnd != 0) {
        HWND h = reinterpret_cast<HWND>(static_cast<intptr_t>(target_hwnd));
        if (IsWindow(h)) {
            any_ok = render_hwnd_onto_canvas(h);
        }
    } else {
        PrintWindowListCtx ctx;
        EnumWindows(collect_visible_windows_proc, reinterpret_cast<LPARAM>(&ctx));
        // Paint bottom-to-top Z-order so foreground windows sit on top
        for (auto it = ctx.windows.rbegin(); it != ctx.windows.rend(); ++it) {
            if (render_hwnd_onto_canvas(*it)) {
                any_ok = true;
            }
        }
        // Even an empty isolated desktop has a valid clean canvas
        if (ctx.windows.empty()) any_ok = true;
    }

    if (any_ok) {
        GdiFlush();
        out_bgra.resize(static_cast<size_t>(out_w) * static_cast<size_t>(out_h) * 4);
        std::memcpy(out_bgra.data(), canvas_bits, out_bgra.size());
        for (size_t i = 3; i < out_bgra.size(); i += 4) {
            out_bgra[i] = 255;
        }
    }

    SelectObject(canvas_dc, old_canvas_bmp);
    DeleteObject(canvas_dib);
    DeleteDC(canvas_dc);
    ReleaseDC(nullptr, screen_dc);
    return any_ok;
}

// CPU DIB capture: BitBlt including layered windows, then PrintWindow on isolated desktops.
// Only an explicit DXGI policy can create a D3D device before these fallbacks.
bool capture_region_bgra_locked(
    int64_t target_hwnd,
    const RECT& req_rect,
    std::vector<uint8_t>& out_bgra,
    int& out_w,
    int& out_h,
    std::string& out_backend,
    UINT dxgi_wait_ms = 35
) {
    out_w = req_rect.right - req_rect.left;
    out_h = req_rect.bottom - req_rect.top;
    if (out_w <= 0 || out_h <= 0) return false;

    // Optional desktop duplication, if the requested rect lies inside the duplicated output.
    if (acquire_dxgi_frame_locked(dxgi_wait_ms)) {
        const RECT& dr = g_dxgi.desktop_rect;
        if (req_rect.left >= dr.left && req_rect.top >= dr.top &&
            req_rect.right <= dr.right && req_rect.bottom <= dr.bottom) {
            out_bgra.resize(static_cast<size_t>(out_w) * static_cast<size_t>(out_h) * 4);
            const int src_stride = g_dxgi.width * 4;
            const int dst_stride = out_w * 4;
            const int off_x = (req_rect.left - dr.left) * 4;
            const int off_y = req_rect.top - dr.top;
            for (int y = 0; y < out_h; ++y) {
                std::memcpy(
                    out_bgra.data() + static_cast<size_t>(y) * dst_stride,
                    g_dxgi.last_bgra.data() + static_cast<size_t>(off_y + y) * src_stride + off_x,
                    dst_stride
                );
            }
            out_backend = "dxgi";
            return true;
        }
    }

    // Default host path, including DWM menus and dialogs.
    HDC screen_dc = GetDC(nullptr);
    if (screen_dc) {
        HDC mem_dc = CreateCompatibleDC(screen_dc);
        if (mem_dc) {
            BITMAPINFO bmi{};
            bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
            bmi.bmiHeader.biWidth = out_w;
            bmi.bmiHeader.biHeight = -out_h;  // top-down DIB
            bmi.bmiHeader.biPlanes = 1;
            bmi.bmiHeader.biBitCount = 32;
            bmi.bmiHeader.biCompression = BI_RGB;

            void* bits = nullptr;
            HBITMAP dib = CreateDIBSection(screen_dc, &bmi, DIB_RGB_COLORS, &bits, nullptr, 0);
            if (dib && bits) {
                HGDIOBJ old_obj = SelectObject(mem_dc, dib);
                BOOL ok = BitBlt(mem_dc, 0, 0, out_w, out_h, screen_dc, req_rect.left, req_rect.top,
                                 SRCCOPY | CAPTUREBLT);
                if (ok) {
                    GdiFlush();
                    out_bgra.resize(static_cast<size_t>(out_w) * static_cast<size_t>(out_h) * 4);
                    std::memcpy(out_bgra.data(), bits, out_bgra.size());
                    for (size_t i = 3; i < out_bgra.size(); i += 4) {
                        out_bgra[i] = 255;
                    }
                    out_backend = "gdi";
                    SelectObject(mem_dc, old_obj);
                    DeleteObject(dib);
                    DeleteDC(mem_dc);
                    ReleaseDC(nullptr, screen_dc);
                    return true;
                }
                SelectObject(mem_dc, old_obj);
            }
            if (dib) DeleteObject(dib);
            DeleteDC(mem_dc);
        }
        ReleaseDC(nullptr, screen_dc);
    }

    // PrintWindow fallback for isolated / non-active Windows desktops.
    if (capture_via_printwindow(target_hwnd, req_rect, out_bgra, out_w, out_h)) {
        out_backend = "gdi_printwindow";
        return true;
    }

    return false;
}

// Render high-contrast Set-of-Mark (SoM) bounding boxes and [id] badges onto BGRA buffer.
void draw_som_boxes(
    std::vector<uint8_t>& bgra,
    int width,
    int height,
    int origin_x,
    int origin_y,
    const std::vector<SomBox>& boxes
) {
    if (boxes.empty() || width <= 0 || height <= 0) return;

    HDC screen_dc = GetDC(nullptr);
    HDC mem_dc = CreateCompatibleDC(screen_dc);
    BITMAPINFO bmi{};
    bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    bmi.bmiHeader.biWidth = width;
    bmi.bmiHeader.biHeight = -height;  // top-down
    bmi.bmiHeader.biPlanes = 1;
    bmi.bmiHeader.biBitCount = 32;
    bmi.bmiHeader.biCompression = BI_RGB;

    void* bits = nullptr;
    HBITMAP dib = CreateDIBSection(screen_dc, &bmi, DIB_RGB_COLORS, &bits, nullptr, 0);
    if (!dib || !bits) {
        if (dib) DeleteObject(dib);
        if (mem_dc) DeleteDC(mem_dc);
        if (screen_dc) ReleaseDC(nullptr, screen_dc);
        return;
    }

    std::memcpy(bits, bgra.data(), static_cast<size_t>(width) * static_cast<size_t>(height) * 4);
    HGDIOBJ old_bmp = SelectObject(mem_dc, dib);

    HFONT font = CreateFontW(
        -15, 0, 0, 0, FW_BOLD, FALSE, FALSE, FALSE,
        DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
        ANTIALIASED_QUALITY, DEFAULT_PITCH | FF_SWISS, L"Segoe UI"
    );
    HGDIOBJ old_font = SelectObject(mem_dc, font);
    SetBkMode(mem_dc, TRANSPARENT);

    for (const auto& box : boxes) {
        int x1 = std::clamp(static_cast<int>(box.rect.left) - origin_x, 0, width - 1);
        int y1 = std::clamp(static_cast<int>(box.rect.top) - origin_y, 0, height - 1);
        int x2 = std::clamp(static_cast<int>(box.rect.right) - origin_x, 0, width - 1);
        int y2 = std::clamp(static_cast<int>(box.rect.bottom) - origin_y, 0, height - 1);
        if (x2 - x1 < 2 || y2 - y1 < 2) continue;

        // Crisp 3px border (outer dark contrast halo + 2px vivid box)
        HPEN halo_pen = CreatePen(PS_SOLID, 4, RGB(16, 16, 16));
        HPEN box_pen = CreatePen(PS_SOLID, 2, box.color);
        HGDIOBJ old_brush = SelectObject(mem_dc, GetStockObject(NULL_BRUSH));

        HGDIOBJ old_pen = SelectObject(mem_dc, halo_pen);
        Rectangle(mem_dc, x1, y1, x2, y2);
        SelectObject(mem_dc, box_pen);
        Rectangle(mem_dc, x1, y1, x2, y2);

        SelectObject(mem_dc, old_pen);
        SelectObject(mem_dc, old_brush);
        DeleteObject(halo_pen);
        DeleteObject(box_pen);

        // Draw high-contrast badge [id] at top-left corner of box
        std::wstring label = std::to_wstring(box.id);
        SIZE text_sz{};
        GetTextExtentPoint32W(mem_dc, label.c_str(), static_cast<int>(label.size()), &text_sz);
        int pad_x = 5;
        int pad_y = 2;
        int badge_w = text_sz.cx + pad_x * 2;
        int badge_h = text_sz.cy + pad_y * 2;

        int bx1 = x1;
        int by1 = (y1 >= badge_h) ? (y1 - badge_h) : y1;
        if (bx1 + badge_w > width) bx1 = std::max(0, width - badge_w);
        if (by1 + badge_h > height) by1 = std::max(0, height - badge_h);

        RECT badge_rect{bx1, by1, bx1 + badge_w, by1 + badge_h};
        HBRUSH badge_brush = CreateSolidBrush(box.color);
        FillRect(mem_dc, &badge_rect, badge_brush);
        DeleteObject(badge_brush);

        // Thin white inner frame around badge for readability on dark themes
        HBRUSH border_brush = CreateSolidBrush(RGB(255, 255, 255));
        FrameRect(mem_dc, &badge_rect, border_brush);
        DeleteObject(border_brush);

        SetTextColor(mem_dc, RGB(255, 255, 255));
        DrawTextW(mem_dc, label.c_str(), static_cast<int>(label.size()), &badge_rect,
                  DT_CENTER | DT_VCENTER | DT_SINGLELINE);
    }

    std::memcpy(bgra.data(), bits, static_cast<size_t>(width) * static_cast<size_t>(height) * 4);
    for (size_t i = 3; i < bgra.size(); i += 4) {
        bgra[i] = 255;
    }

    SelectObject(mem_dc, old_font);
    DeleteObject(font);
    SelectObject(mem_dc, old_bmp);
    DeleteObject(dib);
    DeleteDC(mem_dc);
    ReleaseDC(nullptr, screen_dc);
}

// Encode BGRA buffer to JPEG / PNG via Windows Imaging Component (WIC).
bool encode_bgra_wic(
    const std::vector<uint8_t>& bgra,
    int width,
    int height,
    const std::string& format,
    int quality,
    std::vector<uint8_t>& out_encoded
) {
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

    ComPtr<IStream> stream;
    hr = CreateStreamOnHGlobal(nullptr, TRUE, stream.put());
    if (FAILED(hr) || !stream) return false;

    GUID container_guid = GUID_ContainerFormatJpeg;
    bool is_jpeg = true;
    if (format == "png" || format == "PNG") {
        container_guid = GUID_ContainerFormatPng;
        is_jpeg = false;
    } else if (format == "jpeg" || format == "jpg" || format == "JPEG" || format == "JPG") {
        container_guid = GUID_ContainerFormatJpeg;
        is_jpeg = true;
    } else if (format == "webp" || format == "WEBP") {
        // Fallback to JPEG if system lacks WIC WebP encoder
        container_guid = GUID_ContainerFormatJpeg;
        is_jpeg = true;
    }

    ComPtr<IWICBitmapEncoder> encoder;
    hr = factory->CreateEncoder(container_guid, nullptr, encoder.put());
    if (FAILED(hr) || !encoder) return false;

    hr = encoder->Initialize(stream.get(), WICBitmapEncoderNoCache);
    if (FAILED(hr)) return false;

    ComPtr<IWICBitmapFrameEncode> frame;
    ComPtr<IPropertyBag2> props;
    hr = encoder->CreateNewFrame(frame.put(), props.put());
    if (FAILED(hr) || !frame) return false;

    if (is_jpeg && props) {
        PROPBAG2 opt{};
        opt.pstrName = const_cast<LPOLESTR>(L"ImageQuality");
        VARIANT var;
        VariantInit(&var);
        var.vt = VT_R4;
        var.fltVal = static_cast<float>(std::clamp(quality, 1, 100)) / 100.0f;
        props->Write(1, &opt, &var);
    }

    hr = frame->Initialize(props.get());
    if (FAILED(hr)) return false;

    hr = frame->SetSize(static_cast<UINT>(width), static_cast<UINT>(height));
    if (FAILED(hr)) return false;

    if (is_jpeg) {
        WICPixelFormatGUID pix_fmt = GUID_WICPixelFormat24bppBGR;
        hr = frame->SetPixelFormat(&pix_fmt);
        if (FAILED(hr)) return false;

        const UINT stride = static_cast<UINT>(width * 3);
        std::vector<uint8_t> bgr(static_cast<size_t>(stride) * static_cast<size_t>(height));
        const uint8_t* src = bgra.data();
        uint8_t* dst = bgr.data();
        const size_t total_px = static_cast<size_t>(width) * static_cast<size_t>(height);
        for (size_t i = 0; i < total_px; ++i) {
            dst[0] = src[0];
            dst[1] = src[1];
            dst[2] = src[2];
            src += 4;
            dst += 3;
        }
        hr = frame->WritePixels(static_cast<UINT>(height), stride, static_cast<UINT>(bgr.size()), bgr.data());
    } else {
        WICPixelFormatGUID pix_fmt = GUID_WICPixelFormat32bppBGRA;
        hr = frame->SetPixelFormat(&pix_fmt);
        if (FAILED(hr)) return false;

        const UINT stride = static_cast<UINT>(width * 4);
        hr = frame->WritePixels(
            static_cast<UINT>(height),
            stride,
            static_cast<UINT>(bgra.size()),
            const_cast<BYTE*>(bgra.data())
        );
    }

    if (FAILED(hr)) return false;
    hr = frame->Commit();
    if (FAILED(hr)) return false;
    hr = encoder->Commit();
    if (FAILED(hr)) return false;

    HGLOBAL hglobal = nullptr;
    hr = GetHGlobalFromStream(stream.get(), &hglobal);
    if (FAILED(hr) || !hglobal) return false;

    STATSTG stat{};
    hr = stream->Stat(&stat, STATFLAG_NONAME);
    if (FAILED(hr)) return false;

    const size_t byte_len = static_cast<size_t>(stat.cbSize.QuadPart);
    void* locked = GlobalLock(hglobal);
    if (!locked) return false;
    out_encoded.resize(byte_len);
    std::memcpy(out_encoded.data(), locked, byte_len);
    GlobalUnlock(hglobal);
    return !out_encoded.empty();
}

// Fast 320x200 grayscale downsample from BGRA
constexpr int kSampleW = 320;
constexpr int kSampleH = 200;
constexpr size_t kSampleSize = kSampleW * kSampleH;  // 64,000 bytes (multiple of 16)

void downsample_gray_320x200(const std::vector<uint8_t>& bgra, int w, int h, uint8_t* out_gray) {
    for (int y = 0; y < kSampleH; ++y) {
        const int sy = (y * h) / kSampleH;
        const uint8_t* row = bgra.data() + static_cast<size_t>(sy) * static_cast<size_t>(w) * 4;
        uint8_t* dst = out_gray + y * kSampleW;
        for (int x = 0; x < kSampleW; ++x) {
            const int sx = (x * w) / kSampleW;
            const uint8_t* p = row + sx * 4;
            // Fast BT.601 integer luminance: (29*B + 150*G + 77*R) >> 8
            dst[x] = static_cast<uint8_t>((29u * p[0] + 150u * p[1] + 77u * p[2]) >> 8);
        }
    }
}

// SSE2 SIMD Mean Absolute Difference using hardware PSADBW (_mm_sad_epu8)
double compute_mad_simd(const uint8_t* a, const uint8_t* b, size_t n) {
    __m128i acc = _mm_setzero_si128();
    size_t i = 0;
    for (; i + 16 <= n; i += 16) {
        __m128i va = _mm_loadu_si128(reinterpret_cast<const __m128i*>(a + i));
        __m128i vb = _mm_loadu_si128(reinterpret_cast<const __m128i*>(b + i));
        __m128i sad = _mm_sad_epu8(va, vb);
        acc = _mm_add_epi64(acc, sad);
    }
    alignas(16) uint64_t lanes[2]{0, 0};
    _mm_store_si128(reinterpret_cast<__m128i*>(lanes), acc);
    uint64_t total = lanes[0] + lanes[1];
    for (; i < n; ++i) {
        total += static_cast<uint64_t>(a[i] > b[i] ? (a[i] - b[i]) : (b[i] - a[i]));
    }
    return static_cast<double>(total) / static_cast<double>(n);
}

}  // namespace

void dxgi_init() {
    std::lock_guard<std::mutex> lock(g_capture_mutex);
    init_dxgi_locked(capture_policy());
}

void dxgi_shutdown() {
    std::lock_guard<std::mutex> lock(g_capture_mutex);
    g_dxgi.reset();
}

}  // namespace deskcore

extern "C" {

DESKCORE_API int deskcore_capture_screen(
    int64_t target_hwnd,
    const char* boxes_json,
    const char* format,
    int quality,
    uint8_t** out_bytes,
    int* out_len,
    char** out_meta_json
) {
    if (!out_bytes || !out_len) return -1;
    *out_bytes = nullptr;
    *out_len = 0;
    if (out_meta_json) *out_meta_json = nullptr;

    auto t0 = std::chrono::steady_clock::now();
    RECT req_rect = deskcore::resolve_capture_rect(target_hwnd);

    std::vector<uint8_t> bgra;
    int w = 0, h = 0;
    std::string backend;
    {
        std::lock_guard<std::mutex> lock(deskcore::g_capture_mutex);
        if (!deskcore::capture_region_bgra_locked(target_hwnd, req_rect, bgra, w, h, backend, 35)) {
            return -2;
        }
    }

    auto boxes = deskcore::parse_som_boxes(boxes_json);
    if (!boxes.empty()) {
        deskcore::draw_som_boxes(bgra, w, h, req_rect.left, req_rect.top, boxes);
    }

    std::string fmt = (format && format[0]) ? format : "jpeg";
    int q = (quality > 0 && quality <= 100) ? quality : 82;
    std::vector<uint8_t> encoded;
    if (!deskcore::encode_bgra_wic(bgra, w, h, fmt, q, encoded)) {
        return -3;
    }

    *out_bytes = deskcore::alloc_bytes(encoded.data(), encoded.size());
    if (!*out_bytes) return -4;
    *out_len = static_cast<int>(encoded.size());

    if (out_meta_json) {
        double ms = deskcore::elapsed_ms(t0);
        std::ostringstream oss;
        oss << "{\"width\":" << w
            << ",\"height\":" << h
            << ",\"origin_x\":" << req_rect.left
            << ",\"origin_y\":" << req_rect.top
            << ",\"backend\":\"" << backend << "\""
            << ",\"format\":\"" << deskcore::json_escape(fmt) << "\""
            << ",\"boxes_drawn\":" << boxes.size()
            << ",\"bytes\":" << encoded.size()
            << ",\"elapsed_ms\":" << ms
            << "}";
        *out_meta_json = deskcore::alloc_cstr(oss.str());
    }

    return 0;
}

DESKCORE_API double deskcore_wait_frame_settled(
    int timeout_ms,
    int poll_interval_ms,
    double mad_threshold
) {
    if (timeout_ms <= 0) timeout_ms = 1000;
    if (poll_interval_ms < 10) poll_interval_ms = 50;
    if (mad_threshold < 0.0) mad_threshold = 1.6;

    auto t0 = std::chrono::steady_clock::now();
    RECT desktop_rect = deskcore::resolve_capture_rect(0);

    std::vector<uint8_t> bgra;
    std::vector<uint8_t> prev_gray(deskcore::kSampleSize);
    std::vector<uint8_t> curr_gray(deskcore::kSampleSize);
    int w = 0, h = 0;
    std::string backend;

    {
        std::lock_guard<std::mutex> lock(deskcore::g_capture_mutex);
        if (!deskcore::capture_region_bgra_locked(0, desktop_rect, bgra, w, h, backend, 0)) {
            return -1.0;
        }
    }
    deskcore::downsample_gray_320x200(bgra, w, h, prev_gray.data());

    double last_mad = 255.0;
    while (true) {
        Sleep(static_cast<DWORD>(poll_interval_ms));

        {
            std::lock_guard<std::mutex> lock(deskcore::g_capture_mutex);
            if (!deskcore::capture_region_bgra_locked(0, desktop_rect, bgra, w, h, backend, 0)) {
                return -1.0;
            }
        }
        deskcore::downsample_gray_320x200(bgra, w, h, curr_gray.data());

        last_mad = deskcore::compute_mad_simd(prev_gray.data(), curr_gray.data(), deskcore::kSampleSize);
        if (last_mad <= mad_threshold) {
            return last_mad;
        }
        if (deskcore::elapsed_ms(t0) >= static_cast<double>(timeout_ms)) {
            return last_mad;
        }
        prev_gray.swap(curr_gray);
    }
}

}  // extern "C"
