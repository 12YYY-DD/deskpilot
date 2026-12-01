#include "ui/ChatBubbleDelegate.h"
#include "viewmodels/ChatMessageModel.h"

#include <QFontMetrics>
#include <QPainter>
#include <QPainterPath>

namespace deskpilot {

namespace {
constexpr int kOuterPadX = 12;
constexpr int kOuterPadY = 5;
constexpr int kInnerPadX = 12;
constexpr int kInnerPadY = 8;
constexpr int kHeaderGap = 4;
constexpr int kBubbleRadius = 11;
}  // namespace

ChatBubbleDelegate::ChatBubbleDelegate(QObject* parent) : QStyledItemDelegate(parent) {}

QSize ChatBubbleDelegate::sizeHint(const QStyleOptionViewItem& option, const QModelIndex& index) const {
    const QString body = index.data(ChatMessageModel::BodyRole).toString();
    const QString badge = index.data(ChatMessageModel::BadgeRole).toString();
    const QString timeStr = index.data(ChatMessageModel::TimeRole).toString();

    const int viewW = option.widget ? option.widget->width() : 520;
    const int maxBubbleW = qMax(220, static_cast<int>(viewW * 0.74));
    const int textMaxW = maxBubbleW - 2 * kInnerPadX;

    QFont headerFont = option.font;
    headerFont.setPointSizeF(qMax(8.0, headerFont.pointSizeF() - 1.0));
    headerFont.setBold(true);
    const QFontMetrics hfm(headerFont);

    const QFontMetrics bfm(option.font);
    const QRect bodyRect = bfm.boundingRect(QRect(0, 0, textMaxW, 10000), Qt::TextWordWrap, body);
    const QString headerLine = QStringLiteral("%1  %2").arg(badge, timeStr);
    const int headerH = hfm.height();
    Q_UNUSED(headerLine);

    const int totalH = kOuterPadY * 2 + kInnerPadY * 2 + headerH + kHeaderGap + qMax(bfm.height(), bodyRect.height());
    return QSize(viewW, totalH);
}

void ChatBubbleDelegate::paint(QPainter* painter, const QStyleOptionViewItem& option, const QModelIndex& index) const {
    painter->save();
    painter->setRenderHint(QPainter::Antialiasing, true);

    const QString body = index.data(ChatMessageModel::BodyRole).toString();
    const QString badge = index.data(ChatMessageModel::BadgeRole).toString();
    const QString timeStr = index.data(ChatMessageModel::TimeRole).toString();
    const QString roleKind = index.data(ChatMessageModel::RoleKindRole).toString();
    const bool alignRight = index.data(ChatMessageModel::AlignRightRole).toBool();

    const int availW = option.rect.width() - 2 * kOuterPadX;
    const int maxBubbleW = qMax(200, static_cast<int>(availW * 0.76));
    const int textMaxW = maxBubbleW - 2 * kInnerPadX;

    QFont headerFont = option.font;
    headerFont.setPointSizeF(qMax(8.0, headerFont.pointSizeF() - 1.0));
    headerFont.setBold(true);
    const QFontMetrics hfm(headerFont);
    const QFontMetrics bfm(option.font);

    const QString headerText = QStringLiteral("%1  %2").arg(badge, timeStr);
    const int headerW = hfm.horizontalAdvance(headerText);
    const QRect bodyBounds = bfm.boundingRect(QRect(0, 0, textMaxW, 10000), Qt::TextWordWrap, body);

    const int contentW = qMin(textMaxW, qMax(headerW, bodyBounds.width()));
    const int bubbleW = contentW + 2 * kInnerPadX;
    const int bubbleH = option.rect.height() - 2 * kOuterPadY;

    const int bubbleX = alignRight
                            ? (option.rect.right() - kOuterPadX - bubbleW)
                            : (option.rect.left() + kOuterPadX);
    const int bubbleY = option.rect.top() + kOuterPadY;
    const QRectF bubbleRect(bubbleX, bubbleY, bubbleW, bubbleH);

    // Light frosted glass bubble palette by role
    QColor fillCol(255, 255, 255, 232);
    QColor borderCol(15, 23, 42, 26);
    QColor badgeCol(37, 99, 235);

    if (roleKind == QLatin1String("voice_in")) {
        fillCol = QColor(240, 249, 255, 238);
        borderCol = QColor(56, 189, 248, 95);
        badgeCol = QColor(2, 132, 199);
    } else if (roleKind == QLatin1String("desktop_in")) {
        fillCol = QColor(238, 242, 255, 238);
        borderCol = QColor(99, 102, 241, 80);
        badgeCol = QColor(79, 70, 229);
    } else if (roleKind == QLatin1String("agent_out")) {
        fillCol = QColor(236, 253, 245, 235);
        borderCol = QColor(22, 163, 74, 72);
        badgeCol = QColor(21, 128, 61);
    } else if (roleKind == QLatin1String("card")) {
        fillCol = QColor(254, 243, 199, 235);
        borderCol = QColor(217, 119, 6, 95);
        badgeCol = QColor(180, 83, 9);
    } else if (roleKind == QLatin1String("system")) {
        fillCol = QColor(241, 245, 249, 220);
        borderCol = QColor(100, 116, 139, 55);
        badgeCol = QColor(71, 85, 105);
    }

    QPainterPath path;
    path.addRoundedRect(bubbleRect, kBubbleRadius, kBubbleRadius);
    painter->fillPath(path, fillCol);
    painter->setPen(QPen(borderCol, 1.0));
    painter->drawPath(path);

    // Draw header badge + timestamp
    const int textLeft = bubbleX + kInnerPadX;
    const int headerTop = bubbleY + kInnerPadY;
    painter->setFont(headerFont);
    painter->setPen(badgeCol);
    painter->drawText(QRect(textLeft, headerTop, contentW, hfm.height()), Qt::AlignLeft | Qt::AlignVCenter, badge);

    const int badgeW = hfm.horizontalAdvance(badge + QStringLiteral("  "));
    QFont timeFont = headerFont;
    timeFont.setBold(false);
    painter->setFont(timeFont);
    painter->setPen(QColor(100, 116, 139));
    painter->drawText(QRect(textLeft + badgeW, headerTop, qMax(0, contentW - badgeW), hfm.height()),
                      Qt::AlignLeft | Qt::AlignVCenter,
                      timeStr);

    // Draw message body
    const int bodyTop = headerTop + hfm.height() + kHeaderGap;
    painter->setFont(option.font);
    painter->setPen(QColor(15, 23, 42));
    painter->drawText(QRect(textLeft, bodyTop, contentW, bubbleH - (bodyTop - bubbleY) - kInnerPadY + 4),
                      Qt::AlignLeft | Qt::AlignTop | Qt::TextWordWrap,
                      body);

    painter->restore();
}

}  // namespace deskpilot
