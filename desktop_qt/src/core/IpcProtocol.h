#pragma once

#include <QJsonArray>
#include <QJsonObject>
#include <QString>
#include <QStringList>
#include <QVector>

namespace deskpilot {

struct ChatMessageItem {
    qint64 seq = 0;
    QString timeStr;
    QString roleKind;   // "feishu_in" | "voice_in" | "desktop_in" | "agent_out" | "card" | "system"
    QString badge;
    QString body;
    bool alignRight = false;

    static bool fromEvent(qint64 seqVal,
                          const QString& kind,
                          const QString& timeVal,
                          const QJsonObject& payload,
                          ChatMessageItem& out) {
        out = ChatMessageItem{};
        out.seq = seqVal;
        out.timeStr = timeVal;

        if (kind == QLatin1String("feishu_in")) {
            const QString src = payload.value(QLatin1String("source")).toString();
            const QString mtype = payload.value(QLatin1String("msg_type")).toString();
            if (mtype == QLatin1String("audio_transcript")) {
                out.roleKind = QStringLiteral("voice_in");
                out.badge = QStringLiteral("飞书语音转写");
                out.body = payload.value(QLatin1String("text")).toString();
                out.alignRight = false;
                return !out.body.isEmpty();
            }
            if (mtype == QLatin1String("card_action")) {
                out.roleKind = QStringLiteral("card");
                out.badge = QStringLiteral("审批回执");
                const QString lbl = payload.value(QLatin1String("label")).toString(
                    payload.value(QLatin1String("action")).toString());
                out.body = QStringLiteral("任务 %1 已选择「%2」")
                               .arg(payload.value(QLatin1String("task_id")).toString(), lbl);
                out.alignRight = true;
                return true;
            }
            if (src == QLatin1String("desktop_ui")) {
                out.roleKind = QStringLiteral("desktop_in");
                out.badge = QStringLiteral("桌面直发");
                out.body = payload.value(QLatin1String("text")).toString();
                out.alignRight = true;
                return !out.body.isEmpty();
            }
            out.roleKind = QStringLiteral("feishu_in");
            out.badge = QStringLiteral("手机飞书");
            QString txt = payload.value(QLatin1String("text")).toString();
            if (txt.isEmpty()) {
                txt = payload.value(QLatin1String("file_name")).toString();
            }
            if (txt.isEmpty()) {
                txt = QStringLiteral("[%1]").arg(mtype.isEmpty() ? QStringLiteral("消息") : mtype);
            }
            out.body = txt;
            out.alignRight = false;
            return true;
        }

        if (kind == QLatin1String("feishu_out")) {
            const QString mtype = payload.value(QLatin1String("msg_type")).toString();
            out.alignRight = true;
            if (mtype == QLatin1String("text")) {
                out.roleKind = QStringLiteral("agent_out");
                out.badge = QStringLiteral("DeskPilot");
                out.body = payload.value(QLatin1String("text")).toString();
                return !out.body.isEmpty();
            }
            if (mtype == QLatin1String("image")) {
                out.roleKind = QStringLiteral("agent_out");
                out.badge = QStringLiteral("DeskPilot");
                const double kb = payload.value(QLatin1String("size_bytes")).toDouble() / 1024.0;
                out.body = QStringLiteral("已推送实时截图（%1 KB）").arg(kb, 0, 'f', 1);
                return true;
            }
            if (mtype == QLatin1String("file")) {
                out.roleKind = QStringLiteral("agent_out");
                out.badge = QStringLiteral("DeskPilot");
                out.body = QStringLiteral("已发送文件：%1")
                               .arg(payload.value(QLatin1String("file_name")).toString());
                return true;
            }
            if (mtype == QLatin1String("approval_card")) {
                out.roleKind = QStringLiteral("card");
                out.badge = QStringLiteral("红灯审批卡");
                out.body = QStringLiteral("%1：%2")
                               .arg(payload.value(QLatin1String("title")).toString(),
                                    payload.value(QLatin1String("summary")).toString());
                return true;
            }
            if (mtype == QLatin1String("progress_card")) {
                out.roleKind = QStringLiteral("system");
                out.badge = QStringLiteral("进度卡");
                out.body = payload.value(QLatin1String("title")).toString(QStringLiteral("任务进度更新"));
                return true;
            }
        }
        return false;
    }
};

struct ApprovalOption {
    QString action;
    QString label;
    QString type;
};

struct ApprovalCardItem {
    QString taskId;
    QString title;
    QString summary;
    QVector<ApprovalOption> options;

    bool isValid() const { return !taskId.isEmpty(); }

    static ApprovalCardItem fromJson(const QJsonObject& obj) {
        ApprovalCardItem item;
        item.taskId = obj.value(QLatin1String("task_id")).toString();
        item.title = obj.value(QLatin1String("title")).toString(QStringLiteral("待确认操作"));
        item.summary = obj.value(QLatin1String("summary")).toString();
        const QJsonArray arr = obj.value(QLatin1String("options")).toArray();
        for (const QJsonValue& v : arr) {
            if (!v.isObject()) continue;
            const QJsonObject o = v.toObject();
            ApprovalOption opt;
            opt.action = o.value(QLatin1String("action")).toString(QStringLiteral("approve"));
            opt.label = o.value(QLatin1String("label")).toString(opt.action);
            opt.type = o.value(QLatin1String("type")).toString(QStringLiteral("default"));
            item.options.push_back(opt);
        }
        return item;
    }
};

struct BalanceInfo {
    bool ok = false;
    bool supported = true;
    QString summaryText = QStringLiteral("等待刷新…");
    QString checkedAt;

    static BalanceInfo fromJson(const QJsonObject& obj) {
        BalanceInfo b;
        b.ok = obj.value(QLatin1String("ok")).toBool(false);
        b.supported = obj.value(QLatin1String("supported")).toBool(true);
        b.summaryText = obj.value(QLatin1String("summary_text")).toString(QStringLiteral("等待刷新…"));
        b.checkedAt = obj.value(QLatin1String("checked_at")).toString();
        return b;
    }
};

struct ModelConfig {
    QString reasonerModel = QStringLiteral("deepseek-v4-pro");
    QString chatModel = QStringLiteral("deepseek-flash");
    QString flashModel = QStringLiteral("deepseek-flash");

    static ModelConfig fromJson(const QJsonObject& obj) {
        ModelConfig m;
        m.reasonerModel = obj.value(QLatin1String("reasoner_model")).toString(m.reasonerModel);
        m.chatModel = obj.value(QLatin1String("chat_model")).toString(m.chatModel);
        m.flashModel = obj.value(QLatin1String("flash_model")).toString(m.flashModel);
        return m;
    }
};

struct ModelStats {
    int totalCalls = 0;
    int promptTokens = 0;
    int completionTokens = 0;
    int totalTokens = 0;
    QString lastTier;
    QString lastModel;
    double lastElapsedMs = 0.0;
    QString lastTimestamp;

    static ModelStats fromJson(const QJsonObject& obj) {
        ModelStats s;
        s.totalCalls = obj.value(QLatin1String("total_calls")).toInt(0);
        s.promptTokens = obj.value(QLatin1String("prompt_tokens")).toInt(0);
        s.completionTokens = obj.value(QLatin1String("completion_tokens")).toInt(0);
        s.totalTokens = obj.value(QLatin1String("total_tokens")).toInt(s.promptTokens + s.completionTokens);
        s.lastTier = obj.value(QLatin1String("last_tier")).toString();
        s.lastModel = obj.value(QLatin1String("last_model")).toString();
        s.lastElapsedMs = obj.value(QLatin1String("last_elapsed_ms")).toDouble(0.0);
        s.lastTimestamp = obj.value(QLatin1String("last_timestamp")).toString();
        return s;
    }
};

struct AgentRuntimeState {
    QString runId;
    QString state = QStringLiteral("idle");  // "idle" | "running" | "waiting_step" | "paused" | "paused_no_progress"
    int step = 0;
    int noProgressStreak = 0;
    int pauseThreshold = 4;
    QString tier = QStringLiteral("flash");
    QString model;
    QString thought;
    QString nextTool;
    QString nextArgsBrief;
    QString lastResultBrief;
    bool hasEffectMad = false;
    double effectMad = 0.0;
    QString stepMode = QStringLiteral("auto");         // "auto" | "step"
    QString permissionMode = QStringLiteral("strict"); // "strict" | "auto_approve" | "full_access"

    static AgentRuntimeState fromJson(const QJsonObject& obj) {
        AgentRuntimeState st;
        if (obj.isEmpty()) return st;
        st.runId = obj.value(QLatin1String("run_id")).toString();
        st.state = obj.value(QLatin1String("state")).toString(QStringLiteral("idle"));
        st.step = obj.value(QLatin1String("step")).toInt(0);
        st.noProgressStreak = obj.value(QLatin1String("no_progress_streak")).toInt(0);
        st.pauseThreshold = obj.value(QLatin1String("pause_threshold")).toInt(4);
        st.tier = obj.value(QLatin1String("tier")).toString(QStringLiteral("flash"));
        st.model = obj.value(QLatin1String("model")).toString();
        st.thought = obj.value(QLatin1String("thought")).toString();
        st.nextTool = obj.value(QLatin1String("next_tool")).toString();
        st.nextArgsBrief = obj.value(QLatin1String("next_args_brief")).toString();
        st.lastResultBrief = obj.value(QLatin1String("last_result_brief")).toString();
        const QJsonValue madVal = obj.value(QLatin1String("effect_mad"));
        if (madVal.isDouble()) {
            st.hasEffectMad = true;
            st.effectMad = madVal.toDouble();
        }
        st.stepMode = obj.value(QLatin1String("step_mode")).toString(QStringLiteral("auto"));
        st.permissionMode = obj.value(QLatin1String("permission_mode")).toString(QStringLiteral("strict"));
        return st;
    }
};

struct TelemetrySnapshot {
    QString serviceState = QStringLiteral("stopped");
    QString feishuWs = QStringLiteral("stopped");
    QString vramMb = QStringLiteral("0 MB");
    QString defaultAgent = QStringLiteral("antigravity");
    ModelConfig models;
    ModelStats modelStats;
    BalanceInfo balance;
    QString layer0Asr;
    QString layer1Observer;
    QString layer2CapBg;
    int layer2HistoryTurns = 0;
    bool layer3SeatLocked = false;
    bool layer3HumanTakeover = false;
    QString layer4Guardrails;
    ApprovalCardItem pendingApproval;
    AgentRuntimeState agentRuntime;
    QStringList recentArtifacts;

    static TelemetrySnapshot fromJson(const QJsonObject& obj) {
        TelemetrySnapshot snap;
        snap.serviceState = obj.value(QLatin1String("service_state")).toString(QStringLiteral("stopped"));
        snap.feishuWs = obj.value(QLatin1String("feishu_ws")).toString(QStringLiteral("stopped"));
        snap.vramMb = obj.value(QLatin1String("vram_mb")).toString(QStringLiteral("0 MB"));
        snap.defaultAgent = obj.value(QLatin1String("default_agent")).toString(QStringLiteral("antigravity"));
        snap.models = ModelConfig::fromJson(obj.value(QLatin1String("models")).toObject());
        snap.modelStats = ModelStats::fromJson(obj.value(QLatin1String("model_stats")).toObject());
        snap.balance = BalanceInfo::fromJson(obj.value(QLatin1String("balance")).toObject());

        const QJsonObject layers = obj.value(QLatin1String("layers")).toObject();
        snap.layer0Asr = layers.value(QLatin1String("layer0_asr")).toString();
        snap.layer1Observer = layers.value(QLatin1String("layer1_observer")).toString();
        snap.layer2CapBg = layers.value(QLatin1String("layer2_cap_bg")).toString();
        snap.layer2HistoryTurns = layers.value(QLatin1String("layer2_history_turns")).toInt(0);
        snap.layer3SeatLocked = layers.value(QLatin1String("layer3_seat_locked")).toBool(false);
        snap.layer3HumanTakeover = layers.value(QLatin1String("layer3_human_takeover")).toBool(false);
        snap.layer4Guardrails = layers.value(QLatin1String("layer4_guardrails")).toString();

        const QJsonValue apprVal = obj.value(QLatin1String("pending_approval"));
        if (apprVal.isObject()) {
            snap.pendingApproval = ApprovalCardItem::fromJson(apprVal.toObject());
        }

        const QJsonValue rtVal = obj.value(QLatin1String("agent_runtime"));
        if (rtVal.isObject()) {
            snap.agentRuntime = AgentRuntimeState::fromJson(rtVal.toObject());
        }

        const QJsonArray arts = obj.value(QLatin1String("recent_artifacts")).toArray();
        for (const QJsonValue& v : arts) {
            const QString p = v.toString();
            if (!p.isEmpty()) snap.recentArtifacts.push_back(p);
        }
        return snap;
    }
};

}  // namespace deskpilot
