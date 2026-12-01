#include "viewmodels/ChatMessageModel.h"

#include <QTime>

namespace deskpilot {

ChatMessageModel::ChatMessageModel(QObject* parent) : QAbstractListModel(parent) {}

int ChatMessageModel::rowCount(const QModelIndex& parent) const {
    if (parent.isValid()) return 0;
    return m_items.size();
}

QVariant ChatMessageModel::data(const QModelIndex& index, int role) const {
    if (!index.isValid() || index.row() < 0 || index.row() >= m_items.size()) {
        return {};
    }
    const ChatMessageItem& item = m_items.at(index.row());
    switch (role) {
        case Qt::DisplayRole:
        case BodyRole:
            return item.body;
        case SeqRole:
            return item.seq;
        case TimeRole:
            return item.timeStr;
        case RoleKindRole:
            return item.roleKind;
        case BadgeRole:
            return item.badge;
        case AlignRightRole:
            return item.alignRight;
        default:
            return {};
    }
}

void ChatMessageModel::appendMessage(const ChatMessageItem& item) {
    if (item.seq > 0 && m_seenSeqs.contains(item.seq)) {
        return;
    }
    if (m_items.size() >= kMaxMessages) {
        beginRemoveRows(QModelIndex(), 0, 0);
        if (m_items.first().seq > 0) {
            m_seenSeqs.remove(m_items.first().seq);
        }
        m_items.removeFirst();
        endRemoveRows();
    }
    const int row = m_items.size();
    beginInsertRows(QModelIndex(), row, row);
    m_items.push_back(item);
    if (item.seq > 0) {
        m_seenSeqs.insert(item.seq);
    }
    endInsertRows();
}

void ChatMessageModel::appendSystemNote(const QString& body) {
    ChatMessageItem item;
    item.seq = 0;
    item.timeStr = QTime::currentTime().toString(QStringLiteral("HH:mm:ss"));
    item.roleKind = QStringLiteral("system");
    item.badge = QStringLiteral("系统");
    item.body = body;
    item.alignRight = false;
    appendMessage(item);
}

void ChatMessageModel::clear() {
    beginResetModel();
    m_items.clear();
    m_seenSeqs.clear();
    endResetModel();
}

}  // namespace deskpilot
