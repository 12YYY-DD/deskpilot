cmake_minimum_required(VERSION 3.21)
project(DeskPilotQt VERSION 0.7.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

set(CMAKE_AUTOMOC ON)
set(CMAKE_AUTORCC ON)

find_package(Qt6 REQUIRED COMPONENTS Widgets Network WebSockets Svg)

set(DESKPILOT_QT_SOURCES
    src/main.cpp
    src/core/IpcProtocol.h
    src/core/IpcClient.h
    src/core/IpcClient.cpp
    src/core/DaemonManager.h
    src/core/DaemonManager.cpp
    src/viewmodels/ChatMessageModel.h
    src/viewmodels/ChatMessageModel.cpp
    src/viewmodels/AppController.h
    src/viewmodels/AppController.cpp
    src/ui/WinBackdrop.h
    src/ui/WinBackdrop.cpp
    src/ui/ChatBubbleDelegate.h
    src/ui/ChatBubbleDelegate.cpp
    src/ui/MainWindow.h
    src/ui/MainWindow.cpp
    resources/resources.qrc
    resources/app.rc
)

add_executable(DeskPilot WIN32 ${DESKPILOT_QT_SOURCES})

target_include_directories(DeskPilot PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/src
)

target_compile_definitions(DeskPilot PRIVATE
    UNICODE
    _UNICODE
    WIN32_LEAN_AND_MEAN
    NOMINMAX
    QT_NO_CAST_FROM_ASCII
)

target_compile_options(DeskPilot PRIVATE
    -O2
    -Wall
    -Wextra
    -Wno-unused-parameter
)

target_link_libraries(DeskPilot PRIVATE
    Qt6::Widgets
    Qt6::Network
    Qt6::WebSockets
    Qt6::Svg
    dwmapi
    user32
)
