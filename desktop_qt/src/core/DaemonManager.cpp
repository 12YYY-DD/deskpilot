#include "core/DaemonManager.h"

#include <QCoreApplication>
#include <QDir>
#include <QFileInfo>
#include <QHostAddress>
#include <QProcessEnvironment>
#include <QRandomGenerator>
#include <QTcpServer>

#ifdef Q_OS_WIN
#include <windows.h>
#endif

namespace deskpilot {

DaemonManager::DaemonManager(QObject* parent)
    : QObject(parent),
      m_repoRoot(resolveRepoRoot()),
      m_pythonExe(resolvePythonExe()) {
    connect(&m_process, &QProcess::finished, this, [this](int exitCode, QProcess::ExitStatus) {
        closeJobHandle();
        emit daemonStopped(exitCode);
    });
    connect(&m_process, &QProcess::errorOccurred, this, [this](QProcess::ProcessError) {
        emit daemonError(m_process.errorString());
    });
}

DaemonManager::~DaemonManager() {
    stopDaemon(1200);
}

void DaemonManager::closeJobHandle() {
#ifdef Q_OS_WIN
    if (m_jobHandle != nullptr) {
        CloseHandle(static_cast<HANDLE>(m_jobHandle));
        m_jobHandle = nullptr;
    }
#endif
}

QString DaemonManager::resolveRepoRoot() {
    const QString envRoot = qEnvironmentVariable("DESKPILOT_ROOT").trimmed();
    if (!envRoot.isEmpty() && QFileInfo::exists(envRoot + QStringLiteral("/deskpilot/main.py"))) {
        return QDir::cleanPath(envRoot);
    }

    QDir dir(QCoreApplication::applicationDirPath());
    for (int depth = 0; depth < 5; ++depth) {
        if (QFileInfo::exists(dir.filePath(QStringLiteral("deskpilot/main.py")))) {
            return QDir::cleanPath(dir.absolutePath());
        }
        if (!dir.cdUp()) break;
    }
    return QStringLiteral("E:/deskpilot");
}

QString DaemonManager::resolvePythonExe() {
    const QString envPy = qEnvironmentVariable("DESKPILOT_PYTHON").trimmed();
    if (!envPy.isEmpty() && QFileInfo::exists(envPy)) {
        return envPy;
    }
    return QStringLiteral("E:/Anaconda/Anaconda3/envs/deskpilot/python.exe");
}

quint16 DaemonManager::pickAvailableLoopbackPort() {
    QTcpServer probe;
    if (probe.listen(QHostAddress::LocalHost, 0)) {
        const quint16 port = probe.serverPort();
        probe.close();
        return port;
    }
    return 18765;
}

QString DaemonManager::generateRandomToken() {
    QByteArray raw(32, Qt::Uninitialized);
    auto* rng = QRandomGenerator::system();
    for (int i = 0; i < raw.size(); i += 4) {
        const quint32 v = rng->generate();
        raw[i] = static_cast<char>(v & 0xFF);
        raw[i + 1] = static_cast<char>((v >> 8) & 0xFF);
        raw[i + 2] = static_cast<char>((v >> 16) & 0xFF);
        raw[i + 3] = static_cast<char>((v >> 24) & 0xFF);
    }
    return QString::fromLatin1(raw.toBase64(QByteArray::Base64UrlEncoding | QByteArray::OmitTrailingEquals));
}

bool DaemonManager::startDaemon() {
    if (isRunning()) {
        return true;
    }
    if (!QFileInfo::exists(m_pythonExe)) {
        emit daemonError(QStringLiteral("未找到 Python 环境：%1").arg(m_pythonExe));
        return false;
    }

    closeJobHandle();
    m_ipcPort = pickAvailableLoopbackPort();
    m_authToken = generateRandomToken();

    QProcessEnvironment env = QProcessEnvironment::systemEnvironment();
    env.insert(QStringLiteral("DESKPILOT_IPC_TOKEN"), m_authToken);
    m_process.setProcessEnvironment(env);
    m_process.setWorkingDirectory(m_repoRoot);

#ifdef Q_OS_WIN
    m_process.setCreateProcessArgumentsModifier([](QProcess::CreateProcessArguments* args) {
        args->flags |= CREATE_NO_WINDOW;
    });
#endif

    const QStringList args = {
        QStringLiteral("-X"),
        QStringLiteral("utf8"),
        QStringLiteral("-B"),
        QStringLiteral("-s"),
        QStringLiteral("-E"),
        QStringLiteral("-m"),
        QStringLiteral("deskpilot.main"),
        QStringLiteral("--ipc-port"),
        QString::number(m_ipcPort),
        QStringLiteral("--ipc-token-env"),
        QStringLiteral("DESKPILOT_IPC_TOKEN"),
        QStringLiteral("--parent-pid"),
        QString::number(QCoreApplication::applicationPid()),
    };

    m_process.start(m_pythonExe, args);
    if (!m_process.waitForStarted(4000)) {
        emit daemonError(QStringLiteral("启动后端守护进程失败：%1").arg(m_process.errorString()));
        return false;
    }

#ifdef Q_OS_WIN
    HANDLE job = CreateJobObjectW(nullptr, nullptr);
    if (job != nullptr) {
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION info{};
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if (SetInformationJobObject(job, JobObjectExtendedLimitInformation, &info, sizeof(info))) {
            const qint64 pid = m_process.processId();
            HANDLE hProc = (pid > 0)
                ? OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, FALSE, static_cast<DWORD>(pid))
                : nullptr;
            if (hProc != nullptr) {
                if (AssignProcessToJobObject(job, hProc)) {
                    m_jobHandle = static_cast<void*>(job);
                    job = nullptr;
                }
                CloseHandle(hProc);
            }
        }
        if (job != nullptr) {
            CloseHandle(job);
        }
    }
#endif

    emit daemonStarted(m_ipcPort, m_authToken);
    return true;
}

void DaemonManager::stopDaemon(int graceWaitMs) {
    if (m_process.state() != QProcess::NotRunning) {
        if (!m_process.waitForFinished(graceWaitMs)) {
            m_process.kill();
            m_process.waitForFinished(1000);
        }
    }
    closeJobHandle();
}

bool DaemonManager::isRunning() const {
    return m_process.state() != QProcess::NotRunning;
}

}  // namespace deskpilot
