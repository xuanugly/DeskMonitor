# -*- coding: utf-8 -*-
"""生成应用图标（用于 exe 与托盘）。"""
import sys

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QApplication


def render(size: int = 256) -> "object":
    from PySide6.QtGui import QPixmap

    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    s = size / 256.0
    p.scale(s, s)
    bg = QLinearGradient(0, 0, 0, 256)
    bg.setColorAt(0, QColor(38, 44, 58))
    bg.setColorAt(1, QColor(13, 16, 22))
    p.setPen(Qt.NoPen)
    p.setBrush(bg)
    p.drawRoundedRect(QRectF(6, 6, 244, 244), 62, 62)
    rect = QRectF(54, 54, 148, 148)
    p.setPen(QPen(QColor(255, 255, 255, 34), 18, Qt.SolidLine, Qt.RoundCap))
    p.drawArc(rect, 0, 360 * 16)
    grad = QLinearGradient(54, 54, 202, 202)
    grad.setColorAt(0.0, QColor("#38BDF8"))
    grad.setColorAt(1.0, QColor("#6366F1"))
    p.setPen(QPen(grad, 18, Qt.SolidLine, Qt.RoundCap))
    p.drawArc(rect, 90 * 16, -int(360 * 16 * 0.72))
    # 中心光点
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(255, 255, 255, 235))
    p.drawEllipse(QRectF(116, 116, 24, 24))
    p.end()
    return pm


if __name__ == "__main__":
    app = QApplication(sys.argv)
    out = sys.argv[1] if len(sys.argv) > 1 else "icon.png"
    render(256).save(out)
    render(64).save("icon_small.png")
    print("saved", out)
