#include "deskcore_api.h"
#include "deskcore_internal.h"

#include <dwmapi.h>
#include <uiautomation.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

namespace deskcore {

namespace {

// Standard Windows UIAutomation COM GUIDs (avoids MinGW libuuid/uiautomationcore.a gaps)
constexpr GUID kClsidCUIAutomation = {
    0xff48dba4, 0x60ef, 0x4201, {0xaa, 0x87, 0x54, 0x10, 0x3e, 0xef, 0x59, 0x4e}
};
constexpr GUID kIidIUIAutomation = {
    0x30cbe57d, 0xd9d0, 0x452a, {0xab, 0x13, 0x7a, 0xc5, 0xac, 0x48, 0x25, 0xee}
};

std::mutex g_uia_mutex;
ComPtr<IUIAutomation> g_uia;
ComPtr<IUIAutomationCacheRequest> g_cache_request;

// Execute fn strictly inside the process MTA apartment: inline if calling thread is MTA,
// or via a short-lived MTA helper thread if calling thread is STA (prevents RPC_E_WRONG_THREAD).
template <typename Fn>
auto run_in_mta(Fn&& fn) -> decltype(fn()) {
    ScopedComMta com_guard;
    if (com_guard.is_in_mta()) {
        return fn();
    }
    using RetT = decltype(fn());
    if constexpr (std::is_void_v<RetT>) {
        std::thread t([&]() {
            ScopedComMta worker_mta;
            fn();
        });
        t.join();
    } else {
        RetT result{};
        std::thread t([&]() {
            ScopedComMta worker_mta;
            result = fn();
        });
        t.join();
        return result;
    }
}

bool ensure_uia_locked_mta() {
    if (g_uia && g_cache_request) return true;

    ComPtr<IUIAutomation> uia;
    HRESULT hr = CoCreateInstance(
        kClsidCUIAutomation,
        nullptr,
        CLSCTX_INPROC_SERVER,
        kIidIUIAutomation,
        uia.put_void()
    );
    if (FAILED(hr) || !uia) return false;

    ComPtr<IUIAutomationCacheRequest> req;
    hr = uia->CreateCacheRequest(req.put());
    if (FAILED(hr) || !req) return false;

    // Single-shot batch cache of all 6 required properties + NativeWindowHandle
    req->AddProperty(UIA_NamePropertyId);
    req->AddProperty(UIA_ControlTypePropertyId);
    req->AddProperty(UIA_BoundingRectanglePropertyId);
    req->AddProperty(UIA_IsEnabledPropertyId);
    req->AddProperty(UIA_IsOffscreenPropertyId);
    req->AddProperty(UIA_ValueValuePropertyId);
    req->AddProperty(UIA_NativeWindowHandlePropertyId);

    // Cache entire subtree structure in a single cross-process IPC roundtrip
    req->put_TreeScope(static_cast<TreeScope>(TreeScope_Element | TreeScope_SubTree));
    req->put_AutomationElementMode(AutomationElementMode_None);

    ComPtr<IUIAutomationCondition> ctrl_view;
    if (SUCCEEDED(uia->get_ControlViewCondition(ctrl_view.put())) && ctrl_view) {
        req->put_TreeFilter(ctrl_view.get());
    }

    g_uia = std::move(uia);
    g_cache_request = std::move(req);
    return true;
}

bool ensure_uia_locked() {
    return run_in_mta([]() { return ensure_uia_locked_mta(); });
}

const char* control_type_to_role(CONTROLTYPEID ct) {
    switch (ct) {
        case UIA_ButtonControlTypeId:       return "Button";
        case UIA_CalendarControlTypeId:     return "Calendar";
        case UIA_CheckBoxControlTypeId:     return "CheckBox";
        case UIA_ComboBoxControlTypeId:     return "ComboBox";
        case UIA_EditControlTypeId:         return "Edit";
        case UIA_HyperlinkControlTypeId:    return "Hyperlink";
        case UIA_ImageControlTypeId:        return "Image";
        case UIA_ListItemControlTypeId:     return "ListItem";
        case UIA_ListControlTypeId:         return "List";
        case UIA_MenuControlTypeId:         return "Menu";
        case UIA_MenuBarControlTypeId:      return "MenuBar";
        case UIA_MenuItemControlTypeId:     return "MenuItem";
        case UIA_ProgressBarControlTypeId:  return "ProgressBar";
        case UIA_RadioButtonControlTypeId:  return "RadioButton";
        case UIA_ScrollBarControlTypeId:    return "ScrollBar";
        case UIA_SliderControlTypeId:       return "Slider";
        case UIA_SpinnerControlTypeId:      return "Spinner";
        case UIA_StatusBarControlTypeId:    return "StatusBar";
        case UIA_TabControlTypeId:          return "Tab";
        case UIA_TabItemControlTypeId:      return "TabItem";
        case UIA_TextControlTypeId:         return "Text";
        case UIA_ToolBarControlTypeId:      return "ToolBar";
        case UIA_ToolTipControlTypeId:      return "ToolTip";
        case UIA_TreeControlTypeId:         return "Tree";
        case UIA_TreeItemControlTypeId:     return "TreeItem";
        case UIA_CustomControlTypeId:       return "Custom";
        case UIA_GroupControlTypeId:        return "Group";
        case UIA_ThumbControlTypeId:        return "Thumb";
        case UIA_DataGridControlTypeId:     return "DataGrid";
        case UIA_DataItemControlTypeId:     return "DataItem";
        case UIA_DocumentControlTypeId:     return "Document";
        case UIA_SplitButtonControlTypeId:  return "SplitButton";
        case UIA_WindowControlTypeId:       return "Window";
        case UIA_PaneControlTypeId:         return "Pane";
        case UIA_HeaderControlTypeId:       return "Header";
        case UIA_HeaderItemControlTypeId:   return "HeaderItem";
        case UIA_TableControlTypeId:        return "Table";
        case UIA_TitleBarControlTypeId:     return "TitleBar";
        case UIA_SeparatorControlTypeId:    return "Separator";
        default:                            return "Unknown";
    }
}

bool is_interactive_control(CONTROLTYPEID ct) {
    switch (ct) {
        case UIA_ButtonControlTypeId:
        case UIA_CheckBoxControlTypeId:
        case UIA_ComboBoxControlTypeId:
        case UIA_EditControlTypeId:
        case UIA_HyperlinkControlTypeId:
        case UIA_ListItemControlTypeId:
        case UIA_MenuItemControlTypeId:
        case UIA_RadioButtonControlTypeId:
        case UIA_SliderControlTypeId:
        case UIA_SpinnerControlTypeId:
        case UIA_TabItemControlTypeId:
        case UIA_TreeItemControlTypeId:
        case UIA_DataItemControlTypeId:
        case UIA_DocumentControlTypeId:
        case UIA_SplitButtonControlTypeId:
        case UIA_HeaderItemControlTypeId:
        case UIA_ListControlTypeId:
        case UIA_TreeControlTypeId:
            return true;
        default:
            return false;
    }
}

bool is_pure_container_control(CONTROLTYPEID ct) {
    switch (ct) {
        case UIA_WindowControlTypeId:
        case UIA_PaneControlTypeId:
        case UIA_GroupControlTypeId:
        case UIA_TitleBarControlTypeId:
        case UIA_MenuBarControlTypeId:
        case UIA_MenuControlTypeId:
        case UIA_ToolBarControlTypeId:
        case UIA_StatusBarControlTypeId:
        case UIA_ScrollBarControlTypeId:
        case UIA_ThumbControlTypeId:
        case UIA_SeparatorControlTypeId:
        case UIA_TabControlTypeId:
        case UIA_TableControlTypeId:
        case UIA_DataGridControlTypeId:
        case UIA_HeaderControlTypeId:
        case UIA_CustomControlTypeId:
            return true;
        default:
            return false;
    }
}

double rect_area(const RECT& r) {
    long w = r.right - r.left;
    long h = r.bottom - r.top;
    if (w <= 0 || h <= 0) return 0.0;
    return static_cast<double>(w) * static_cast<double>(h);
}

double rect_intersection_area(const RECT& a, const RECT& b) {
    long x1 = std::max(a.left, b.left);
    long y1 = std::max(a.top, b.top);
    long x2 = std::min(a.right, b.right);
    long y2 = std::min(a.bottom, b.bottom);
    if (x2 <= x1 || y2 <= y1) return 0.0;
    return static_cast<double>(x2 - x1) * static_cast<double>(y2 - y1);
}

double rect_iou(const RECT& a, const RECT& b) {
    double inter = rect_intersection_area(a, b);
    if (inter <= 0.0) return 0.0;
    double uni = rect_area(a) + rect_area(b) - inter;
    return (uni > 0.0) ? (inter / uni) : 0.0;
}

bool rects_intersect(const RECT& a, const RECT& b) {
    return a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
}

struct RawElement {
    CONTROLTYPEID ct = 0;
    std::string role;
    std::string name;
    std::string value;
    RECT rect{0, 0, 0, 0};
    bool enabled = true;
    bool interactive = false;
    int z_layer = 0;
    int parent_idx = -1;
    bool dropped = false;
};

struct Occluder {
    RECT rect{0, 0, 0, 0};
    int z_layer = 0;
};

struct ModalSlot {
    HWND hwnd = nullptr;
    int64_t hwnd_key = 0;
    RECT bounds{0, 0, 0, 0};
    int z_layer = 0;
    bool seen_in_base_tree = false;
};

std::string get_window_title_utf8(HWND hwnd) {
    int len = GetWindowTextLengthW(hwnd);
    if (len <= 0) return {};
    std::wstring ws(static_cast<size_t>(len) + 1, L'\0');
    int copied = GetWindowTextW(hwnd, ws.data(), len + 1);
    ws.resize(static_cast<size_t>(std::max(0, copied)));
    return wide_to_utf8(ws);
}

RECT get_window_bounds(HWND hwnd) {
    RECT r{0, 0, 0, 0};
    HRESULT hr = DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, &r, sizeof(r));
    if (FAILED(hr) || r.right <= r.left || r.bottom <= r.top) {
        GetWindowRect(hwnd, &r);
    }
    return r;
}

bool is_window_cloaked(HWND hwnd) {
    DWORD cloaked = 0;
    HRESULT hr = DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, &cloaked, sizeof(cloaked));
    return SUCCEEDED(hr) && cloaked != 0;
}

bool is_click_through_or_invisible_overlay(HWND hwnd) {
    LONG_PTR ex_style = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
    if ((ex_style & WS_EX_TRANSPARENT) != 0) {
        return true;
    }
    if ((ex_style & WS_EX_LAYERED) != 0) {
        BYTE alpha = 255;
        DWORD flags = 0;
        if (GetLayeredWindowAttributes(hwnd, nullptr, &alpha, &flags)) {
            if ((flags & LWA_ALPHA) != 0 && alpha == 0) {
                return true;
            }
        }
    }
    return false;
}

// Find visible same-process or owned popup/modal/menu top-level windows ABOVE target_hwnd in Z-order.
// Click-through or alpha==0 overlays of the same family are recorded into out_ignored_hwnds so
// base-tree traversal skips their subtrees directly without extra UIA RPCs.
std::vector<ModalSlot> find_higher_z_modals(
    HWND target_hwnd,
    const RECT& target_rect,
    std::vector<int64_t>& out_ignored_hwnds
) {
    std::vector<ModalSlot> slots;
    DWORD target_pid = 0;
    GetWindowThreadProcessId(target_hwnd, &target_pid);

    for (HWND w = GetTopWindow(nullptr); w != nullptr && w != target_hwnd; w = GetWindow(w, GW_HWNDNEXT)) {
        if (!IsWindowVisible(w) || IsIconic(w)) continue;

        DWORD pid = 0;
        GetWindowThreadProcessId(w, &pid);
        HWND owner = GetWindow(w, GW_OWNER);
        bool same_family = (owner == target_hwnd) || (pid == target_pid && target_pid != 0);
        if (!same_family) continue;

        if (is_window_cloaked(w)) continue;

        if (is_click_through_or_invisible_overlay(w)) {
            out_ignored_hwnds.push_back(static_cast<int64_t>(reinterpret_cast<uintptr_t>(w)));
            continue;
        }

        RECT wr = get_window_bounds(w);
        if ((wr.right - wr.left) < 8 || (wr.bottom - wr.top) < 8) continue;
        if (!rects_intersect(wr, target_rect)) continue;

        ModalSlot slot;
        slot.hwnd = w;
        slot.hwnd_key = static_cast<int64_t>(reinterpret_cast<uintptr_t>(w));
        slot.bounds = wr;
        slots.push_back(slot);
    }
    // Reverse so lower modals get smaller z_layer (100, 200, ...) and topmost modal gets highest z_layer.
    std::reverse(slots.begin(), slots.end());
    for (size_t i = 0; i < slots.size(); ++i) {
        slots[i].z_layer = static_cast<int>((i + 1) * 100);
    }
    return slots;
}

std::string trim_whitespace(const std::string& s) {
    size_t start = 0;
    while (start < s.size() && (s[start] == ' ' || s[start] == '\t' || s[start] == '\r' || s[start] == '\n')) {
        ++start;
    }
    size_t end = s.size();
    while (end > start && (s[end - 1] == ' ' || s[end - 1] == '\t' || s[end - 1] == '\r' || s[end - 1] == '\n')) {
        --end;
    }
    return s.substr(start, end - start);
}

struct TraverseContext {
    std::vector<RawElement> elements;
    std::vector<Occluder> occluders;
    std::vector<ModalSlot> modal_slots;
    std::vector<int64_t> ignored_hwnds;
    int next_intra_z = 1;
    int visited_nodes = 0;
    static constexpr int kMaxVisitedNodes = 5000;
    static constexpr int kMaxDepth = 64;
};

void traverse_cached_tree(
    IUIAutomationElement* elem,
    const RECT& clip_bounds,
    int z_layer,
    int parent_elem_idx,
    int depth,
    bool is_root,
    TraverseContext& ctx
) {
    if (!elem || depth > TraverseContext::kMaxDepth || ctx.visited_nodes >= TraverseContext::kMaxVisitedNodes) {
        return;
    }

    // Single-BuildCache in-place modal promotion & click-through overlay subtree pruning
    if (!is_root && (!ctx.modal_slots.empty() || !ctx.ignored_hwnds.empty())) {
        VARIANT hwnd_var;
        VariantInit(&hwnd_var);
        if (SUCCEEDED(elem->GetCachedPropertyValue(UIA_NativeWindowHandlePropertyId, &hwnd_var))) {
            int64_t native_h = 0;
            if (hwnd_var.vt == VT_I4) {
                native_h = static_cast<int64_t>(static_cast<uint32_t>(hwnd_var.lVal));
            } else if (hwnd_var.vt == VT_I8) {
                native_h = static_cast<int64_t>(hwnd_var.llVal);
            }
            VariantClear(&hwnd_var);

            if (native_h != 0) {
                if (std::find(ctx.ignored_hwnds.begin(), ctx.ignored_hwnds.end(), native_h) != ctx.ignored_hwnds.end()) {
                    return;
                }
                for (auto& slot : ctx.modal_slots) {
                    if (slot.hwnd_key == native_h) {
                        if (slot.seen_in_base_tree) {
                            return;
                        }
                        slot.seen_in_base_tree = true;
                        ++ctx.visited_nodes;
                        const size_t before_count = ctx.elements.size();
                        ComPtr<IUIAutomationElementArray> children;
                        if (SUCCEEDED(elem->GetCachedChildren(children.put())) && children) {
                            int count = 0;
                            if (SUCCEEDED(children->get_Length(&count))) {
                                for (int i = 0; i < count; ++i) {
                                    if (ctx.visited_nodes >= TraverseContext::kMaxVisitedNodes) break;
                                    ComPtr<IUIAutomationElement> child;
                                    if (SUCCEEDED(children->GetElement(i, child.put())) && child) {
                                        traverse_cached_tree(
                                            child.get(),
                                            slot.bounds,
                                            slot.z_layer,
                                            -1,
                                            depth + 1,
                                            false,
                                            ctx
                                        );
                                    }
                                }
                            }
                        }
                        if (ctx.elements.size() > before_count) {
                            ctx.occluders.push_back(Occluder{slot.bounds, slot.z_layer});
                        }
                        return;
                    }
                }
            }
        }
    }

    ++ctx.visited_nodes;

    CONTROLTYPEID ct = 0;
    elem->get_CachedControlType(&ct);

    BOOL is_offscreen = FALSE;
    elem->get_CachedIsOffscreen(&is_offscreen);

    RECT rect{0, 0, 0, 0};
    HRESULT hr_rect = elem->get_CachedBoundingRectangle(&rect);
    const long rw = rect.right - rect.left;
    const long rh = rect.bottom - rect.top;

    BOOL is_enabled = TRUE;
    elem->get_CachedIsEnabled(&is_enabled);

    BSTR bname = nullptr;
    elem->get_CachedName(&bname);
    std::string name;
    if (bname) {
        name = trim_whitespace(wide_to_utf8(bname, static_cast<int>(SysStringLen(bname))));
        SysFreeString(bname);
    }

    std::string value;
    VARIANT val_var;
    VariantInit(&val_var);
    if (SUCCEEDED(elem->GetCachedPropertyValue(UIA_ValueValuePropertyId, &val_var))) {
        if (val_var.vt == VT_BSTR && val_var.bstrVal) {
            value = wide_to_utf8(val_var.bstrVal, static_cast<int>(SysStringLen(val_var.bstrVal)));
        }
        VariantClear(&val_var);
    }

    // Detect intra-tree modal dialog or popup menu child (non-root Window / Menu).
    // Defer pushing Occluder until after recursing children so empty sub-windows cannot occlude.
    int current_z = z_layer;
    bool is_intra_occluder_candidate = false;
    if (!is_root && !is_offscreen && SUCCEEDED(hr_rect) && rw >= 16 && rh >= 16 &&
        (ct == UIA_WindowControlTypeId || ct == UIA_MenuControlTypeId)) {
        current_z = z_layer + (ctx.next_intra_z++);
        is_intra_occluder_candidate = true;
    }

    int my_idx = parent_elem_idx;

    bool valid_geom = SUCCEEDED(hr_rect) && !is_offscreen && rw >= 4 && rh >= 4 &&
                      rects_intersect(rect, clip_bounds);
    bool interactive = is_interactive_control(ct);
    bool keep_node = false;

    if (!is_root && valid_geom) {
        if (interactive) {
            // Skip tiny or completely blank title-bar system buttons only if unnamed? Keep interactive controls!
            keep_node = true;
        } else if (ct == UIA_TextControlTypeId || ct == UIA_ImageControlTypeId) {
            keep_node = !name.empty() || !value.empty();
        } else if (!is_pure_container_control(ct)) {
            keep_node = !name.empty() || !value.empty();
        }
    }

    if (keep_node) {
        RawElement re;
        re.ct = ct;
        re.role = control_type_to_role(ct);
        re.name = std::move(name);
        re.value = std::move(value);
        re.rect = rect;
        re.enabled = (is_enabled != FALSE);
        re.interactive = interactive;
        re.z_layer = current_z;
        re.parent_idx = parent_elem_idx;
        my_idx = static_cast<int>(ctx.elements.size());
        ctx.elements.push_back(std::move(re));
    }

    const size_t before_sub = ctx.elements.size();
    ComPtr<IUIAutomationElementArray> children;
    if (SUCCEEDED(elem->GetCachedChildren(children.put())) && children) {
        int count = 0;
        if (SUCCEEDED(children->get_Length(&count))) {
            for (int i = 0; i < count; ++i) {
                if (ctx.visited_nodes >= TraverseContext::kMaxVisitedNodes) break;
                ComPtr<IUIAutomationElement> child;
                if (SUCCEEDED(children->GetElement(i, child.put())) && child) {
                    traverse_cached_tree(child.get(), clip_bounds, current_z, my_idx, depth + 1, false, ctx);
                }
            }
        }
    }

    if (is_intra_occluder_candidate && ctx.elements.size() > before_sub) {
        ctx.occluders.push_back(Occluder{rect, current_z});
    }
}

void collect_hwnd_tree_locked(
    HWND hwnd,
    const RECT& clip_bounds,
    int base_z_layer,
    TraverseContext& ctx
) {
    ComPtr<IUIAutomationElement> root;
    HRESULT hr = g_uia->ElementFromHandleBuildCache(hwnd, g_cache_request.get(), root.put());
    if (FAILED(hr) || !root) return;
    traverse_cached_tree(root.get(), clip_bounds, base_z_layer, -1, 0, true, ctx);
}

}  // namespace

void uia_init() {
    std::lock_guard<std::mutex> lock(g_uia_mutex);
    ensure_uia_locked();
}

void uia_shutdown() {
    std::lock_guard<std::mutex> lock(g_uia_mutex);
    run_in_mta([]() {
        g_cache_request.reset();
        g_uia.reset();
    });
}

}  // namespace deskcore

extern "C" {

DESKCORE_API int deskcore_uia_snapshot(
    int64_t target_hwnd,
    int max_elements,
    char** out_json
) {
    if (!out_json) return -1;
    *out_json = nullptr;
    if (max_elements <= 0) max_elements = 80;

    auto t0 = std::chrono::steady_clock::now();

    HWND hwnd = (target_hwnd != 0)
        ? reinterpret_cast<HWND>(static_cast<intptr_t>(target_hwnd))
        : GetForegroundWindow();

    if (!hwnd || !IsWindow(hwnd)) {
        return -2;
    }

    std::string win_title = deskcore::get_window_title_utf8(hwnd);
    RECT win_rect = deskcore::get_window_bounds(hwnd);

    deskcore::TraverseContext ctx;
    // Discover higher Z-order modal/popup windows belonging to the same app / owned by target_hwnd
    ctx.modal_slots = deskcore::find_higher_z_modals(hwnd, win_rect, ctx.ignored_hwnds);

    bool uia_ok = deskcore::run_in_mta([&]() -> bool {
        std::lock_guard<std::mutex> lock(deskcore::g_uia_mutex);
        if (!deskcore::ensure_uia_locked_mta()) {
            return false;
        }

        // Base window at z_layer = 0 (owned higher-Z modals are promoted in-place from the same cache)
        deskcore::collect_hwnd_tree_locked(hwnd, win_rect, 0, ctx);

        // Fallback RPC only for unowned same-process independent popups not present in the base UIA tree
        for (auto& slot : ctx.modal_slots) {
            if (slot.seen_in_base_tree) {
                continue;
            }
            slot.seen_in_base_tree = true;
            const size_t before_count = ctx.elements.size();
            deskcore::collect_hwnd_tree_locked(slot.hwnd, slot.bounds, slot.z_layer, ctx);
            if (ctx.elements.size() > before_count) {
                ctx.occluders.push_back(deskcore::Occluder{slot.bounds, slot.z_layer});
            }
        }
        return true;
    });
    if (!uia_ok) {
        return -3;
    }

    // Pass 1: Parent interactive control + inner Text child IoU > 0.85 merge
    auto& elems = ctx.elements;
    for (size_t i = 0; i < elems.size(); ++i) {
        if (elems[i].dropped || elems[i].ct != UIA_TextControlTypeId) continue;

        int merge_target = -1;
        // First check explicit interactive ancestor
        int p = elems[i].parent_idx;
        while (p >= 0 && p < static_cast<int>(elems.size())) {
            if (!elems[p].dropped && elems[p].interactive) {
                double iou = deskcore::rect_iou(elems[p].rect, elems[i].rect);
                if (iou > 0.85) {
                    merge_target = p;
                    break;
                }
            }
            p = elems[p].parent_idx;
        }

        // Also check spatial IoU > 0.85 with any interactive element on the same z_layer
        if (merge_target < 0) {
            for (size_t j = 0; j < elems.size(); ++j) {
                if (i == j || elems[j].dropped || !elems[j].interactive) continue;
                if (elems[j].z_layer != elems[i].z_layer) continue;
                if (deskcore::rect_iou(elems[j].rect, elems[i].rect) > 0.85) {
                    merge_target = static_cast<int>(j);
                    break;
                }
            }
        }

        if (merge_target >= 0) {
            auto& parent = elems[merge_target];
            if (!elems[i].name.empty()) {
                if (parent.name.empty()) {
                    parent.name = elems[i].name;
                } else if (parent.name.find(elems[i].name) == std::string::npos) {
                    parent.name += " ";
                    parent.name += elems[i].name;
                }
            }
            elems[i].dropped = true;
        }
    }

    // Pass 2: Z-Order modal/dialog/menu occlusion culling
    int culled_count = 0;
    if (!ctx.occluders.empty()) {
        for (auto& e : elems) {
            if (e.dropped) continue;
            const LONG cx = (e.rect.left + e.rect.right) / 2;
            const LONG cy = (e.rect.top + e.rect.bottom) / 2;
            const double area = deskcore::rect_area(e.rect);
            for (const auto& occ : ctx.occluders) {
                if (e.z_layer >= occ.z_layer) continue;
                bool center_covered = (cx >= occ.rect.left && cx <= occ.rect.right &&
                                       cy >= occ.rect.top && cy <= occ.rect.bottom);
                double inter = deskcore::rect_intersection_area(e.rect, occ.rect);
                if (center_covered || (area > 0.0 && (inter / area) >= 0.5)) {
                    e.dropped = true;
                    ++culled_count;
                    break;
                }
            }
        }
    }

    // Collect survivors and sort: higher z_layer first, then interactive first, then top-to-bottom, left-to-right
    std::vector<size_t> indices;
    indices.reserve(elems.size());
    for (size_t i = 0; i < elems.size(); ++i) {
        if (!elems[i].dropped) {
            indices.push_back(i);
        }
    }

    std::stable_sort(indices.begin(), indices.end(), [&](size_t a, size_t b) {
        const auto& ea = elems[a];
        const auto& eb = elems[b];
        if (ea.z_layer != eb.z_layer) return ea.z_layer > eb.z_layer;
        if (ea.interactive != eb.interactive) return ea.interactive > eb.interactive;
        if (std::abs(ea.rect.top - eb.rect.top) > 6) return ea.rect.top < eb.rect.top;
        return ea.rect.left < eb.rect.left;
    });

    if (static_cast<int>(indices.size()) > max_elements) {
        indices.resize(static_cast<size_t>(max_elements));
    }

    double ms = deskcore::elapsed_ms(t0);

    std::ostringstream oss;
    oss << "{\"window_title\":\"" << deskcore::json_escape(win_title) << "\""
        << ",\"hwnd\":" << static_cast<int64_t>(reinterpret_cast<intptr_t>(hwnd))
        << ",\"rect\":[" << win_rect.left << "," << win_rect.top << "," << win_rect.right << "," << win_rect.bottom << "]"
        << ",\"elapsed_ms\":" << ms
        << ",\"occluder_count\":" << ctx.occluders.size()
        << ",\"culled_count\":" << culled_count
        << ",\"elements\":[";

    for (size_t k = 0; k < indices.size(); ++k) {
        const auto& e = elems[indices[k]];
        if (k > 0) oss << ",";
        oss << "{\"id\":" << (k + 1)
            << ",\"role\":\"" << e.role << "\""
            << ",\"name\":\"" << deskcore::json_escape(e.name) << "\""
            << ",\"value\":\"" << deskcore::json_escape(e.value) << "\""
            << ",\"enabled\":" << (e.enabled ? "true" : "false")
            << ",\"z_layer\":" << e.z_layer
            << ",\"rect\":[" << e.rect.left << "," << e.rect.top << "," << e.rect.right << "," << e.rect.bottom << "]}";
    }
    oss << "]}";

    *out_json = deskcore::alloc_cstr(oss.str());
    return (*out_json != nullptr) ? 0 : -4;
}

}  // extern "C"
