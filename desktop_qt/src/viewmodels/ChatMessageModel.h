#pragma once

#include "core/IpcProtocol.h"

#include <QAbstractListModel>
#include <QSet>
#include <QVector>

namespace deskpilot {

class ChatMessageModel : public QAbstractListModel {
    Q_OBJECT
public:
    enum Roles {
        SeqRole = Qt::UserRole + 1,
        TimeRole,
        RoleKindRole,
        BadgeRole,
        BodyRole,
        AlignRightRole,
    };

    explicit ChatMessageModel(QObject* parent = nullptr);

    int rowCount(const QModelIndex& parent = QModelIndex()) const override;
    QVariant data(const QModelIndex& index, int role = Qt::DisplayRole) const override;

    void appendMessage(const ChatMessageItem& item);
    void appendSystemNote(const QString& body);
    void clear();

private:
    static constexpr int kMaxMessages = 1000;
    QVector<ChatMessageItem> m_items;
    QSet<qint64> m_seenSeqs;
};

}  // namespace deskpilot
