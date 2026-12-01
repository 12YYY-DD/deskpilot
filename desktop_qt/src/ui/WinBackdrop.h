#pragma once

#include <QWidget>

namespace deskpilot {

// Enable Windows 11 light frosted glass (DWMWA_SYSTEMBACKDROP_TYPE = DWMSBT_TRANSIENTWINDOW)
// and native rounded corners; safely no-ops / falls back to translucent QSS on Windows 10.
bool applyLightGlassBackdrop(QWidget* window);

}  // namespace deskpilot
