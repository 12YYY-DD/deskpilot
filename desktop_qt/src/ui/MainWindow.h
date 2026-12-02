#pragma once

#include "core/IpcProtocol.h"
#include "viewmodels/AppController.h"

#include <QButtonGroup>
#include <QComboBox>
#include <QFrame>
#include <QHBoxLayout>
#include <QLabel>
#include <QLineEdit>
#include <QListView>
#include <QListWidget>
#include <QMainWindow>
#include <QPlainTextEdit>
#include <QPoint>
#include <QPushButton>
#include <QSystemTrayIcon>

namespace deskpilot {

class MainWindow : public QMainWindow {
    Q_OBJECT
public:
    explicit MainWindow(AppController* controller, bool enableTray = true, QWidget* parent = nullptr);
    ~MainWindow() override;

    void restoreAndRaise();

protected:
    void closeEvent(QCloseEvent* event) override;
    void mousePressEvent(QMouseEvent* event) override;
    void mouseMoveEvent(QMouseEvent* event) override;
    void mouseReleaseEvent(QMouseEvent* event) override;
    bool nativeEvent(const QByteArray& eventType, void* message, qintptr* result) override;

private slots:
    void onSnapshotUpdated(const deskpilot::TelemetrySnapshot& snap);
    void onStatusMessage(const QString& msg);
    void onSendClicked();
    void onAgentSegmentClicked(QAbstractButton* btn);
    void onSaveModelsClicked();
    void onOpenOutputsClicked();
    void onArtifactDoubleClicked(QListWidgetItem* item);
    void onTrayActivated(QSystemTrayIcon::ActivationReason reason);
    void onMinimizeToTrayClicked();
    void onExitRequested();

private:
    void buildUi();
    void setupTray();
    void loadExternalOrEmbeddedQss();
    void updateApprovalBanner(const ApprovalCardItem& appr);
    void updateAgentRunPanel(const AgentRuntimeState& rt);
    static void setPillStyle(QLabel* lbl, const QString& text, const char* kind);

    AppController* m_controller = nullptr;
    bool m_enableTray = true;
    bool m_forceQuit = false;
    bool m_dragging = false;
    QPoint m_dragOffset;

    // Custom title bar widgets
    QWidget* m_titleBar = nullptr;
    QLabel* m_titleAgentBadge = nullptr;
    QPushButton* m_btnMaxRestore = nullptr;

    // Toolbar status badges
    QLabel* m_lblServicePill = nullptr;
    QLabel* m_lblFeishuPill = nullptr;
    QLabel* m_lblVramPill = nullptr;

    // Left main chat, approval & live agent run panel widgets
    QFrame* m_approvalBanner = nullptr;
    QLabel* m_lblApprovalTitle = nullptr;
    QLabel* m_lblApprovalSummary = nullptr;
    QHBoxLayout* m_approvalBtnLayout = nullptr;
    QFrame* m_agentRunPanel = nullptr;
    QLabel* m_lblAgentStatePill = nullptr;
    QLabel* m_lblAgentProgress = nullptr;
    QComboBox* m_cmbPermMode = nullptr;
    QPushButton* m_btnModeAuto = nullptr;
    QPushButton* m_btnModeStep = nullptr;
    QPlainTextEdit* m_txtAgentThought = nullptr;
    QPushButton* m_btnAgentStepOnce = nullptr;
    QPushButton* m_btnAgentResume = nullptr;
    QPushButton* m_btnAgentPause = nullptr;
    QPushButton* m_btnAgentStop = nullptr;
    QListView* m_chatView = nullptr;
    QLineEdit* m_cmdInput = nullptr;

    // Right panel: Default Agent segmented toggle
    QButtonGroup* m_agentGroup = nullptr;
    QPushButton* m_btnAgentAgy = nullptr;
    QPushButton* m_btnAgentChatGpt = nullptr;

    // Right panel: Balance & 3-tier models
    QLabel* m_lblBalance = nullptr;
    QComboBox* m_cmbReasoner = nullptr;
    QComboBox* m_cmbChat = nullptr;
    QComboBox* m_cmbFlash = nullptr;
    QLabel* m_lblModelStats = nullptr;
    QLabel* m_lblLastCall = nullptr;

    // Right panel: 5-layer telemetry & artifacts
    QLabel* m_lblLayer0 = nullptr;
    QLabel* m_lblLayer1 = nullptr;
    QLabel* m_lblLayer2 = nullptr;
    QLabel* m_lblLayer3 = nullptr;
    QLabel* m_lblLayer4 = nullptr;
    QListWidget* m_artifactList = nullptr;

    // Status bar & system tray
    QLabel* m_statusLabel = nullptr;
    QSystemTrayIcon* m_trayIcon = nullptr;
};

}  // namespace deskpilot
