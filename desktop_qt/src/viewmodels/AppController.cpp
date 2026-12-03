#include "viewmodels/AppController.h"

#include <QCoreApplication>
#include <QEventLoop>
#include <QJsonArray>

namespace deskpilot {

AppController::AppController(QObject* parent)
    : QObject(parent),
      m_daemon(this),
      m_ipc(this),
      m_chatModel(this) {
    connect(&m_daemon, &DaemonManager::daemonStarted, this, [this](quint16 port, const QString& token) {
        emit statusMessage(QStringLiteral("后端服务已启动，正在建立本机 IPC 连接…"));
        m_ipc.connectToEndpoint(port, token);
    });
    connect(&m_daemon, &DaemonManager::daemonStopped, this, [this](int code) {
        if (!m_shuttingDown) {
            m_snapshot.serviceState = QStringLiteral("stopped");
            m_snapshot.feishuWs = QStringLiteral("stopped");
            emit snapshotUpdated(m_snapshot);
            emit statusMessage(QStringLiteral("后端服务已停止（exit=%1）").arg(code));
        }
    });
    connect(&m_daemon, &DaemonManager::daemonError, this, [this](const QString& msg) {
        emit statusMessage(QStringLiteral("后端异常：%1").arg(msg));
    });

    connect(&m_ipc, &IpcClient::connected, this, &AppController::onIpcConnected);
    connect(&m_ipc, &IpcClient::disconnected, this, &AppController::onIpcDisconnected);
    connect(&m_ipc, &IpcClient::eventReceived, this, &AppController::onEventReceived);

    m_pollTimer.setInterval(4000);
    connect(&m_pollTimer, &QTimer::timeout, this, &AppController::requestSnapshot);
}

AppController::~AppController() {
    gracefulShutdown();
}

void AppController::startManagedMode() {
    m_externalMode = false;
    startDaemon();
}

void AppController::connectExternalIpc(quint16 port, const QString& token) {
    m_externalMode = true;
    emit statusMessage(QStringLiteral("正在连接本机 IPC 127.0.0.1:%1…").arg(port));
    m_ipc.connectToEndpoint(port, token);
}

void AppController::startDaemon() {
    if (m_externalMode) return;
    m_snapshot.serviceState = QStringLiteral("starting");
    emit snapshotUpdated(m_snapshot);
    m_daemon.startDaemon();
}

void AppController::stopDaemon() {
    if (m_ipc.isConnected()) {
        m_ipc.sendCommand(QStringLiteral("service_stop"));
        QCoreApplication::processEvents(QEventLoop::AllEvents, 60);
    }
    m_ipc.disconnectFromEndpoint();
    if (!m_externalMode) {
        m_daemon.stopDaemon(800);
    }
    m_snapshot.serviceState = QStringLiteral("stopped");
    m_snapshot.feishuWs = QStringLiteral("stopped");
    emit snapshotUpdated(m_snapshot);
}

void AppController::restartDaemon() {
    if (m_externalMode) {
        m_ipc.sendCommand(QStringLiteral("service_restart"));
        return;
    }
    stopDaemon();
    QTimer::singleShot(350, this, &AppController::startDaemon);
}

void AppController::sendLocalCommand(const QString& text) {
    const QString trimmed = text.trimmed();
    if (trimmed.isEmpty()) return;
    QJsonObject params;
    params.insert(QStringLiteral("text"), trimmed);
    params.insert(QStringLiteral("mirror_to_feishu"), true);
    m_ipc.sendCommand(QStringLiteral("send_command"), params, [this](bool ok, const QJsonValue&, const QString& err) {
        if (!ok) {
            emit statusMessage(QStringLiteral("发送指令失败：%1").arg(err));
        }
    });
}

void AppController::approveCard(const QString& taskId, const QString& action, const QString& label) {
    QJsonObject params;
    params.insert(QStringLiteral("task_id"), taskId);
    params.insert(QStringLiteral("action"), action);
    params.insert(QStringLiteral("label"), label);
    m_ipc.sendCommand(QStringLiteral("approve_card"), params, [this, label](bool ok, const QJsonValue&, const QString& err) {
        if (ok) {
            m_snapshot.pendingApproval = ApprovalCardItem{};
            emit snapshotUpdated(m_snapshot);
            emit statusMessage(QStringLiteral("已提交审批结果：%1").arg(label));
        } else {
            emit statusMessage(QStringLiteral("审批提交失败：%1").arg(err));
        }
    });
}

void AppController::setDefaultAgent(const QString& agent) {
    QJsonObject params;
    params.insert(QStringLiteral("default_agent"), agent);
    m_ipc.sendCommand(QStringLiteral("set_default_agent"), params, [this](bool ok, const QJsonValue& data, const QString& err) {
        if (ok) {
            const QString canonical = data.toObject().value(QLatin1String("default_agent")).toString();
            if (!canonical.isEmpty()) {
                m_snapshot.defaultAgent = canonical;
                emit snapshotUpdated(m_snapshot);
                m_chatModel.appendSystemNote(QStringLiteral("默认委派智能体已切换为：%1").arg(canonical));
                emit statusMessage(QStringLiteral("默认委派智能体已保存并热切换：%1").arg(canonical));
            }
        } else {
            emit statusMessage(QStringLiteral("切换智能体失败：%1").arg(err));
        }
    });
}

void AppController::updateModels(const QString& reasoner, const QString& chat, const QString& flash) {
    QJsonObject params;
    params.insert(QStringLiteral("reasoner_model"), reasoner.trimmed());
    params.insert(QStringLiteral("chat_model"), chat.trimmed());
    params.insert(QStringLiteral("flash_model"), flash.trimmed());
    m_ipc.sendCommand(QStringLiteral("update_models"), params, [this](bool ok, const QJsonValue& data, const QString& err) {
        if (ok) {
            m_snapshot.models = ModelConfig::fromJson(data.toObject());
            emit snapshotUpdated(m_snapshot);
            m_chatModel.appendSystemNote(QStringLiteral("模型配置已更新：%1 / %2 / %3")
                                             .arg(m_snapshot.models.reasonerModel,
                                                  m_snapshot.models.chatModel,
                                                  m_snapshot.models.flashModel));
            emit statusMessage(QStringLiteral("模型配置已保存并热生效"));
        } else {
            emit statusMessage(QStringLiteral("保存模型配置失败：%1").arg(err));
        }
    });
}

void AppController::refreshBalance() {
    m_snapshot.balance.summaryText = QStringLiteral("正在查询余额…");
    emit snapshotUpdated(m_snapshot);
    m_ipc.sendCommand(QStringLiteral("refresh_balance"), {}, [this](bool ok, const QJsonValue& data, const QString& err) {
        if (ok && data.isObject()) {
            m_snapshot.balance = BalanceInfo::fromJson(data.toObject());
            emit snapshotUpdated(m_snapshot);
        } else {
            m_snapshot.balance.ok = false;
            m_snapshot.balance.summaryText = QStringLiteral("余额查询失败：%1").arg(err);
            emit snapshotUpdated(m_snapshot);
        }
    });
}

void AppController::resetTakeover() {
    m_ipc.sendCommand(QStringLiteral("reset_takeover"), {}, [this](bool ok, const QJsonValue&, const QString& err) {
        if (ok) {
            m_chatModel.appendSystemNote(QStringLiteral("已复位真人物理让权标志"));
            emit statusMessage(QStringLiteral("已复位真人物理让权"));
            requestSnapshot();
        } else {
            emit statusMessage(QStringLiteral("复位接管失败：%1").arg(err));
        }
    });
}

void AppController::clearHistory() {
    m_ipc.sendCommand(QStringLiteral("clear_history"), {}, [this](bool ok, const QJsonValue&, const QString& err) {
        if (ok) {
            m_chatModel.appendSystemNote(QStringLiteral("已清空跨轮对话记忆"));
            emit statusMessage(QStringLiteral("已清空对话记忆"));
            requestSnapshot();
        } else {
            emit statusMessage(QStringLiteral("清空记忆失败：%1").arg(err));
        }
    });
}

void AppController::takeScreenshot() {
    m_ipc.sendCommand(QStringLiteral("screenshot"), {}, [this](bool ok, const QJsonValue&, const QString& err) {
        if (!ok) {
            emit statusMessage(QStringLiteral("截屏失败：%1").arg(err));
        }
    });
}

void AppController::setStepMode(const QString& mode) {
    QJsonObject params;
    params.insert(QStringLiteral("step_mode"), mode);
    m_ipc.sendCommand(QStringLiteral("set_step_mode"), params, [this](bool ok, const QJsonValue& data, const QString& err) {
        if (ok && data.isObject()) {
            m_snapshot.agentRuntime.stepMode = data.toObject().value(QLatin1String("step_mode")).toString(QStringLiteral("auto"));
            emit snapshotUpdated(m_snapshot);
            emit statusMessage(m_snapshot.agentRuntime.stepMode == QLatin1String("step")
                                   ? QStringLiteral("已切换为「单步放行」调试模式")
                                   : QStringLiteral("已切换为「自动执行」模式"));
        } else {
            emit statusMessage(QStringLiteral("切换运行模式失败：%1").arg(err));
        }
    });
}

void AppController::setPermissionMode(const QString& mode) {
    QJsonObject params;
    params.insert(QStringLiteral("permission_mode"), mode);
    m_ipc.sendCommand(QStringLiteral("set_permission_mode"), params, [this](bool ok, const QJsonValue& data, const QString& err) {
        if (ok && data.isObject()) {
            const QString pm = data.toObject().value(QLatin1String("permission_mode")).toString(QStringLiteral("strict"));
            m_snapshot.agentRuntime.permissionMode = pm;
            emit snapshotUpdated(m_snapshot);
            if (pm == QLatin1String("full_access")) {
                emit statusMessage(QStringLiteral("🔓 已切换为「完全访问」模式（跳过全部审批，物理真人键鼠接管锁仍生效）"));
            } else if (pm == QLatin1String("auto_approve")) {
                emit statusMessage(QStringLiteral("⚡ 已切换为「智能免批」模式（仅保留合规硬停 + 高危 Shell 审批）"));
            } else {
                emit statusMessage(QStringLiteral("🛡️ 已切换为「严格护栏」模式"));
            }
        } else {
            emit statusMessage(QStringLiteral("切换访问权限失败：%1").arg(err));
        }
    });
}

void AppController::controlAgent(const QString& action) {
    QJsonObject params;
    params.insert(QStringLiteral("action"), action);
    m_ipc.sendCommand(QStringLiteral("agent_control"), params, [this, action](bool ok, const QJsonValue& data, const QString& err) {
        if (ok && data.isObject()) {
            const QJsonObject obj = data.toObject();
            const QJsonValue stVal = obj.value(QLatin1String("state"));
            if (stVal.isObject()) {
                m_snapshot.agentRuntime = AgentRuntimeState::fromJson(stVal.toObject());
                emit snapshotUpdated(m_snapshot);
            }
            if (!obj.value(QLatin1String("ok")).toBool(true)) {
                emit statusMessage(obj.value(QLatin1String("detail")).toString());
            } else {
                emit statusMessage(QStringLiteral("已发送专家控制指令：%1").arg(action));
            }
        } else {
            emit statusMessage(QStringLiteral("专家控制失败：%1").arg(err));
        }
    });
}

void AppController::requestSnapshot() {
    if (!m_ipc.isConnected()) return;
    m_ipc.sendCommand(QStringLiteral("get_snapshot"), {}, [this](bool ok, const QJsonValue& data, const QString&) {
        if (ok && data.isObject()) {
            applySnapshotJson(data.toObject());
        }
    });
}

void AppController::gracefulShutdown() {
    if (m_shuttingDown) return;
    m_shuttingDown = true;
    m_pollTimer.stop();
    if (m_ipc.isConnected() && !m_externalMode) {
        m_ipc.sendCommand(QStringLiteral("service_stop"));
        QCoreApplication::processEvents(QEventLoop::AllEvents, 60);
    }
    m_ipc.disconnectFromEndpoint();
    if (!m_externalMode) {
        m_daemon.stopDaemon(800);
    }
}

void AppController::onIpcConnected() {
    emit ipcConnected();
    emit statusMessage(QStringLiteral("已连接本机 IPC 后端，正在同步状态快照…"));
    requestSnapshot();
    refreshBalance();
    m_pollTimer.start();
}

void AppController::onIpcDisconnected() {
    m_pollTimer.stop();
    emit ipcDisconnected();
    if (!m_shuttingDown) {
        emit statusMessage(QStringLiteral("IPC 连接断开，正在自动重连…"));
    }
}

void AppController::onEventReceived(qint64 seq, const QString& kind, const QString& timeStr, const QJsonObject& payload) {
    ChatMessageItem msg;
    if (ChatMessageItem::fromEvent(seq, kind, timeStr, payload, msg)) {
        m_chatModel.appendMessage(msg);
    }

    if (kind == QLatin1String("approval_pending")) {
        m_snapshot.pendingApproval = ApprovalCardItem::fromJson(payload);
        emit snapshotUpdated(m_snapshot);
    } else if (kind == QLatin1String("approval_cleared")) {
        const QString tid = payload.value(QLatin1String("task_id")).toString();
        if (tid.isEmpty() || m_snapshot.pendingApproval.taskId == tid) {
            m_snapshot.pendingApproval = ApprovalCardItem{};
            emit snapshotUpdated(m_snapshot);
        }
    } else if (kind == QLatin1String("feishu_in") && payload.value(QLatin1String("msg_type")).toString() == QLatin1String("card_action")) {
        if (m_snapshot.pendingApproval.taskId == payload.value(QLatin1String("task_id")).toString()) {
            m_snapshot.pendingApproval = ApprovalCardItem{};
            emit snapshotUpdated(m_snapshot);
        }
    } else if (kind == QLatin1String("agent_step")) {
        m_snapshot.agentRuntime = AgentRuntimeState::fromJson(payload);
        emit snapshotUpdated(m_snapshot);
    } else if (kind == QLatin1String("service_state")) {
        const QString comp = payload.value(QLatin1String("component")).toString();
        const QString st = payload.value(QLatin1String("state")).toString();
        const QString detail = payload.value(QLatin1String("detail")).toString();
        if (comp == QLatin1String("daemon") && !st.isEmpty()) {
            m_snapshot.serviceState = st;
        } else if (comp == QLatin1String("feishu_ws") && !st.isEmpty()) {
            m_snapshot.feishuWs = st;
        } else if (comp == QLatin1String("agent")) {
            const QString ag = payload.value(QLatin1String("default_agent")).toString();
            if (!ag.isEmpty()) m_snapshot.defaultAgent = ag;
        }
        emit snapshotUpdated(m_snapshot);
        if (!detail.isEmpty()) emit statusMessage(detail);
    } else if (kind == QLatin1String("model_call")) {
        m_snapshot.modelStats.totalCalls += 1;
        const int ptok = payload.value(QLatin1String("prompt_tokens")).toInt(0);
        const int ctok = payload.value(QLatin1String("completion_tokens")).toInt(0);
        m_snapshot.modelStats.promptTokens += ptok;
        m_snapshot.modelStats.completionTokens += ctok;
        m_snapshot.modelStats.totalTokens = m_snapshot.modelStats.promptTokens + m_snapshot.modelStats.completionTokens;
        m_snapshot.modelStats.lastTier = payload.value(QLatin1String("tier")).toString();
        m_snapshot.modelStats.lastModel = payload.value(QLatin1String("model")).toString();
        m_snapshot.modelStats.lastElapsedMs = payload.value(QLatin1String("elapsed_ms")).toDouble(0.0);
        m_snapshot.modelStats.lastTimestamp = timeStr;
        emit snapshotUpdated(m_snapshot);
    }
}

void AppController::applySnapshotJson(const QJsonObject& dataObj) {
    m_snapshot = TelemetrySnapshot::fromJson(dataObj);
    const QJsonArray recent = dataObj.value(QLatin1String("recent_events")).toArray();
    for (const QJsonValue& v : recent) {
        if (!v.isObject()) continue;
        const QJsonObject ev = v.toObject();
        ChatMessageItem msg;
        if (ChatMessageItem::fromEvent(ev.value(QLatin1String("seq")).toInteger(0),
                                       ev.value(QLatin1String("kind")).toString(),
                                       ev.value(QLatin1String("time")).toString(),
                                       ev.value(QLatin1String("payload")).toObject(),
                                       msg)) {
            m_chatModel.appendMessage(msg);
        }
    }
    emit snapshotUpdated(m_snapshot);
}

}  // namespace deskpilot
