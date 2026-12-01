#include "core/IpcClient.h"

#include <QJsonDocument>
#include <QJsonValue>
#include <QUrlQuery>

namespace deskpilot {

IpcClient::IpcClient(QObject* parent) : QObject(parent) {
    m_reconnectTimer.setSingleShot(true);
    connect(&m_reconnectTimer, &QTimer::timeout, this, &IpcClient::tryReconnect);

    connect(&m_socket, &QWebSocket::connected, this, &IpcClient::onConnected);
    connect(&m_socket, &QWebSocket::disconnected, this, &IpcClient::onDisconnected);
    connect(&m_socket, &QWebSocket::textMessageReceived, this, &IpcClient::onTextMessageReceived);
    connect(&m_socket, &QWebSocket::errorOccurred, this, &IpcClient::onErrorOccurred);
}

IpcClient::~IpcClient() {
    disconnectFromEndpoint();
}

void IpcClient::connectToEndpoint(quint16 port, const QString& token) {
    m_reconnectTimer.stop();
    m_shouldReconnect = true;
    m_backoffMs = 400;

    QUrl url;
    url.setScheme(QStringLiteral("ws"));
    url.setHost(QStringLiteral("127.0.0.1"));
    url.setPort(static_cast<int>(port));
    QUrlQuery query;
    query.addQueryItem(QStringLiteral("token"), token);
    url.setQuery(query);
    m_url = url;

    if (m_socket.state() != QAbstractSocket::UnconnectedState) {
        m_socket.abort();
    }
    m_socket.open(m_url);
}

void IpcClient::disconnectFromEndpoint() {
    m_shouldReconnect = false;
    m_reconnectTimer.stop();
    failAllPending(QStringLiteral("Disconnected"));
    if (m_socket.state() != QAbstractSocket::UnconnectedState) {
        m_socket.close();
    }
}

bool IpcClient::isConnected() const {
    return m_socket.state() == QAbstractSocket::ConnectedState;
}

void IpcClient::sendCommand(const QString& method, const QJsonObject& params, ResponseCallback callback) {
    if (!isConnected()) {
        if (callback) {
            callback(false, QJsonValue::Null, QStringLiteral("IPC 未连接"));
        }
        return;
    }

    const QString id = QString::number(m_nextCmdId++);
    if (callback) {
        m_pendingCallbacks.insert(id, std::move(callback));
    }

    QJsonObject req;
    req.insert(QStringLiteral("type"), QStringLiteral("cmd"));
    req.insert(QStringLiteral("id"), id);
    req.insert(QStringLiteral("method"), method);
    req.insert(QStringLiteral("params"), params);

    const QByteArray payload = QJsonDocument(req).toJson(QJsonDocument::Compact);
    m_socket.sendTextMessage(QString::fromUtf8(payload));
}

void IpcClient::onConnected() {
    m_backoffMs = 400;
    m_reconnectTimer.stop();
    emit connected();
}

void IpcClient::onDisconnected() {
    failAllPending(QStringLiteral("IPC 连接已断开"));
    emit disconnected();
    scheduleReconnect();
}

void IpcClient::onErrorOccurred(QAbstractSocket::SocketError /*error*/) {
    emit transportError(m_socket.errorString());
    if (!isConnected()) {
        scheduleReconnect();
    }
}

void IpcClient::tryReconnect() {
    if (!m_shouldReconnect || !m_url.isValid()) return;
    if (m_socket.state() == QAbstractSocket::UnconnectedState) {
        m_socket.open(m_url);
    }
}

void IpcClient::scheduleReconnect() {
    if (!m_shouldReconnect || !m_url.isValid()) return;
    if (!m_reconnectTimer.isActive()) {
        m_reconnectTimer.start(m_backoffMs);
        m_backoffMs = qMin(5000, m_backoffMs * 2);
    }
}

void IpcClient::failAllPending(const QString& reason) {
    const auto callbacks = m_pendingCallbacks;
    m_pendingCallbacks.clear();
    for (const auto& cb : callbacks) {
        if (cb) cb(false, QJsonValue::Null, reason);
    }
}

void IpcClient::onTextMessageReceived(const QString& message) {
    QJsonParseError err{};
    const QJsonDocument doc = QJsonDocument::fromJson(message.toUtf8(), &err);
    if (err.error != QJsonParseError::NoError || !doc.isObject()) {
        return;
    }

    const QJsonObject obj = doc.object();
    const QString type = obj.value(QLatin1String("type")).toString();

    if (type == QLatin1String("resp")) {
        const QString id = obj.value(QLatin1String("id")).toString();
        auto it = m_pendingCallbacks.find(id);
        if (it != m_pendingCallbacks.end()) {
            ResponseCallback cb = std::move(it.value());
            m_pendingCallbacks.erase(it);
            if (cb) {
                cb(obj.value(QLatin1String("ok")).toBool(false),
                   obj.value(QLatin1String("data")),
                   obj.value(QLatin1String("error")).toString());
            }
        }
        return;
    }

    if (type == QLatin1String("event")) {
        const qint64 seq = obj.value(QLatin1String("seq")).toInteger(0);
        const QString kind = obj.value(QLatin1String("kind")).toString();
        const QString timeStr = obj.value(QLatin1String("time")).toString();
        const QJsonObject payload = obj.value(QLatin1String("payload")).toObject();
        emit eventReceived(seq, kind, timeStr, payload);
    }
}

}  // namespace deskpilot
