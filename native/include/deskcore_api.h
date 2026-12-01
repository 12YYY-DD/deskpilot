#pragma once
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define DESKCORE_API __declspec(dllexport)
#define DESKCORE_MAGIC_EXTRA_INFO 0x41475901ULL

// 1. Initialize Per-Monitor DPI v2, COM (COINIT_MULTITHREADED), DXGI and physical takeover hook thread
DESKCORE_API int deskcore_init(int enable_takeover_hook);
DESKCORE_API void deskcore_shutdown(void);
DESKCORE_API void deskcore_free_buffer(void* ptr);

// 2. Screen capture and SoM box rendering + encoding
// format: "jpeg" | "png" | "webp" (jpeg/png guaranteed via built-in WIC)
// boxes_json: optional NULL or [{"id":1,"rect":[x1,y1,x2,y2],"color":"red"}]
DESKCORE_API int deskcore_capture_screen(
    int64_t target_hwnd,          // 0 = primary desktop, non-zero = specific window region
    const char* boxes_json,       // optional: high-contrast [id] badge and box overlay
    const char* format,           // "jpeg" / "png" / "webp"
    int quality,                  // 1-100 (recommended 82)
    uint8_t** out_bytes,
    int* out_len,
    char** out_meta_json          // {"width":W,"height":H,"backend":"dxgi"|"gdi","elapsed_ms":...}
);

// 3. Hardware-accelerated frame settled detector (SIMD MAD on 320x200 grayscale downsample)
// Returns final MAD (>= 0.0) when settled or timed out, or negative on capture error.
DESKCORE_API double deskcore_wait_frame_settled(
    int timeout_ms,               // recommended 1000
    int poll_interval_ms,         // recommended 80
    double mad_threshold          // recommended 1.6
);

// 4. High-speed UIA tree snapshot + IoU merge + Z-Order modal occlusion culling
// Returns UTF-8 JSON: {"window_title":..., "hwnd":..., "elapsed_ms":..., "elements":[{"id":1,"role":"Button","name":"发送","value":"","rect":[x1,y1,x2,y2]}]}
DESKCORE_API int deskcore_uia_snapshot(
    int64_t target_hwnd,          // 0 = current foreground window
    int max_elements,             // recommended 80
    char** out_json
);

// 5. Window enumeration and reliable foreground activation
DESKCORE_API int deskcore_list_windows(char** out_json);
DESKCORE_API int deskcore_focus_window(int64_t hwnd, int wait_settled_ms);

// 6. Native mouse/keyboard/audio input (all SendInput events carry dwExtraInfo = DESKCORE_MAGIC_EXTRA_INFO)
// action_json: {"type":"click"|"double_click"|"right_click"|"move"|"drag"|"scroll"|"hotkey"|"key"|"set_volume", ...}
DESKCORE_API int deskcore_input_action(const char* action_json, char** out_err);
// Query current default console render endpoint volume (0-100) and mute flag (0/1). Returns 0 on ok, -7 on audio error.
DESKCORE_API int deskcore_get_volume(int* out_level, int* out_muted);

// 7. Atomic clipboard transaction (backup -> write UTF-16 text, image, or CF_HDROP files -> Ctrl+V -> restore)
DESKCORE_API int deskcore_paste_text_atomic(const char* utf8_text, int restore_clipboard);
DESKCORE_API int deskcore_paste_image_atomic(const uint8_t* img_bytes, int img_len, int restore_clipboard);
DESKCORE_API int deskcore_paste_files_atomic(const char* paths_json, int restore_clipboard);

// 8. Human physical takeover state query and reset (mouse move > 40px or double physical Esc)
DESKCORE_API int deskcore_is_human_takeover(char** out_reason_json);
DESKCORE_API void deskcore_reset_human_takeover(void);

#ifdef __cplusplus
}
#endif
