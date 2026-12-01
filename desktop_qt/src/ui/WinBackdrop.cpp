#include "ui/WinBackdrop.h"

#ifdef Q_OS_WIN
#include <dwmapi.h>
#include <windows.h>
#endif

namespace deskpilot {

bool applyLightGlassBackdrop(QWidget* window) {
#ifdef Q_OS_WIN
    if (!window) return false;
    HWND hwnd = reinterpret_cast<HWND>(window->winId());
    if (!hwnd) return false;

    // 1. Force light immersive mode so Win11 Acrylic/Mica renders bright frosted glass
    constexpr DWORD kDwmwaUseImmersiveDarkMode = 20;
    BOOL darkMode = FALSE;
    DwmSetWindowAttribute(hwnd, kDwmwaUseImmersiveDarkMode, &darkMode, sizeof(darkMode));

    // 2. Native rounded corners on Windows 11
    constexpr DWORD kDwmwaWindowCornerPreference = 33;
    constexpr DWORD kDwmwcpRound = 2;
    DWORD cornerPref = kDwmwcpRound;
    DwmSetWindowAttribute(hwnd, kDwmwaWindowCornerPreference, &cornerPref, sizeof(cornerPref));

    // 3. Windows 11 22H2+ light Acrylic transient backdrop (falls back gracefully on Win10)
    constexpr DWORD kDwmwaSystemBackdropType = 38;
    constexpr DWORD kDwmsbtTransientWindow = 3;  // Acrylic
    DWORD backdrop = kDwmsbtTransientWindow;
    const HRESULT hr = DwmSetWindowAttribute(hwnd, kDwmwaSystemBackdropType, &backdrop, sizeof(backdrop));
    if (SUCCEEDED(hr)) {
        MARGINS margins{-1, -1, -1, -1};
        DwmExtendFrameIntoClientArea(hwnd, &margins);
        return true;
    }
    return false;
#else
    Q_UNUSED(window);
    return false;
#endif
}

}  // namespace deskpilot
