cmake_minimum_required(VERSION 3.20)
project(deskcore LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

add_library(deskcore SHARED
    src/deskcore_api.cpp
    src/dxgi_capture.cpp
    src/uia_snapshot.cpp
    src/win32_input.cpp
    src/takeover_hook.cpp
)

set_target_properties(deskcore PROPERTIES
    PREFIX ""
    OUTPUT_NAME "deskcore"
    CXX_VISIBILITY_PRESET default
)

target_include_directories(deskcore
    PUBLIC  ${CMAKE_CURRENT_SOURCE_DIR}/include
    PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/src
)

target_compile_definitions(deskcore PRIVATE
    UNICODE
    _UNICODE
    WIN32_LEAN_AND_MEAN
    NOMINMAX
    _WIN32_WINNT=0x0A00
    NTDDI_VERSION=0x0A000008
    DESKCORE_BUILD_DLL
)

target_compile_options(deskcore PRIVATE
    -O2
    -ffunction-sections
    -fdata-sections
    -Wall
    -Wextra
    -Wno-unused-parameter
)

# Static link MinGW GCC / libstdc++ / winpthread runtime so Python 3.12 ctypes
# can load deskcore.dll with zero external MinGW DLL dependencies.
# Using --whole-archive for static winpthread prevents g++'s implicit trailing -lpthread
# from pulling in libwinpthread-1.dll, while --gc-sections strips unused code.
target_link_options(deskcore PRIVATE
    -static-libgcc
    -static-libstdc++
    -Wl,-Bstatic,--whole-archive
    -lwinpthread
    -Wl,--no-whole-archive,-Bdynamic
    -Wl,--gc-sections
    -Wl,--strip-all
)

# Note: UIAutomation is instantiated purely via COM (ole32) without needing
# an import lib (MinGW-w64 does not ship libuiautomationcore.a).
target_link_libraries(deskcore PRIVATE
    user32
    gdi32
    ole32
    oleaut32
    uuid
    d3d11
    dxgi
    windowscodecs
    dwmapi
)
