#pragma once

#include <QObject>
#include <QProcess>
#include <QString>

namespace deskpilot {

class DaemonManager : public QObject {
    Q_OBJECT
public:
    explicit DaemonManager(QObject* parent = nullptr);
    ~DaemonManager() override;

    static QString resolveRepoRoot();
    static QString resolvePythonExe();

    bool startDaemon();
    void stopDaemon(int graceWaitMs = 1200);
    bool isRunning() const;

    quint16 ipcPort() const { return m_ipcPort; }
    QString authToken() const { return m_authToken; }
    QString repoRoot() const { return m_repoRoot; }

signals:
    void daemonStarted(quint16 port, const QString& token);
    void daemonStopped(int exitCode);
    void daemonError(const QString& message);

private:
    static quint16 pickAvailableLoopbackPort();
    static QString generateRandomToken();
    void closeJobHandle();

    QProcess m_process;
    QString m_repoRoot;
    QString m_pythonExe;
    quint16 m_ipcPort = 0;
    QString m_authToken;
    void* m_jobHandle = nullptr;
};

}  // namespace deskpilot
