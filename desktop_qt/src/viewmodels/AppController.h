#pragma once

#include "core/DaemonManager.h"
#include "core/IpcClient.h"
#include "core/IpcProtocol.h"
#include "viewmodels/ChatMessageModel.h"

#include <QObject>
#include <QTimer>

namespace deskpilot {

class AppController : public QObject {
    Q_OBJECT
public:
    explicit AppController(QObject* parent = nullptr);
    ~AppController() override;

    ChatMessageModel* chatModel() { return &m_chatModel; }
    const TelemetrySnapshot& snapshot() const { return m_snapshot; }
    QString repoRoot() const { return m_daemon.repoRoot(); }

    void startManagedMode();
    void connectExternalIpc(quint16 port, const QString& token);

public slots:
    void startDaemon();
    void stopDaemon();
    void restartDaemon();
    void sendLocalCommand(const QString& text);
    void approveCard(const QString& taskId, const QString& action, const QString& label);
    void setDefaultAgent(const QString& agent);
    void updateModels(const QString& reasoner, const QString& chat, const QString& flash);
    void refreshBalance();
    void resetTakeover();
    void clearHistory();
    void takeScreenshot();
    void setStepMode(const QString& mode);
    void setPermissionMode(const QString& mode);
    void controlAgent(const QString& action);
    void requestSnapshot();
    void gracefulShutdown();

signals:
    void snapshotUpdated(const deskpilot::TelemetrySnapshot& snapshot);
    void statusMessage(const QString& message);
    void ipcConnected();
    void ipcDisconnected();

private slots:
    void onIpcConnected();
    void onIpcDisconnected();
    void onEventReceived(qint64 seq, const QString& kind, const QString& timeStr, const QJsonObject& payload);

private:
    void applySnapshotJson(const QJsonObject& dataObj);

    DaemonManager m_daemon;
    IpcClient m_ipc;
    ChatMessageModel m_chatModel;
    TelemetrySnapshot m_snapshot;
    QTimer m_pollTimer;
    bool m_externalMode = false;
    bool m_shuttingDown = false;
};

}  // namespace deskpilot
