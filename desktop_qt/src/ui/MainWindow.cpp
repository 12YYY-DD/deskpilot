#include "ui/MainWindow.h"
#include "ui/ChatBubbleDelegate.h"
#include "ui/WinBackdrop.h"

#include <QApplication>
#include <QCloseEvent>
#include <QCoreApplication>
#include <QDesktopServices>
#include <QDir>
#include <QEventLoop>
#include <QFile>
#include <QFileInfo>
#include <QGridLayout>
#include <QIcon>
#include <QMenu>
#include <QMouseEvent>
#include <QPalette>
#include <QProcess>
#include <QSignalBlocker>
#include <QSplitter>
#include <QStyle>
#include <QStyleFactory>
#include <QUrl>
#include <QVBoxLayout>

#ifdef Q_OS_WIN
#include <windows.h>
#include <windowsx.h>
#endif

namespace deskpilot {

MainWindow::MainWindow(AppController* controller, bool enableTray, QWidget* parent)
    : QMainWindow(parent),
      m_controller(controller),
      m_enableTray(enableTray) {
    setWindowTitle(QStringLiteral("DeskPilot 桌面控制中心"));
    setWindowIcon(QIcon(QStringLiteral(":/assets/logo.svg")));
    setWindowFlags(Qt::Window | Qt::FramelessWindowHint | Qt::WindowMinimizeButtonHint | Qt::WindowMaximizeButtonHint);
    setAttribute(Qt::WA_TranslucentBackground, true);
    resize(1220, 770);
    setMinimumSize(960, 620);

    buildUi();
    loadExternalOrEmbeddedQss();
    applyLightGlassBackdrop(this);

    if (m_enableTray) {
        setupTray();
    }

    connect(m_controller, &AppController::snapshotUpdated, this, &MainWindow::onSnapshotUpdated);
    connect(m_controller, &AppController::statusMessage, this, &MainWindow::onStatusMessage);
    connect(m_controller->chatModel(), &QAbstractItemModel::rowsInserted, this, [this]() {
        m_chatView->scrollToBottom();
    });
}

MainWindow::~MainWindow() = default;

void MainWindow::loadExternalOrEmbeddedQss() {
    const QString externalPath = m_controller->repoRoot() + QStringLiteral("/desktop_qt/resources/styles/light_glass.qss");
    QString qss;
    QFile extFile(externalPath);
    if (extFile.open(QIODevice::ReadOnly | QIODevice::Text)) {
        qss = QString::fromUtf8(extFile.readAll());
    } else {
        QFile resFile(QStringLiteral(":/styles/light_glass.qss"));
        if (resFile.open(QIODevice::ReadOnly | QIODevice::Text)) {
            qss = QString::fromUtf8(resFile.readAll());
        }
    }
    if (!qss.isEmpty()) {
        qApp->setStyleSheet(qss);
    }
}

void MainWindow::setPillStyle(QLabel* lbl, const QString& text, const char* kind) {
    lbl->setText(text);
    lbl->setProperty("pill", QString::fromLatin1(kind));
    lbl->style()->unpolish(lbl);
    lbl->style()->polish(lbl);
}

void MainWindow::buildUi() {
    auto* root = new QFrame(this);
    root->setObjectName(QStringLiteral("RootSurface"));
    setCentralWidget(root);

    auto* rootLayout = new QVBoxLayout(root);
    rootLayout->setContentsMargins(0, 0, 0, 0);
    rootLayout->setSpacing(0);

    // -------------------------------------------------------------------------
    // 1. Frameless Custom Light Title Bar
    // -------------------------------------------------------------------------
    m_titleBar = new QWidget(root);
    m_titleBar->setObjectName(QStringLiteral("TitleBar"));
    m_titleBar->setFixedHeight(44);
    auto* titleLay = new QHBoxLayout(m_titleBar);
    titleLay->setContentsMargins(14, 0, 10, 0);
    titleLay->setSpacing(8);

    auto* logoLbl = new QLabel(m_titleBar);
    logoLbl->setPixmap(QIcon(QStringLiteral(":/assets/logo.svg")).pixmap(24, 24));
    titleLay->addWidget(logoLbl);

    auto* titleLbl = new QLabel(QStringLiteral("DeskPilot 桌面控制中心"), m_titleBar);
    titleLbl->setObjectName(QStringLiteral("AppTitleLabel"));
    titleLay->addWidget(titleLbl);

    m_titleAgentBadge = new QLabel(QStringLiteral("当前智能体：Antigravity"), m_titleBar);
    setPillStyle(m_titleAgentBadge, QStringLiteral("当前智能体：Antigravity"), "info");
    titleLay->addWidget(m_titleAgentBadge);
    titleLay->addStretch(1);

    auto* btnTray = new QPushButton(QStringLiteral("后台托盘"), m_titleBar);
    btnTray->setObjectName(QStringLiteral("WinTrayBtn"));
    btnTray->setToolTip(QStringLiteral("隐藏窗口至系统托盘继续后台值守"));
    connect(btnTray, &QPushButton::clicked, this, &MainWindow::onMinimizeToTrayClicked);

    auto* btnMin = new QPushButton(QStringLiteral("—"), m_titleBar);
    btnMin->setObjectName(QStringLiteral("WinCtrlBtn"));
    connect(btnMin, &QPushButton::clicked, this, &QWidget::showMinimized);

    m_btnMaxRestore = new QPushButton(QStringLiteral("□"), m_titleBar);
    m_btnMaxRestore->setObjectName(QStringLiteral("WinCtrlBtn"));
    connect(m_btnMaxRestore, &QPushButton::clicked, this, [this]() {
        if (isMaximized()) {
            showNormal();
            m_btnMaxRestore->setText(QStringLiteral("□"));
        } else {
            showMaximized();
            m_btnMaxRestore->setText(QStringLiteral("❐"));
        }
    });

    auto* btnClose = new QPushButton(QStringLiteral("✕"), m_titleBar);
    btnClose->setObjectName(QStringLiteral("WinCloseBtn"));
    connect(btnClose, &QPushButton::clicked, this, &QWidget::close);

    titleLay->addWidget(btnTray);
    titleLay->addWidget(btnMin);
    titleLay->addWidget(m_btnMaxRestore);
    titleLay->addWidget(btnClose);
    rootLayout->addWidget(m_titleBar);

    // -------------------------------------------------------------------------
    // 2. Top Status & Control Strip
    // -------------------------------------------------------------------------
    auto* strip = new QWidget(root);
    strip->setObjectName(QStringLiteral("ToolbarStrip"));
    auto* stripLay = new QHBoxLayout(strip);
    stripLay->setContentsMargins(14, 7, 14, 7);
    stripLay->setSpacing(6);

    m_lblServicePill = new QLabel(strip);
    setPillStyle(m_lblServicePill, QStringLiteral("● 连接中"), "warn");
    m_lblFeishuPill = new QLabel(strip);
    setPillStyle(m_lblFeishuPill, QStringLiteral("飞书: 离线"), "warn");
    m_lblVramPill = new QLabel(strip);
    setPillStyle(m_lblVramPill, QStringLiteral("后端显存: 0 MB"), "ok");

    stripLay->addWidget(m_lblServicePill);
    stripLay->addWidget(m_lblFeishuPill);
    stripLay->addWidget(m_lblVramPill);
    stripLay->addStretch(1);

    auto* btnStart = new QPushButton(QStringLiteral("启动"), strip);
    btnStart->setProperty("primary", true);
    connect(btnStart, &QPushButton::clicked, m_controller, &AppController::startDaemon);

    auto* btnStop = new QPushButton(QStringLiteral("停止"), strip);
    btnStop->setProperty("danger", true);
    connect(btnStop, &QPushButton::clicked, m_controller, &AppController::stopDaemon);

    auto* btnRestart = new QPushButton(QStringLiteral("重启"), strip);
    connect(btnRestart, &QPushButton::clicked, m_controller, &AppController::restartDaemon);

    auto* btnReset = new QPushButton(QIcon(QStringLiteral(":/assets/reset.svg")), QStringLiteral("复位接管"), strip);
    connect(btnReset, &QPushButton::clicked, m_controller, &AppController::resetTakeover);

    auto* btnShot = new QPushButton(QIcon(QStringLiteral(":/assets/screenshot.svg")), QStringLiteral("立即截屏"), strip);
    connect(btnShot, &QPushButton::clicked, m_controller, &AppController::takeScreenshot);

    auto* btnOutputs = new QPushButton(QStringLiteral("打开 outputs"), strip);
    connect(btnOutputs, &QPushButton::clicked, this, &MainWindow::onOpenOutputsClicked);

    auto* btnClearHist = new QPushButton(QStringLiteral("清空记忆"), strip);
    connect(btnClearHist, &QPushButton::clicked, m_controller, &AppController::clearHistory);

    stripLay->addWidget(btnStart);
    stripLay->addWidget(btnStop);
    stripLay->addWidget(btnRestart);
    stripLay->addWidget(btnReset);
    stripLay->addWidget(btnShot);
    stripLay->addWidget(btnOutputs);
    stripLay->addWidget(btnClearHist);
    rootLayout->addWidget(strip);

    // -------------------------------------------------------------------------
    // 3. Main Split Body (Left: Feishu Sync Chat | Right: Agent / Models / Telemetry)
    // -------------------------------------------------------------------------
    auto* splitter = new QSplitter(Qt::Horizontal, root);
    splitter->setChildrenCollapsible(false);
    splitter->setContentsMargins(12, 10, 12, 10);

    // --- Left Main Card ---
    auto* leftCard = new QFrame(splitter);
    leftCard->setProperty("card", true);
    auto* leftLay = new QVBoxLayout(leftCard);
    leftLay->setContentsMargins(12, 10, 12, 10);
    leftLay->setSpacing(8);

    auto* leftHdr = new QHBoxLayout();
    auto* feishuIcon = new QLabel(leftCard);
    feishuIcon->setPixmap(QIcon(QStringLiteral(":/assets/feishu.svg")).pixmap(18, 18));
    auto* leftTitle = new QLabel(QStringLiteral("飞书双向同步消息流（手机指令 / 语音转写 / 回执 / 本地直发）"), leftCard);
    leftTitle->setProperty("sectionTitle", true);
    auto* btnClearChat = new QPushButton(QStringLiteral("清屏"), leftCard);
    connect(btnClearChat, &QPushButton::clicked, m_controller->chatModel(), &ChatMessageModel::clear);
    leftHdr->addWidget(feishuIcon);
    leftHdr->addWidget(leftTitle);
    leftHdr->addStretch(1);
    leftHdr->addWidget(btnClearChat);
    leftLay->addLayout(leftHdr);

    // Collapsible inline red-light Approval Banner
    m_approvalBanner = new QFrame(leftCard);
    m_approvalBanner->setObjectName(QStringLiteral("ApprovalBanner"));
    m_approvalBanner->setVisible(false);
    auto* apprLay = new QVBoxLayout(m_approvalBanner);
    apprLay->setContentsMargins(10, 8, 10, 8);
    apprLay->setSpacing(5);
    m_lblApprovalTitle = new QLabel(m_approvalBanner);
    m_lblApprovalTitle->setStyleSheet(QStringLiteral("font-weight:700; color:#B91C1C;"));
    m_lblApprovalSummary = new QLabel(m_approvalBanner);
    m_lblApprovalSummary->setWordWrap(true);
    m_approvalBtnLayout = new QHBoxLayout();
    m_approvalBtnLayout->setSpacing(8);
    apprLay->addWidget(m_lblApprovalTitle);
    apprLay->addWidget(m_lblApprovalSummary);
    apprLay->addLayout(m_approvalBtnLayout);
    leftLay->addWidget(m_approvalBanner);

    // Live Expert Thinking & Single-Step Control Panel
    m_agentRunPanel = new QFrame(leftCard);
    m_agentRunPanel->setObjectName(QStringLiteral("AgentRunPanel"));
    auto* runLay = new QVBoxLayout(m_agentRunPanel);
    runLay->setContentsMargins(10, 8, 10, 8);
    runLay->setSpacing(6);

    auto* runTop = new QHBoxLayout();
    runTop->setSpacing(6);
    m_lblAgentStatePill = new QLabel(m_agentRunPanel);
    setPillStyle(m_lblAgentStatePill, QStringLiteral("空闲"), "info");
    m_lblAgentProgress = new QLabel(QStringLiteral("第 0 步 | 无进展 0/4 | flash"), m_agentRunPanel);
    m_lblAgentProgress->setProperty("muted", true);

    m_btnModeAuto = new QPushButton(QStringLiteral("自动"), m_agentRunPanel);
    m_btnModeAuto->setCheckable(true);
    m_btnModeAuto->setChecked(true);
    m_btnModeStep = new QPushButton(QStringLiteral("单步放行"), m_agentRunPanel);
    m_btnModeStep->setCheckable(true);
    auto* modeGrp = new QButtonGroup(this);
    modeGrp->setExclusive(true);
    modeGrp->addButton(m_btnModeAuto);
    modeGrp->addButton(m_btnModeStep);
    connect(m_btnModeAuto, &QPushButton::clicked, this, [this]() {
        m_controller->setStepMode(QStringLiteral("auto"));
    });
    connect(m_btnModeStep, &QPushButton::clicked, this, [this]() {
        m_controller->setStepMode(QStringLiteral("step"));
    });

    m_cmbPermMode = new QComboBox(m_agentRunPanel);
    m_cmbPermMode->setObjectName(QStringLiteral("PermModeCombo"));
    m_cmbPermMode->addItem(QStringLiteral("🛡️ 严格护栏"), QStringLiteral("strict"));
    m_cmbPermMode->addItem(QStringLiteral("⚡ 智能免批"), QStringLiteral("auto_approve"));
    m_cmbPermMode->addItem(QStringLiteral("🔓 完全访问"), QStringLiteral("full_access"));
    m_cmbPermMode->setToolTip(QStringLiteral("三档访问权限：严格护栏 / 智能免批 / 完全访问（物理真人接管锁始终生效）"));
    connect(m_cmbPermMode, &QComboBox::currentIndexChanged, this, [this](int idx) {
        if (idx < 0) return;
        const QString mode = m_cmbPermMode->itemData(idx).toString();
        if (!mode.isEmpty()) {
            m_controller->setPermissionMode(mode);
        }
    });

    runTop->addWidget(m_lblAgentStatePill);
    runTop->addWidget(m_lblAgentProgress);
    runTop->addStretch(1);
    runTop->addWidget(m_cmbPermMode);
    runTop->addWidget(m_btnModeAuto);
    runTop->addWidget(m_btnModeStep);
    runLay->addLayout(runTop);

    m_txtAgentThought = new QPlainTextEdit(m_agentRunPanel);
    m_txtAgentThought->setObjectName(QStringLiteral("AgentThoughtBox"));
    m_txtAgentThought->setReadOnly(true);
    m_txtAgentThought->setFixedHeight(64);
    m_txtAgentThought->setPlainText(QStringLiteral("思考：等待任务启动…\n下一步：暂无"));
    runLay->addWidget(m_txtAgentThought);

    auto* runCtrlRow = new QHBoxLayout();
    runCtrlRow->setSpacing(6);
    m_btnAgentStepOnce = new QPushButton(QStringLiteral("▶ 单步放行"), m_agentRunPanel);
    m_btnAgentStepOnce->setProperty("primary", true);
    m_btnAgentResume = new QPushButton(QStringLiteral("⏩ 继续"), m_agentRunPanel);
    m_btnAgentPause = new QPushButton(QStringLiteral("⏸ 暂停"), m_agentRunPanel);
    m_btnAgentStop = new QPushButton(QStringLiteral("⏹ 停止任务"), m_agentRunPanel);
    m_btnAgentStop->setProperty("danger", true);
    connect(m_btnAgentStepOnce, &QPushButton::clicked, this, [this]() { m_controller->controlAgent(QStringLiteral("step_once")); });
    connect(m_btnAgentResume, &QPushButton::clicked, this, [this]() { m_controller->controlAgent(QStringLiteral("resume")); });
    connect(m_btnAgentPause, &QPushButton::clicked, this, [this]() { m_controller->controlAgent(QStringLiteral("pause")); });
    connect(m_btnAgentStop, &QPushButton::clicked, this, [this]() { m_controller->controlAgent(QStringLiteral("stop")); });
    m_btnAgentStepOnce->setEnabled(false);
    m_btnAgentResume->setEnabled(false);
    m_btnAgentPause->setEnabled(false);
    m_btnAgentStop->setEnabled(false);
    runCtrlRow->addWidget(m_btnAgentStepOnce);
    runCtrlRow->addWidget(m_btnAgentResume);
    runCtrlRow->addWidget(m_btnAgentPause);
    runCtrlRow->addStretch(1);
    runCtrlRow->addWidget(m_btnAgentStop);
    runLay->addLayout(runCtrlRow);
    leftLay->addWidget(m_agentRunPanel);

    m_chatView = new QListView(leftCard);
    m_chatView->setObjectName(QStringLiteral("ChatListView"));
    m_chatView->setModel(m_controller->chatModel());
    m_chatView->setItemDelegate(new ChatBubbleDelegate(m_chatView));
    m_chatView->setVerticalScrollMode(QAbstractItemView::ScrollPerPixel);
    m_chatView->setResizeMode(QListView::Adjust);
    m_chatView->setSelectionMode(QAbstractItemView::NoSelection);
    m_chatView->setSpacing(2);
    leftLay->addWidget(m_chatView, 1);

    auto* inputRow = new QHBoxLayout();
    inputRow->setSpacing(8);
    m_cmdInput = new QLineEdit(leftCard);
    m_cmdInput->setPlaceholderText(QStringLiteral("在此输入桌面本地直发指令，按 Enter 执行（与手机飞书共用同一套流水线）…"));
    connect(m_cmdInput, &QLineEdit::returnPressed, this, &MainWindow::onSendClicked);
    auto* btnSend = new QPushButton(QIcon(QStringLiteral(":/assets/send.svg")), QStringLiteral("发送"), leftCard);
    btnSend->setProperty("primary", true);
    connect(btnSend, &QPushButton::clicked, this, &MainWindow::onSendClicked);
    inputRow->addWidget(m_cmdInput, 1);
    inputRow->addWidget(btnSend);
    leftLay->addLayout(inputRow);

    // --- Right Column ---
    auto* rightCol = new QWidget(splitter);
    auto* rightLay = new QVBoxLayout(rightCol);
    rightLay->setContentsMargins(6, 0, 0, 0);
    rightLay->setSpacing(10);

    // Card 1: Default Agent Segmented Selector
    auto* agentCard = new QFrame(rightCol);
    agentCard->setProperty("card", true);
    auto* agentLay = new QVBoxLayout(agentCard);
    agentLay->setContentsMargins(12, 10, 12, 10);
    agentLay->setSpacing(6);
    auto* agentTitle = new QLabel(QStringLiteral("默认委派智能体（即时热切换并持久化）"), agentCard);
    agentTitle->setProperty("sectionTitle", true);
    agentLay->addWidget(agentTitle);

    auto* segBox = new QFrame(agentCard);
    segBox->setObjectName(QStringLiteral("AgentSegmentBox"));
    auto* segLay = new QHBoxLayout(segBox);
    segLay->setContentsMargins(3, 3, 3, 3);
    segLay->setSpacing(4);

    m_agentGroup = new QButtonGroup(this);
    m_agentGroup->setExclusive(true);

    m_btnAgentAgy = new QPushButton(QIcon(QStringLiteral(":/assets/antigravity.svg")), QStringLiteral("Antigravity"), segBox);
    m_btnAgentAgy->setCheckable(true);
    m_btnAgentAgy->setChecked(true);
    m_btnAgentAgy->setProperty("segment", true);
    m_btnAgentAgy->setProperty("agentId", QStringLiteral("antigravity"));

    m_btnAgentChatGpt = new QPushButton(QIcon(QStringLiteral(":/assets/chatgpt.svg")), QStringLiteral("ChatGPT 桌面端"), segBox);
    m_btnAgentChatGpt->setCheckable(true);
    m_btnAgentChatGpt->setProperty("segment", true);
    m_btnAgentChatGpt->setProperty("agentId", QStringLiteral("chatgpt_desktop"));

    m_agentGroup->addButton(m_btnAgentAgy);
    m_agentGroup->addButton(m_btnAgentChatGpt);
    connect(m_agentGroup, &QButtonGroup::buttonClicked, this, &MainWindow::onAgentSegmentClicked);

    segLay->addWidget(m_btnAgentAgy, 1);
    segLay->addWidget(m_btnAgentChatGpt, 1);
    agentLay->addWidget(segBox);
    rightLay->addWidget(agentCard);

    // Card 2: Balance & 3-Tier Models
    auto* modelCard = new QFrame(rightCol);
    modelCard->setProperty("card", true);
    auto* modelLay = new QVBoxLayout(modelCard);
    modelLay->setContentsMargins(12, 10, 12, 10);
    modelLay->setSpacing(6);

    auto* balHdr = new QHBoxLayout();
    auto* balIcon = new QLabel(modelCard);
    balIcon->setPixmap(QIcon(QStringLiteral(":/assets/balance.svg")).pixmap(17, 17));
    auto* balTitle = new QLabel(QStringLiteral("账户余额与三档模型"), modelCard);
    balTitle->setProperty("sectionTitle", true);
    auto* btnRefBal = new QPushButton(QStringLiteral("刷新余额"), modelCard);
    connect(btnRefBal, &QPushButton::clicked, m_controller, &AppController::refreshBalance);
    balHdr->addWidget(balIcon);
    balHdr->addWidget(balTitle);
    balHdr->addStretch(1);
    balHdr->addWidget(btnRefBal);
    modelLay->addLayout(balHdr);

    m_lblBalance = new QLabel(QStringLiteral("余额：等待连接…"), modelCard);
    m_lblBalance->setWordWrap(true);
    modelLay->addWidget(m_lblBalance);

    const QStringList presets = {
        QStringLiteral("deepseek-v4-pro"),
        QStringLiteral("deepseek-flash"),
        QStringLiteral("deepseek-reasoner"),
        QStringLiteral("deepseek-chat"),
    };
    auto* grid = new QGridLayout();
    grid->setSpacing(5);
    auto makeCombo = [&](const QString& label, int row) -> QComboBox* {
        auto* l = new QLabel(label, modelCard);
        l->setProperty("muted", true);
        auto* cb = new QComboBox(modelCard);
        cb->setEditable(true);
        cb->addItems(presets);
        grid->addWidget(l, row, 0);
        grid->addWidget(cb, row, 1);
        return cb;
    };
    m_cmbReasoner = makeCombo(QStringLiteral("深度推理"), 0);
    m_cmbChat = makeCombo(QStringLiteral("常规决策"), 1);
    m_cmbFlash = makeCombo(QStringLiteral("视觉快反"), 2);
    grid->setColumnStretch(1, 1);
    modelLay->addLayout(grid);

    auto* saveRow = new QHBoxLayout();
    saveRow->addStretch(1);
    auto* btnSaveModels = new QPushButton(QStringLiteral("保存并切换模型"), modelCard);
    btnSaveModels->setProperty("primary", true);
    connect(btnSaveModels, &QPushButton::clicked, this, &MainWindow::onSaveModelsClicked);
    saveRow->addWidget(btnSaveModels);
    modelLay->addLayout(saveRow);

    m_lblModelStats = new QLabel(QStringLiteral("调用：0 次 | Tokens：0 (in 0 / out 0)"), modelCard);
    m_lblModelStats->setProperty("muted", true);
    m_lblLastCall = new QLabel(QStringLiteral("最近调用：暂无"), modelCard);
    m_lblLastCall->setProperty("muted", true);
    modelLay->addWidget(m_lblModelStats);
    modelLay->addWidget(m_lblLastCall);
    rightLay->addWidget(modelCard);

    // Card 3: 5-Layer Telemetry & Recent Outputs
    auto* teleCard = new QFrame(rightCol);
    teleCard->setProperty("card", true);
    auto* teleLay = new QVBoxLayout(teleCard);
    teleLay->setContentsMargins(12, 10, 12, 10);
    teleLay->setSpacing(4);

    auto* teleTitle = new QLabel(QStringLiteral("五层运行遥测与近期产物 (outputs/)"), teleCard);
    teleTitle->setProperty("sectionTitle", true);
    teleLay->addWidget(teleTitle);

    m_lblLayer0 = new QLabel(QStringLiteral("L0 Gateway/ASR：待同步"), teleCard);
    m_lblLayer1 = new QLabel(QStringLiteral("L1 Observer：GDI BitBlt -> PrintWindow (0 MB) + UIA"), teleCard);
    m_lblLayer2 = new QLabel(QStringLiteral("L2 Scheduler：CAP_BG 0/4 | 对话记忆 0 轮"), teleCard);
    m_lblLayer3 = new QLabel(QStringLiteral("L3 Executor：SeatLock 空闲 | 真人接管 否"), teleCard);
    m_lblLayer4 = new QLabel(QStringLiteral("L4 Guardrails：红绿灯护栏 + 合规门禁 启用"), teleCard);
    for (QLabel* l : {m_lblLayer0, m_lblLayer1, m_lblLayer2, m_lblLayer3, m_lblLayer4}) {
        l->setProperty("muted", true);
        teleLay->addWidget(l);
    }

    auto* artHint = new QLabel(QStringLiteral("近期产物（双击在资源管理器定位）："), teleCard);
    artHint->setProperty("muted", true);
    teleLay->addWidget(artHint);

    m_artifactList = new QListWidget(teleCard);
    m_artifactList->setObjectName(QStringLiteral("ArtifactList"));
    connect(m_artifactList, &QListWidget::itemDoubleClicked, this, &MainWindow::onArtifactDoubleClicked);
    teleLay->addWidget(m_artifactList, 1);

    rightLay->addWidget(teleCard, 1);

    splitter->addWidget(leftCard);
    splitter->addWidget(rightCol);
    splitter->setStretchFactor(0, 3);
    splitter->setStretchFactor(1, 2);
    splitter->setSizes({740, 440});
    rootLayout->addWidget(splitter, 1);

    // -------------------------------------------------------------------------
    // 4. Bottom Status Bar
    // -------------------------------------------------------------------------
    m_statusLabel = new QLabel(QStringLiteral("就绪 | 点击右上角 ✕ 将彻底退出（需后台常驻请点标题栏「后台托盘」）"), root);
    m_statusLabel->setObjectName(QStringLiteral("StatusBarLabel"));
    rootLayout->addWidget(m_statusLabel);
}

void MainWindow::setupTray() {
    if (!QSystemTrayIcon::isSystemTrayAvailable()) return;
    m_trayIcon = new QSystemTrayIcon(QIcon(QStringLiteral(":/assets/tray.svg")), this);
    m_trayIcon->setToolTip(QStringLiteral("DeskPilot 桌面控制中心"));

    auto* menu = new QMenu(this);
    if (QStyle* fusion = QStyleFactory::create(QStringLiteral("Fusion"))) {
        fusion->setParent(menu);
        menu->setStyle(fusion);
    }
    QPalette pal = menu->palette();
    pal.setColor(QPalette::Window, QColor(QStringLiteral("#FFFFFF")));
    pal.setColor(QPalette::Base, QColor(QStringLiteral("#FFFFFF")));
    pal.setColor(QPalette::WindowText, QColor(QStringLiteral("#0F172A")));
    pal.setColor(QPalette::Text, QColor(QStringLiteral("#0F172A")));
    pal.setColor(QPalette::ButtonText, QColor(QStringLiteral("#0F172A")));
    pal.setColor(QPalette::Highlight, QColor(QStringLiteral("#EFF6FF")));
    pal.setColor(QPalette::HighlightedText, QColor(QStringLiteral("#1D4ED8")));
    menu->setPalette(pal);

    auto* actOpen = menu->addAction(QStringLiteral("打开 DeskPilot"));
    auto* actReset = menu->addAction(QStringLiteral("复位真人接管"));
    menu->addSeparator();
    auto* actExit = menu->addAction(QStringLiteral("彻底退出"));

    connect(actOpen, &QAction::triggered, this, &MainWindow::restoreAndRaise);
    connect(actReset, &QAction::triggered, m_controller, &AppController::resetTakeover);
    connect(actExit, &QAction::triggered, this, &MainWindow::onExitRequested);
    connect(m_trayIcon, &QSystemTrayIcon::activated, this, &MainWindow::onTrayActivated);

    m_trayIcon->setContextMenu(menu);
    m_trayIcon->show();
}

void MainWindow::restoreAndRaise() {
    show();
    if (isMinimized()) {
        showNormal();
    }
    raise();
    activateWindow();
}

void MainWindow::closeEvent(QCloseEvent* event) {
    m_forceQuit = true;
    hide();
    if (m_trayIcon) {
        m_trayIcon->hide();
    }
    QCoreApplication::processEvents(QEventLoop::ExcludeUserInputEvents, 30);
    m_controller->gracefulShutdown();
    event->accept();
    qApp->quit();
}

void MainWindow::onMinimizeToTrayClicked() {
    if (m_trayIcon && m_trayIcon->isVisible()) {
        hide();
        m_statusLabel->setText(QStringLiteral("已隐藏至系统托盘继续后台值守（点击托盘图标可重新打开）"));
        m_trayIcon->showMessage(
            QStringLiteral("DeskPilot 后台运行中"),
            QStringLiteral("窗口已收至系统托盘，点击托盘图标可恢复主界面，右键可彻底退出。"),
            QSystemTrayIcon::Information,
            2500);
    } else {
        showMinimized();
    }
}

void MainWindow::onExitRequested() {
    m_forceQuit = true;
    close();
}

void MainWindow::onTrayActivated(QSystemTrayIcon::ActivationReason reason) {
    if (reason == QSystemTrayIcon::DoubleClick || reason == QSystemTrayIcon::Trigger) {
        restoreAndRaise();
    }
}

void MainWindow::mousePressEvent(QMouseEvent* event) {
    if (event->button() == Qt::LeftButton && m_titleBar && m_titleBar->geometry().contains(event->pos())) {
        m_dragging = true;
        m_dragOffset = event->globalPosition().toPoint() - frameGeometry().topLeft();
        event->accept();
        return;
    }
    QMainWindow::mousePressEvent(event);
}

void MainWindow::mouseMoveEvent(QMouseEvent* event) {
    if (m_dragging && (event->buttons() & Qt::LeftButton)) {
        if (isMaximized()) {
            showNormal();
            m_btnMaxRestore->setText(QStringLiteral("□"));
        }
        move(event->globalPosition().toPoint() - m_dragOffset);
        event->accept();
        return;
    }
    QMainWindow::mouseMoveEvent(event);
}

void MainWindow::mouseReleaseEvent(QMouseEvent* event) {
    m_dragging = false;
    QMainWindow::mouseReleaseEvent(event);
}

bool MainWindow::nativeEvent(const QByteArray& eventType, void* message, qintptr* result) {
#ifdef Q_OS_WIN
    if (eventType == "windows_generic_MSG" && message != nullptr) {
        auto* msg = static_cast<MSG*>(message);
        if (msg->message == WM_NCHITTEST && !isMaximized()) {
            RECT winRect{};
            GetWindowRect(msg->hwnd, &winRect);
            const long x = GET_X_LPARAM(msg->lParam);
            const long y = GET_Y_LPARAM(msg->lParam);
            constexpr long kBorder = 6;
            const bool left = (x >= winRect.left && x < winRect.left + kBorder);
            const bool right = (x <= winRect.right && x > winRect.right - kBorder);
            const bool top = (y >= winRect.top && y < winRect.top + kBorder);
            const bool bottom = (y <= winRect.bottom && y > winRect.bottom - kBorder);
            if (top && left) { *result = HTTOPLEFT; return true; }
            if (top && right) { *result = HTTOPRIGHT; return true; }
            if (bottom && left) { *result = HTBOTTOMLEFT; return true; }
            if (bottom && right) { *result = HTBOTTOMRIGHT; return true; }
            if (left) { *result = HTLEFT; return true; }
            if (right) { *result = HTRIGHT; return true; }
            if (top) { *result = HTTOP; return true; }
            if (bottom) { *result = HTBOTTOM; return true; }
        }
    }
#else
    Q_UNUSED(eventType);
    Q_UNUSED(message);
    Q_UNUSED(result);
#endif
    return QMainWindow::nativeEvent(eventType, message, result);
}

void MainWindow::onSnapshotUpdated(const TelemetrySnapshot& snap) {
    if (snap.serviceState == QLatin1String("running")) {
        setPillStyle(m_lblServicePill, QStringLiteral("● 运行中"), "ok");
    } else if (snap.serviceState == QLatin1String("starting")) {
        setPillStyle(m_lblServicePill, QStringLiteral("● 启动中"), "warn");
    } else if (snap.serviceState == QLatin1String("error")) {
        setPillStyle(m_lblServicePill, QStringLiteral("● 异常"), "err");
    } else {
        setPillStyle(m_lblServicePill, QStringLiteral("● 已停止"), "warn");
    }

    if (snap.feishuWs == QLatin1String("running")) {
        setPillStyle(m_lblFeishuPill, QStringLiteral("飞书: 已连接"), "ok");
    } else if (snap.feishuWs == QLatin1String("error")) {
        setPillStyle(m_lblFeishuPill, QStringLiteral("飞书: 异常"), "err");
    } else {
        setPillStyle(m_lblFeishuPill, QStringLiteral("飞书: 离线"), "warn");
    }

    const bool vramOk = (snap.vramMb == QLatin1String("0 MB") || snap.vramMb == QLatin1String("n/a"));
    setPillStyle(m_lblVramPill, QStringLiteral("后端显存: %1").arg(snap.vramMb), vramOk ? "ok" : "err");

    // Default agent badge + segmented buttons
    const bool isChatGpt = (snap.defaultAgent == QLatin1String("chatgpt_desktop"));
    const QString agentLabel = isChatGpt ? QStringLiteral("ChatGPT 桌面端") : QStringLiteral("Antigravity");
    setPillStyle(m_titleAgentBadge, QStringLiteral("当前智能体：%1").arg(agentLabel), isChatGpt ? "ok" : "info");
    m_btnAgentAgy->setChecked(!isChatGpt);
    m_btnAgentChatGpt->setChecked(isChatGpt);

    // Balance & models
    QString balTxt = QStringLiteral("余额：%1").arg(snap.balance.summaryText);
    if (!snap.balance.checkedAt.isEmpty()) {
        balTxt += QStringLiteral("（%1）").arg(snap.balance.checkedAt);
    }
    m_lblBalance->setText(balTxt);

    if (!m_cmbReasoner->hasFocus()) m_cmbReasoner->setCurrentText(snap.models.reasonerModel);
    if (!m_cmbChat->hasFocus()) m_cmbChat->setCurrentText(snap.models.chatModel);
    if (!m_cmbFlash->hasFocus()) m_cmbFlash->setCurrentText(snap.models.flashModel);

    m_lblModelStats->setText(QStringLiteral("调用：%1 次 | Tokens：%2 (in %3 / out %4)")
                                 .arg(snap.modelStats.totalCalls)
                                 .arg(snap.modelStats.totalTokens)
                                 .arg(snap.modelStats.promptTokens)
                                 .arg(snap.modelStats.completionTokens));
    if (!snap.modelStats.lastModel.isEmpty()) {
        m_lblLastCall->setText(QStringLiteral("最近：%1 / %2 | %3 ms (%4)")
                                   .arg(snap.modelStats.lastTier,
                                        snap.modelStats.lastModel,
                                        QString::number(snap.modelStats.lastElapsedMs, 'f', 0),
                                        snap.modelStats.lastTimestamp));
    }

    // 5-Layer Telemetry
    m_lblLayer0->setText(QStringLiteral("L0 Gateway/ASR：飞书 %1 | %2").arg(snap.feishuWs, snap.layer0Asr));
    if (!snap.layer1Observer.isEmpty()) {
        m_lblLayer1->setText(QStringLiteral("L1 Observer：%1").arg(snap.layer1Observer));
    }
    m_lblLayer2->setText(QStringLiteral("L2 Scheduler：CAP_BG %1 | 对话记忆 %2 轮")
                             .arg(snap.layer2CapBg)
                             .arg(snap.layer2HistoryTurns));
    m_lblLayer3->setText(QStringLiteral("L3 Executor：SeatLock %1 | 真人接管 %2")
                             .arg(snap.layer3SeatLocked ? QStringLiteral("占用中") : QStringLiteral("空闲"),
                                  snap.layer3HumanTakeover ? QStringLiteral("是") : QStringLiteral("否")));
    m_lblLayer4->setText(QStringLiteral("L4 Guardrails：红绿灯护栏 + 合规门禁 %1")
                             .arg(snap.layer4Guardrails.isEmpty() ? QStringLiteral("active") : snap.layer4Guardrails));

    // Recent outputs
    m_artifactList->clear();
    for (const QString& fp : snap.recentArtifacts) {
        auto* it = new QListWidgetItem(QFileInfo(fp).fileName(), m_artifactList);
        it->setData(Qt::UserRole, fp);
        it->setToolTip(fp);
    }

    updateApprovalBanner(snap.pendingApproval);
    updateAgentRunPanel(snap.agentRuntime);
}

void MainWindow::updateAgentRunPanel(const AgentRuntimeState& rt) {
    const QString st = rt.state;
    if (st == QLatin1String("running")) {
        setPillStyle(m_lblAgentStatePill, QStringLiteral("● 运行中"), "ok");
    } else if (st == QLatin1String("waiting_step")) {
        setPillStyle(m_lblAgentStatePill, QStringLiteral("⏸ 待单步放行"), "warn");
    } else if (st == QLatin1String("paused_no_progress")) {
        setPillStyle(m_lblAgentStatePill, QStringLiteral("⚠ 无进展已暂停"), "err");
    } else if (st == QLatin1String("paused")) {
        setPillStyle(m_lblAgentStatePill, QStringLiteral("⏸ 已暂停"), "warn");
    } else {
        setPillStyle(m_lblAgentStatePill, QStringLiteral("空闲"), "info");
    }

    m_lblAgentProgress->setText(
        QStringLiteral("第 %1 步 | 无进展 %2/%3 | %4")
            .arg(rt.step)
            .arg(rt.noProgressStreak)
            .arg(rt.pauseThreshold > 0 ? rt.pauseThreshold : 4)
            .arg(rt.tier.isEmpty() ? QStringLiteral("flash") : rt.tier));

    const bool isStepMode = (rt.stepMode == QLatin1String("step"));
    m_btnModeStep->setChecked(isStepMode);
    m_btnModeAuto->setChecked(!isStepMode);

    if (m_cmbPermMode) {
        const QString pm = rt.permissionMode.isEmpty() ? QStringLiteral("strict") : rt.permissionMode;
        const int targetIdx = m_cmbPermMode->findData(pm);
        if (targetIdx >= 0 && m_cmbPermMode->currentIndex() != targetIdx) {
            QSignalBlocker blocker(m_cmbPermMode);
            m_cmbPermMode->setCurrentIndex(targetIdx);
        }
        const bool isFull = (pm == QLatin1String("full_access"));
        if (m_cmbPermMode->property("dangerMode").toBool() != isFull) {
            m_cmbPermMode->setProperty("dangerMode", isFull);
            m_cmbPermMode->style()->unpolish(m_cmbPermMode);
            m_cmbPermMode->style()->polish(m_cmbPermMode);
        }
    }

    QStringList lines;
    lines << QStringLiteral("思考：%1").arg(rt.thought.isEmpty() ? QStringLiteral("等待任务启动…") : rt.thought);
    if (!rt.nextTool.isEmpty()) {
        lines << QStringLiteral("下一步：%1(%2)").arg(rt.nextTool, rt.nextArgsBrief);
    } else if (!rt.lastResultBrief.isEmpty()) {
        lines << QStringLiteral("最近结果：%1").arg(rt.lastResultBrief);
    } else {
        lines << QStringLiteral("下一步：暂无");
    }
    if (rt.hasEffectMad) {
        lines << QStringLiteral("上步画面变化 effect_mad=%1").arg(rt.effectMad, 0, 'f', 2);
    }
    m_txtAgentThought->setPlainText(lines.join(QLatin1Char('\n')));

    const bool isActive = (st != QLatin1String("idle") && !st.isEmpty());
    const bool isWaiting = (st == QLatin1String("waiting_step") || st == QLatin1String("paused") || st == QLatin1String("paused_no_progress"));
    m_btnAgentStepOnce->setEnabled(isWaiting);
    m_btnAgentResume->setEnabled(isWaiting);
    m_btnAgentPause->setEnabled(st == QLatin1String("running"));
    m_btnAgentStop->setEnabled(isActive);
}

void MainWindow::updateApprovalBanner(const ApprovalCardItem& appr) {
    while (QLayoutItem* child = m_approvalBtnLayout->takeAt(0)) {
        if (child->widget()) child->widget()->deleteLater();
        delete child;
    }

    if (!appr.isValid()) {
        m_approvalBanner->setVisible(false);
        return;
    }

    m_lblApprovalTitle->setText(QStringLiteral("%1（%2）").arg(appr.title, appr.taskId));
    m_lblApprovalSummary->setText(appr.summary.left(280));

    QVector<ApprovalOption> opts = appr.options;
    if (opts.isEmpty()) {
        opts.push_back({QStringLiteral("approve"), QStringLiteral("批准执行"), QStringLiteral("danger")});
        opts.push_back({QStringLiteral("cancel"), QStringLiteral("取消"), QStringLiteral("default")});
    }

    for (const ApprovalOption& opt : opts) {
        auto* btn = new QPushButton(opt.label, m_approvalBanner);
        if (opt.type == QLatin1String("danger") || opt.action == QLatin1String("approve")) {
            btn->setProperty("danger", true);
        } else if (opt.type == QLatin1String("primary")) {
            btn->setProperty("primary", true);
        }
        const QString tid = appr.taskId;
        const QString act = opt.action;
        const QString lbl = opt.label;
        connect(btn, &QPushButton::clicked, this, [this, tid, act, lbl]() {
            m_controller->approveCard(tid, act, lbl);
        });
        m_approvalBtnLayout->addWidget(btn);
    }
    m_approvalBtnLayout->addStretch(1);
    m_approvalBanner->setVisible(true);
}

void MainWindow::onStatusMessage(const QString& msg) {
    m_statusLabel->setText(msg);
}

void MainWindow::onSendClicked() {
    const QString txt = m_cmdInput->text().trimmed();
    if (txt.isEmpty()) return;
    m_cmdInput->clear();
    m_controller->sendLocalCommand(txt);
}

void MainWindow::onAgentSegmentClicked(QAbstractButton* btn) {
    if (!btn) return;
    const QString agentId = btn->property("agentId").toString();
    if (!agentId.isEmpty()) {
        m_controller->setDefaultAgent(agentId);
    }
}

void MainWindow::onSaveModelsClicked() {
    m_controller->updateModels(
        m_cmbReasoner->currentText(),
        m_cmbChat->currentText(),
        m_cmbFlash->currentText());
}

void MainWindow::onOpenOutputsClicked() {
    const QString outDir = m_controller->repoRoot() + QStringLiteral("/outputs");
    QDir().mkpath(outDir);
    QDesktopServices::openUrl(QUrl::fromLocalFile(outDir));
}

void MainWindow::onArtifactDoubleClicked(QListWidgetItem* item) {
    if (!item) return;
    const QString fp = item->data(Qt::UserRole).toString();
    if (fp.isEmpty()) return;
    QProcess::startDetached(QStringLiteral("explorer.exe"),
                            {QStringLiteral("/select,") + QDir::toNativeSeparators(fp)});
}

}  // namespace deskpilot
