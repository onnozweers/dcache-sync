"""The icons, drawn here, so they need no files. The symbols differ, not only
the colours, for people who can't tell the colours apart."""

from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap, QPolygonF

from dcache_sync.status import Phase, Status

GREEN, BLUE, GREY, ORANGE, RED = "#2e9e4f", "#2374c6", "#7a7f87", "#d9822b", "#c9362b"

#: Symbol and colour. The order is from least to most serious: with several
#: folders, the tray shows the last one that applies.
LOOKS = {
    Phase.IDLE: ("check", GREEN),
    Phase.STOPPED: ("pause", GREY),
    Phase.PAUSED: ("pause", GREY),
    Phase.STARTING: ("sync", BLUE),
    Phase.SCANNING: ("sync", BLUE),
    Phase.SYNCING: ("sync", BLUE),
    Phase.OFFLINE: ("offline", GREY),
    Phase.FULL: ("warning", ORANGE),
    Phase.CONFIRM: ("warning", ORANGE),
    Phase.AUTH: ("warning", RED),
    Phase.ERROR: ("warning", RED),
}


def look(status: Status) -> tuple[str, str]:
    if status.phase is Phase.IDLE and status.pending:
        return LOOKS[Phase.SCANNING]
    if status.phase is Phase.IDLE and status.errors:
        return "warning", ORANGE
    return LOOKS[status.phase]


def severity(status: Status) -> int:
    if status.phase is Phase.IDLE and status.pending:
        return list(LOOKS).index(Phase.SCANNING)
    phase = Phase.FULL if status.phase is Phase.IDLE and status.errors else status.phase
    return list(LOOKS).index(phase)


def status_icon(status: Status) -> QIcon:
    return icon(*look(status))


@lru_cache(maxsize=None)
def icon(symbol: str, colour: str) -> QIcon:
    result = QIcon()
    for size in (16, 22, 24, 32, 48, 64, 128):
        result.addPixmap(_draw(symbol, colour, size))
    return result


def _draw(symbol: str, colour: str, size: int) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(size / 64, size / 64)            # below, everything is 64 x 64
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(colour))
    p.drawEllipse(QRectF(2, 2, 60, 60))
    pen = QPen(QColor("white"), 7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
               Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    if symbol == "check":
        p.drawPolyline(QPolygonF([QPointF(18, 33), QPointF(28, 43), QPointF(46, 22)]))
    elif symbol == "pause":
        p.drawLine(QPointF(25, 21), QPointF(25, 43))
        p.drawLine(QPointF(39, 21), QPointF(39, 43))
    elif symbol == "warning":
        p.drawLine(QPointF(32, 16), QPointF(32, 35))
        p.drawPoint(QPointF(32, 47))
    elif symbol == "offline":
        p.drawLine(QPointF(22, 22), QPointF(42, 42))
        p.drawLine(QPointF(42, 22), QPointF(22, 42))
    else:                                    # up and down
        for x, tip, tail in ((23, 18, 45), (41, 46, 19)):
            head = 8 if tip < tail else -8
            path = QPainterPath(QPointF(x, tail))
            path.lineTo(x, tip)
            path.moveTo(x - 7, tip + head)
            path.lineTo(x, tip)
            path.lineTo(x + 7, tip + head)
            p.setPen(QPen(pen.color(), 5, pen.style(), pen.capStyle(), pen.joinStyle()))
            p.drawPath(path)
    p.end()
    return pixmap
