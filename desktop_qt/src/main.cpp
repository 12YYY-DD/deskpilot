#include "ui/MainWindow.h"
#include "viewmodels/AppController.h"

#include <QApplication>
#include <QCommandLineOption>
#include <QCommandLineParser>
#include <QLocalServer>
#include <QLocalSocket>
#include <QTimer>

int main(int argc, char* argv[]) {
    QApplication app(argc, argv);
    app.setApplicationName(QStringLiteral("DeskPilot"));
    app.setApplicationVersion(QStringLiteral("0.7.0"));
    app.setQuitOnLastWindowClosed(false);

    QCommandLineParser parser;
    parser.addHelpOption();
    QCommandLineOption smokeOpt(QStringLiteral("smoke-test"), QStringLiteral("Render window, verify IPC snapshot, and exit."));
    QCommandLineOption startMinOpt(QStringLiteral("start-minimized"), QStringLiteral("Start silently in system tray without popping main window."));
    QCommandLineOption portOpt(QStringLiteral("ipc-port"), QStringLiteral("Connect to existing loopback IPC port."), QStringLiteral("port"), QStringLiteral("0"));
    QCommandLineOption tokenOpt(QStringLiteral("ipc-token"), QStringLiteral("Auth token for existing IPC port."), QStringLiteral("token"), QStringLiteral(""));
    parser.addOption(smokeOpt);
    parser.addOption(startMinOpt);
    parser.addOption(portOpt);
    parser.addOption(tokenOpt);
    parser.process(app);

    const bool smokeTest = parser.isSet(smokeOpt);
    const bool startMinimized = parser.isSet(startMinOpt);
    const quint16 extPort = static_cast<quint16>(parser.value(portOpt).toUInt());
    const QString extToken = parser.value(tokenOpt).trimmed();

    const QString instanceKey = QStringLiteral("DeskPilotQt6SingleInstance_v1");
    QLocalServer instanceServer;

    if (!smokeTest) {
        QLocalSocket probe;
        probe.connectToServer(instanceKey);
        if (probe.waitForConnected(250)) {
            probe.write("ACTIVATE");
            probe.flush();
            probe.waitForBytesWritten(250);
            probe.disconnectFromServer();
            return 0;
        }
        QLocalServer::removeServer(instanceKey);
        instanceServer.listen(instanceKey);
    }

    deskpilot::AppController controller;
    QObject::connect(&app, &QCoreApplication::aboutToQuit, &controller, &deskpilot::AppController::gracefulShutdown);
    deskpilot::MainWindow window(&controller, /*enableTray=*/!smokeTest);

    if (!smokeTest) {
        QObject::connect(&instanceServer, &QLocalServer::newConnection, &window, [&instanceServer, &window]() {
            if (auto* sock = instanceServer.nextPendingConnection()) {
                QObject::connect(sock, &QLocalSocket::readyRead, &window, [sock, &window]() {
                    sock->readAll();
                    window.restoreAndRaise();
                    sock->disconnectFromServer();
                    sock->deleteLater();
                });
            }
        });
    }

    if (!startMinimized || smokeTest) {
        window.show();
    }

    if (extPort > 0 && !extToken.isEmpty()) {
        controller.connectExternalIpc(extPort, extToken);
    } else if (!smokeTest) {
        controller.startManagedMode();
    }

    if (smokeTest) {
        bool snapshotSeen = false;
        if (extPort > 0 && !extToken.isEmpty()) {
            QObject::connect(&controller, &deskpilot::AppController::snapshotUpdated, &app, [&](const deskpilot::TelemetrySnapshot& snap) {
                if (!snapshotSeen && !snap.defaultAgent.isEmpty()) {
                    snapshotSeen = true;
                    QTimer::singleShot(150, &app, [&]() {
                        controller.gracefulShutdown();
                        app.exit(0);
                    });
                }
            });
            QTimer::singleShot(4500, &app, [&]() {
                controller.gracefulShutdown();
                app.exit(snapshotSeen ? 0 : 2);
            });
        } else {
            QTimer::singleShot(450, &app, [&]() {
                controller.gracefulShutdown();
                app.exit(0);
            });
        }
    }

    return app.exec();
}
