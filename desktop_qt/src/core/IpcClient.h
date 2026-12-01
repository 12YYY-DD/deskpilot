#pragma once

#include <QHash>
#include <QJsonObject>
#include <QObject>
#include <QString>
#include <QTimer>
#include <QUrl>
#include <QWebSocket>
#include <functional>

namespace deskpilot {

class IpcClient : public QObject {
    Q_OBJECT
public:
    using ResponseCallback = std::function<void(bool ok, const QJsonValue& data, const QString& error)>;

    explicit IpcClient(QObject* parent = nullptr);
    ~IpcClient() override;

    void connectToEndpoint(quint16 port, const QString& token);
    void disconnectFromEndpoint();
    bool isConnected() const;

    void sendCommand(const QString& method,
                     const QJsonObject& params = {},
                     ResponseCallback callback = {});

signals:
    void connected();
    void disconnected();
    void eventReceived(qint64 seq, const QString& kind, const QString& timeStr, const QJsonObject& payload);
    void transportError(const QString& message);

private slots:
    void onConnected();
    void onDisconnected();
    void onTextMessageReceived(const QString& message);
    void onErrorOccurred(QAbstractSocket::SocketError error);
    void tryReconnect();

private:
    void scheduleReconnect();
    void failAllPending(const QString& reason);

    QWebSocket m_socket;
    QTimer m_reconnectTimer;
    QUrl m_url;
    bool m_shouldReconnect = false;
    int m_backoffMs = 400;
    qint64 m_nextCmdId = 1;
    QHash<QString, ResponseCallback> m_pendingCallbacks;
};

}  // namespace deskpilot
